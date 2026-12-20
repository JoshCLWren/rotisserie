"""``baste glossary`` and ``baste disposition``: factory words in plain English.

Two read-only helpers for a person who does not speak factory. ``glossary``
prints definitions; ``disposition`` turns one item's labels into one plain
sentence. Neither changes anything.
"""

from __future__ import annotations

import argparse

from rotisserie.factory_console.commands._shared import Command, EXIT_OK, Outcome, _common
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import disposition as disposition_service
from rotisserie.factory_console.service import glossary as glossary_service
from rotisserie.factory_console.tracker import Result

GLOSSARY_HELP = """\
What factory words and labels mean, in plain English.

  baste glossary                 every term, grouped: labels, claims, reviews, system parts
  baste glossary lane            just that one entry
  baste glossary factory:parked  one label, explained

Run the command with no term to see every term.
Run the command with 1 term to see 1 entry.
A mistyped term prints the closest matches.
The command then exits with a non-zero code.
The labels command reads the same label definitions.
The 2 commands never disagree.
"""

DISPOSITION_HELP = """\
Short plain sentences tell you what happens to an item next.
The labels give the facts for each sentence.

  baste disposition --labels factory:7,factory:building
  baste disposition --pr 5963
  baste disposition --issue 123 --repo owner/name

The sentences follow a fixed order.
Sentence 1 names the holder.
Sentence 2 names the step from the labels.
Sentence 3 names any blocker from the labels.
The last sentences name the next step.

The labels alone support every claim.
The command never invents conflicts or failing checks.
A pull request also gives its formal review decision.

The factory:approved label can cause a warning.
The warning appears when no formal APPROVED review exists on the current commit.
The label alone never merges the pull request.

The --labels form reads no data.
It fetches nothing from GitHub.
The command changes nothing.
It only reads data.
"""


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    words = commands.add_parser(
        "glossary",
        help="factory words and labels explained in plain English",
        description=GLOSSARY_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    words.add_argument(
        "term", nargs="?", help="1 word or label, for example lane or factory:parked"
    )
    _common(words)

    sentence = commands.add_parser(
        "disposition",
        help="short plain sentences from the labels on an item",
        description=DISPOSITION_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    source = sentence.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--labels",
        metavar="A,B,C",
        help="labels separated by commas (this form fetches nothing)",
    )
    source.add_argument("--pr", type=int, help="pull request number (in --repo)")
    source.add_argument("--issue", type=int, help="issue number (in --repo)")
    _common(sentence)


def cmd_glossary(context: Context, arguments: argparse.Namespace) -> Outcome:
    term = str(getattr(arguments, "term", "") or "").strip()
    console = context.console
    if term:
        entry = glossary_service.lookup_term(term)
        if entry is None:
            close = glossary_service.suggestions(term)
            hint = f" Did you mean: {', '.join(close)}?" if close else ""
            raise UsageError(f"No glossary entry for {term!r}.{hint}")
        console.heading(entry.term)
        console.line(f"  {entry.definition}")
        if entry.detail:
            console.line(f"  {entry.detail}")
        console.note(f"Category: {entry.category}")
        data_entry: dict[str, object] = dict(entry.to_dict())
        return Outcome(Result.COMPLETED, EXIT_OK, data_entry)
    grouped = glossary_service.grouped()
    for category, entries in grouped.items():
        console.heading(category)
        for entry in entries:
            console.line(f"  {entry.term}: {entry.definition}")
            if entry.detail:
                console.line(f"      {entry.detail}")
    data = {
        category: [entry.to_dict() for entry in entries] for category, entries in grouped.items()
    }
    return Outcome(Result.COMPLETED, EXIT_OK, {"categories": data})


def cmd_disposition(context: Context, arguments: argparse.Namespace) -> Outcome:
    console = context.console
    labels_text = getattr(arguments, "labels", None)
    if labels_text is not None:
        labels = disposition_service.parse_labels(str(labels_text))
        text = disposition_service.sentence(labels)
        console.line(text)
        data: dict[str, object] = {
            "source": "--labels",
            "labels": labels,
            "sentence": text,
        }
        return Outcome(Result.COMPLETED, EXIT_OK, data)
    pr = getattr(arguments, "pr", None)
    issue = getattr(arguments, "issue", None)
    kind, number = ("pr", pr) if pr is not None else ("issue", issue)
    if number is None:
        raise UsageError("Give --labels a,b,c, --pr N, or --issue N")
    console.waiting(f"Reading the labels on {kind}:{number}")
    data = disposition_service.read_sentence(context.github, kind, int(number))
    console.finish()
    console.line(str(data["sentence"]))
    return Outcome(Result.COMPLETED, EXIT_OK, data)


COMMANDS = (
    Command("glossary", cmd_glossary),
    Command("disposition", cmd_disposition),
)
