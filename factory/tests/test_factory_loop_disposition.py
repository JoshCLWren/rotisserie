"""Jev chooses a looping item's next action; evidence decides when Jev cannot."""

from __future__ import annotations

from typing import Any

import factory_loop_disposition as disposition


def evidence(**overrides: Any) -> disposition.Evidence:
    values: dict[str, Any] = {
        "pr": 1,
        "title": "Normalize the API key",
        "stage": "factory:review",
        "loop_text": "4 of 5 worker runs changed nothing.",
        "reason": "work_failure",
        "runs": 5,
        "wasted": 4,
        "issue_state": "open",
        "real_files": 2,
        "real_lines": 10,
        "retries": 0,
        "splittable": False,
        "conflicted": False,
    }
    values.update(overrides)
    return disposition.Evidence(**values)


def answer(choice: str, probabilities: dict[str, float], confidence: float) -> dict[str, Any]:
    return {
        "model": disposition.MODEL,
        "usage": {"cost": 0.0001},
        "answers": {
            "dispose_1": {
                "type": "choice",
                "choice": choice,
                "probabilities": probabilities,
                "confidence": confidence,
            }
        },
    }


def test_evidence_fallback_repairs_a_small_real_diff() -> None:
    chosen = disposition.choose({1: evidence()}, api_key="")
    assert chosen[1].choice == disposition.REPAIR
    assert chosen[1].source == "evidence"


def test_evidence_fallback_supersedes_a_closed_issue() -> None:
    chosen = disposition.choose({1: evidence(issue_state="closed")}, api_key="")
    assert chosen[1].choice == disposition.SUPERSEDED


def test_evidence_fallback_requeues_a_large_diff() -> None:
    chosen = disposition.choose({1: evidence(real_files=20, real_lines=900)}, api_key="")
    assert chosen[1].choice == disposition.REQUEUE


def test_evidence_fallback_requeues_after_a_salvage_retry() -> None:
    chosen = disposition.choose({1: evidence(retries=1)}, api_key="")
    assert chosen[1].choice == disposition.REQUEUE


def test_a_confident_jev_choice_wins() -> None:
    def client(_payload: dict[str, Any], _key: str) -> dict[str, Any]:
        return answer("repair", {"repair": 0.8, "close_requeue": 0.2}, 0.8)

    chosen = disposition.choose({1: evidence()}, api_key="key", client=client, budget_cents=100)
    assert chosen[1].choice == disposition.REPAIR
    assert chosen[1].source == "jev"
    assert chosen[1].confidence == 0.8


def test_low_confidence_falls_back_to_evidence() -> None:
    def client(_payload: dict[str, Any], _key: str) -> dict[str, Any]:
        return answer("close_requeue", {"repair": 0.3, "close_requeue": 0.7}, 0.2)

    chosen = disposition.choose({1: evidence()}, api_key="key", client=client, budget_cents=100)
    assert chosen[1].source == "evidence" and chosen[1].choice == disposition.REPAIR


def test_an_unoffered_choice_falls_back_to_evidence() -> None:
    def client(_payload: dict[str, Any], _key: str) -> dict[str, Any]:
        return answer(
            "close_superseded",
            {"close_superseded": 0.8, "close_requeue": 0.2},
            0.8,
        )

    chosen = disposition.choose({1: evidence()}, api_key="key", client=client, budget_cents=100)
    assert chosen[1].source == "evidence"


def test_a_closed_issue_offers_supersede_and_a_splittable_issue_offers_split() -> None:
    closed = evidence(issue_state="closed", splittable=True)
    assert set(closed.options()) == {
        disposition.REPAIR,
        disposition.SUPERSEDED,
        disposition.REQUEUE,
        disposition.SPLIT,
    }


def test_an_unavailable_client_falls_back_to_evidence() -> None:
    def broken(_payload: dict[str, Any], _key: str) -> dict[str, Any]:
        raise RuntimeError("Jev unavailable")

    chosen = disposition.choose(
        {1: evidence(real_files=20, real_lines=900)}, api_key="key",
        client=broken, budget_cents=100,
    )
    assert chosen[1].source == "evidence" and chosen[1].choice == disposition.REQUEUE
