"""``baste glossary`` and ``baste disposition``: factory words in plain English.

Two read-only helpers for a person who does not speak factory. ``glossary``
prints definitions; ``disposition`` turns one item's labels into one plain
sentence. Neither changes anything.
"""

from __future__ import annotations

import argparse

from rotisserie.factory_console.commands._shared import EXIT_OK, Outcome
from rotisserie.factory_console.commands.parser_insight import _common
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import disposition as disposition_service
from rotisserie.factory_console.service import glossary as glossary_service
from rotisserie.factory_console.tracker import Result

GLOSSARY_HELP = """\
What factory words and labels mean, in plain English.

  baste glossary                 every term, grouped: labels, claims, reviews, system parts
  baste glossary lane            just that one entry
  baste glossary factory:parked  one label, explained

A mistyped term prints the closest matches and exits non-zero. Labels are
defined from the same glossary 'baste labels' reads, so the two never disagree.
"""

DISPOSITION_HELP = """\
One plain sentence saying what will happen to an item next, from its labels.

  baste disposition --labels factory:7,factory:building
  baste disposition --pr 5963
  baste disposition --issue 123 --repo owner/name

The sentence is built in a fixed order: who holds the item, what step the
labels say it is on, any blocker the labels signal, and the next step.
Claims are phrased as what the labels say; conflicts and red checks cannot
be known from labels and are never invented. '--labels' is pure: it fetches
nothing. '--pr' also reads GitHub's formal review decision, so when the
factory:approved label is present but no formal APPROVED review exists on
the current commit, the sentence warns that the label alone never merges it.
Read-only: nothing is changed.
"""


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    words = commands.add_parser(
        "glossary",
        help="what factory words and labels mean, in plain English",
        description=GLOSSARY_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    words.add_argument(
        "term", nargs="?", help="one word or label, e.g. lane, unclaimed, factory:parked"
    )
    _common(words)

    sentence = commands.add_parser(
        "disposition",
        help="one plain sentence from an item's labels: who holds it and what happens next",
        description=DISPOSITION_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    source = sentence.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--labels",
        metavar="A,B,C",
        help="comma-separated labels, e.g. factory:7,factory:building (pure: fetches nothing)",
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
