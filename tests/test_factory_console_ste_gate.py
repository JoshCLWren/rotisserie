"""ASD-STE100 gate for glossary, disposition, and labels help text.

Pinned Vale 3.32.0 + vendored vale-cli/STE style (tools/vale/). See
test_factory_console_glossary.py for the commands under test and
tools/vale/NOTICE for pins, modifications, and the tier split.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from rotisserie.factory_console import commands
from rotisserie.factory_console.commands import entry as entry_command
from rotisserie.factory_console.commands import glossary as glossary_command
from rotisserie.factory_console.service import disposition, glossary

ROOT = Path(__file__).resolve().parents[1]

# --- ASD-STE100 gate: pinned Vale 3.32.0 + vendored STE style (tools/vale) ---
#
# The gate runs the pinned vale binary over every glossary definition and
# detail, every disposition fixture output, and the two new commands' help
# text. Findings at error level exit non-zero and fail the test: no
# warnings-pass path exists for in-scope text. Identifiers are exempt by
# construction: the harness replaces label tokens (factory:approved),
# backticked code spans before Vale sees the text, so names never count
# as prose vocabulary. Labels command examples retain the prose after the
# aligned command syntax. Other example lines remain outside this slice.
# The vendored style and binary pin are recorded in tools/vale/NOTICE.
#
# Tier split (owner decision): Tier 1 text (procedures/runbooks, CLI help
# and output, agent instructions, glossary/disposition) carries this hard
# gate. Tier 2 text (design rationale, history prose, issue discussion)
# never fails the build; complex sentences carry trade-off causality and
# the checker proves shape, not meaning. Remaining Tier 1 surfaces burn
# down via rollout issues (#700 here, comic-pile#7434 there).

VALE_CONFIG = ROOT / "tools" / "vale" / ".vale.ini"
_CODE_SPAN = re.compile(r"`[^`]*`")
_LABEL_TOKEN = re.compile(r"\b(?:factory|agent|via|ralph-[a-z]+):\S*")

DISPOSITION_FIXTURES: list[list[str]] = [
    [],
    ["factory", "factory:7", "factory:building"],
    ["factory", "factory:claimed", "factory:building"],
    ["factory", "factory:unowned", "factory:ready", "factory:approved"],
    ["factory", "factory:review", "factory:parked"],
    ["factory:blocked"],
    ["factory:merge-conflict", "factory:ci"],
    ["factory:ready", "factory:approved"],
    ["agent:claude-wexr", "factory:review"],
    ["factory:cooling"],
    ["factory:needs-split"],
    ["factory:local", "factory:building"],
    ["factory:gate-rejected"],
    ["factory:migration-wait", "factory:blocked"],
    ["factory:claim-rejected"],
    ["factory:duplicate"],
    ["wontfix"],
    ["factory:available"],
    ["factory:unowned", "factory:available"],
    ["factory:override"],
    ["factory:incident-work"],
]


def _vale_text(text: str) -> str:
    """Remove command syntax, not the prose that explains visible labels examples."""
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("baste labels ") or stripped == "baste labels":
            # Top-level and subcommand help both align the description after
            # the syntax with two or more spaces. Do not strip that column.
            _, *explanation = re.split(r" {2,}", stripped, maxsplit=1)
            lines.extend(explanation)
        elif not stripped.startswith("baste "):
            lines.append(line)
    return _LABEL_TOKEN.sub("tag", _CODE_SPAN.sub("code", "\n".join(lines)))


def _parser_help_texts() -> dict[str, str]:
    root = argparse.ArgumentParser()
    commands.add_parser(root.add_subparsers(dest="command"))
    factory_action: Any = next(
        action for action in root._actions if isinstance(action, argparse._SubParsersAction)
    )
    factory = factory_action.choices["factory"]
    names_action: Any = next(
        action for action in factory._actions if isinstance(action, argparse._SubParsersAction)
    )
    stdout = io.StringIO()
    assert entry_command.main(argparse.Namespace(factory_command=None), env={}, stdout=stdout) == 0
    root_labels = [
        line for line in stdout.getvalue().splitlines() if line.lstrip().startswith("baste labels ")
    ]
    assert len(root_labels) == 1, "expected the actual top-level labels help line"
    texts: dict[str, str] = {"help-labels-top-level": root_labels[0]}
    for name in ("glossary", "disposition", "labels"):
        sub = names_action.choices[name]
        summary = next((act.help for act in names_action._choices_actions if act.dest == name), "")
        texts[f"help-{name}-summary"] = summary or ""
        texts[f"help-{name}-description"] = sub.description or ""
        for action in sub._actions:
            in_scope = name == "labels" or action.dest in {"term", "labels", "pr", "issue"}
            if in_scope and action.help and action.help != argparse.SUPPRESS:
                texts[f"help-{name}-{action.dest}"] = action.help
    return texts


def _vale_corpus() -> dict[str, str]:
    items: dict[str, str] = {}
    index = 0

    def add(name: str, text: str) -> None:
        nonlocal index
        index += 1
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        items[f"{index:03d}-{slug}.txt"] = text

    for entries in glossary.grouped().values():
        for entry in entries:
            add(f"definition {entry.term}", entry.definition)
            if entry.detail:
                add(f"detail {entry.term}", entry.detail)
    for number, labels in enumerate(DISPOSITION_FIXTURES):
        add(f"disposition {number}", disposition.sentence(labels, kind="pr"))
        add(
            f"disposition {number} review required",
            disposition.sentence(labels, kind="pr", review_decision="REVIEW_REQUIRED"),
        )
    add(
        "disposition approved match",
        disposition.sentence(["factory:ready", "factory:approved"], review_decision="APPROVED"),
    )
    add(
        "disposition closed",
        disposition.sentence(["factory:building"], kind="issue", closed=True),
    )
    add("disposition merged", disposition.sentence([], kind="pr", closed=True, merged=True))
    add("glossary help", glossary_command.GLOSSARY_HELP)
    add("disposition help", glossary_command.DISPOSITION_HELP)
    for name, text in _parser_help_texts().items():
        add(name, text)
    return items


def _vale_binary() -> str:
    found = shutil.which("vale")
    assert found, (
        "vale not found on PATH: install the pinned Vale 3.32.0 "
        "(see tools/vale/NOTICE and scripts/test.Dockerfile) "
        "or run the suite via scripts/test-in-docker"
    )
    return found


def _run_vale(run_dir: Path, files: dict[str, str]) -> tuple[int, dict[str, list[dict[str, Any]]]]:
    corpus = run_dir / "corpus"
    corpus.mkdir(parents=True)
    for name, text in files.items():
        (corpus / name).write_text(_vale_text(text))
    proc = subprocess.run(
        [_vale_binary(), f"--config={VALE_CONFIG}", "--output=JSON", str(corpus)],
        capture_output=True,
        check=False,
    )
    data: dict[str, list[dict[str, Any]]] = json.loads(proc.stdout) if proc.stdout.strip() else {}
    return proc.returncode, data


def _finding_lines(data: dict[str, list[dict[str, Any]]]) -> list[str]:
    lines: list[str] = []
    for fname, alerts in sorted(data.items()):
        for alert in alerts:
            match = alert.get("Match") or alert.get("Description", "")
            lines.append(f"{Path(fname).name}: {alert['Check']}: {match}")
    return lines


def test_ste_gate_passes_on_glossary_disposition_and_help(tmp_path: Path) -> None:
    code, data = _run_vale(tmp_path / "gate", _vale_corpus())
    findings = _finding_lines(data)
    assert code == 0, f"vale exited {code}:\n" + "\n".join(findings)
    assert findings == [], "STE violations in baste text:\n" + "\n".join(findings)


def test_ste_gate_is_deterministic(tmp_path: Path) -> None:
    files = _vale_corpus()
    code_first, data_first = _run_vale(tmp_path / "first", files)
    code_second, data_second = _run_vale(tmp_path / "second", files)
    assert code_first == code_second == 0
    assert _finding_lines(data_first) == _finding_lines(data_second)


@pytest.mark.parametrize(
    ("text", "check"),
    [
        (
            "The worker checks the labels and the pull request and the reviews and "
            "the current commit and the branches and the comments and the files "
            "and the tests now.",
            "STE.SentenceLength",
        ),
        ("The worker doesn't stop.", "STE.Contractions"),
        ("The watchdog drains the frontier.", "Vale.factory.Avoid"),
        ("The filter must be replaced each year.", "STE.Passive"),
        ("The worker finishes; the reviewer checks.", "STE.Semicolons"),
        ("A worker is making the item now.", "STE.Tenses"),
    ],
)
def test_ste_gate_rejects_each_violation_kind(tmp_path: Path, text: str, check: str) -> None:
    code, data = _run_vale(tmp_path / "control", {"control.txt": text})
    assert code != 0, f"vale passed a violating control for {check}"
    checks = {alert["Check"] for alerts in data.values() for alert in alerts}
    assert check in checks, f"expected {check} in findings, got {sorted(checks)}"


def test_ste_gate_checks_markdown_files_with_known_gap_baseline() -> None:
    """Vale checks .md files directly; operator.md is Tier 1, not yet rewritten.

    Baseline recorded 2026-12-19 with the pinned gate: 24 findings
    (7 IngForms, 7 Semicolons, 4 Avoid, 3 SentenceLength, 2 Passive,
    1 ParagraphLength). The count must not grow. Rollout #700 burns it
    to zero, then this file joins the hard corpus above.
    """
    proc = subprocess.run(
        [
            _vale_binary(),
            f"--config={VALE_CONFIG}",
            "--output=JSON",
            str(ROOT / "docs/operator.md"),
        ],
        capture_output=True,
        check=False,
    )
    assert proc.returncode in (0, 1), f"vale failed to run: {proc.stderr.decode()[:200]}"
    data: dict[str, list[dict[str, Any]]] = json.loads(proc.stdout) if proc.stdout.strip() else {}
    findings = sum(len(alerts) for alerts in data.values())
    assert findings <= 24, (
        f"docs/operator.md STE findings grew to {findings} (baseline 24); "
        "rewrite the added text or record a new baseline with rollout #700"
    )


def test_labels_corpus_covers_visible_root_help_and_four_example_explanations() -> None:
    visible = io.StringIO()
    assert entry_command.main(argparse.Namespace(factory_command=None), env={}, stdout=visible) == 0
    label_lines = [
        line.strip()
        for line in visible.getvalue().splitlines()
        if line.strip().startswith("baste labels ")
    ]
    assert len(label_lines) == 1
    texts = _parser_help_texts()
    assert texts["help-labels-top-level"].strip() == label_lines[0]
    root_prose = re.split(r" {2,}", label_lines[0], maxsplit=1)[1]
    assert _vale_text(texts["help-labels-top-level"]) == root_prose
    examples = [
        line.strip()
        for line in texts["help-labels-description"].splitlines()
        if line.strip().startswith("baste labels ")
    ]
    # The no-argument example starts with "baste labels" and column padding.
    assert len(examples) == 4
    for row in examples:
        syntax, prose = re.split(r" {2,}", row, maxsplit=1)
        assert _vale_text(row) == prose
        assert syntax not in _vale_text(row)


def test_labels_example_prose_still_fails_on_ste_violations(tmp_path: Path) -> None:
    code, data = _run_vale(
        tmp_path / "example",
        {"labels.txt": "  baste labels --audit    Check the labels; report changes."},
    )
    assert code != 0
    assert any(alert["Check"] == "STE.Semicolons" for alerts in data.values() for alert in alerts)
