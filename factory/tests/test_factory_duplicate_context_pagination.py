"""The advisory duplicate context is emitted only for a complete history."""

from __future__ import annotations

import io
import json
import subprocess
from contextlib import redirect_stdout
from typing import Any
from unittest import TestCase
from unittest.mock import patch

import factory_duplicate_context as duplicate
from factory_review_policy import TRUSTED_COMMENT_LOGIN

REPO = "test/example"
PR = 17


def note(number: int) -> dict[str, Any]:
    return {
        "body": f"{duplicate.marker(PR, number)}\n{duplicate.HEADLINE} Parked #{number}",
        "user": {"login": TRUSTED_COMMENT_LOGIN},
    }


def full_page() -> list[dict[str, Any]]:
    return [note(18)] + [{} for _ in range(99)]


class DuplicateContextPaginationTests(TestCase):
    def invoke(self, pages: list[object]) -> tuple[str, list[str]]:
        calls: list[str] = []

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            path = args[-1]
            calls.append(path)
            if "--slurp" in args:
                return subprocess.CompletedProcess(args, 0, json.dumps(pages), "")
            page = int(path.rsplit("page=", 1)[1])
            payload = pages[page - 1]
            if isinstance(payload, subprocess.CompletedProcess):
                return payload
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

        output = io.StringIO()
        with patch.object(duplicate.subprocess, "run", side_effect=fake_run):
            with redirect_stdout(output):
                self.assertEqual(duplicate.main([str(PR), "--repo", REPO]), 0)
        return output.getvalue(), calls

    def test_complete_later_page(self) -> None:
        output, calls = self.invoke([full_page(), [note(19)]])
        self.assertEqual(output, " Context: Parked #18 Context: Parked #19")
        self.assertEqual(
            calls,
            [f"repos/{REPO}/issues/{PR}/comments?per_page=100&page={n}" for n in (1, 2)],
        )

    def test_unreadable_or_malformed_page_omits_all_context(self) -> None:
        for malformed in (None, {"message": "failed"}, [note(19), None]):
            with self.subTest(malformed=malformed):
                output, _ = self.invoke([full_page(), malformed])
                self.assertEqual(output, "")

    def test_failed_transport_or_invalid_json_omits_all_context(self) -> None:
        for status, body in ((1, ""), (0, "{"), (0, "")):
            with self.subTest(status=status, body=body):
                output, _ = self.invoke(
                    [full_page(), subprocess.CompletedProcess([], status, body, "")]
                )
                self.assertEqual(output, "")

    def test_history_past_bound_omits_all_context(self) -> None:
        output, _ = self.invoke([full_page() for _ in range(30)] + [[note(19)]])
        self.assertEqual(output, "")

    def test_exact_bound_with_empty_probe_is_complete(self) -> None:
        output, calls = self.invoke([full_page() for _ in range(30)] + [[]])
        self.assertEqual(output.count("Context: Parked #18"), 30)
        self.assertEqual(len(calls), 31)
