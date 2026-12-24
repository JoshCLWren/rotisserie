"""Paired rollback must verify custody at the real GitHub writer boundary."""

from __future__ import annotations

import json
import subprocess

import pytest
from tests.test_factory_routine_review_receipt import WORKER
from tests.test_factory_routine_review_receipt import controller as controller


@pytest.mark.parametrize(
    "mode",
    [
        "stale-before",
        "new-owner",
        "conflicting-owner",
        "external-claim",
        "unreadable",
        "lost-ack",
        "stale-after",
        "wrong-readback",
        "confirmed",
    ],
)
def test_exact_rollback_real_writer_fresh_fence_and_single_shot(
    controller, monkeypatch, mode
) -> None:
    owner = f"factory:{WORKER}"
    remote = {
        "number": 4,
        "state": "open",
        "body": "Issue",
        "labels": [{"name": name} for name in ("factory", owner, "design")],
    }
    if mode == "new-owner":
        remote["labels"][1] = {"name": "factory:81"}
    if mode == "conflicting-owner":
        remote["labels"].append({"name": "factory:81"})
    if mode == "external-claim":
        remote["labels"].append({"name": "factory:claimed"})
    writes = []
    reads = []
    observations = []
    monkeypatch.setenv("FACTORY_GH_RETRY_DELAYS", "0")
    monkeypatch.setattr(
        controller, "target_json", lambda number: reads.append(number) or remote.copy()
    )
    monkeypatch.setattr(
        controller, "refresh_discovery_after_label_change", lambda *a: observations.append(a)
    )

    def fence():
        assert reads, "must consult custody only after live target read"
        if mode == "unreadable":
            raise RuntimeError("synthetic store outage")
        return mode != "stale-before" and not (mode == "stale-after" and writes)

    def gh(cmd, **kwargs):
        assert cmd[:4] == ["gh", "api", "--method", "PUT"]
        names = json.loads(kwargs["input"])["labels"]
        writes.append(names)
        remote["labels"] = [{"name": name} for name in names]
        if mode == "lost-ack":
            return subprocess.CompletedProcess(cmd, 1, "", "unexpected end of JSON input")
        if mode == "wrong-readback":
            remote["labels"].append({"name": "unrelated"})
        return subprocess.CompletedProcess(cmd, 0, "[]", "")

    monkeypatch.setattr(controller.subprocess, "run", gh)
    args = (4, "factory:unowned")
    kwargs = {"expected_owner": owner, "rollback_fence": fence}
    if mode == "lost-ack":
        with pytest.raises(controller.claim_labels.UncertainClaimPut):
            controller.replace_factory_labels(*args, **kwargs)
    elif mode == "unreadable":
        with pytest.raises(RuntimeError, match="store outage"):
            controller.replace_factory_labels(*args, **kwargs)
    else:
        assert controller.replace_factory_labels(*args, **kwargs) is (mode == "confirmed")
    if mode in ("stale-before", "new-owner", "conflicting-owner", "external-claim", "unreadable"):
        assert not writes
    else:
        assert writes == [["design", "factory", "factory:unowned"]]
    assert bool(observations) is (mode == "confirmed")
    if mode == "confirmed":
        assert reads == [4, 4]
