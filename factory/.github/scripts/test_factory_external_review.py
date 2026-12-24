"""Outside review recording (issue #191): only an independent model's review counts."""

from __future__ import annotations

import types

import factory_external_review as fe
import factory_outside_approval as approvals
import factory_review_exclusion as exclusion
import factory_review_policy as policy
import pytest

HEAD = "b" * 40
OLDER = "a" * 40
ACTIONS = {"GITHUB_ACTIONS": "true"}


class Ctrl(types.SimpleNamespace):
    def __init__(
        self,
        trailers: list[str],
        author_markers: list[str] | None = None,
        earlier: list[str] | None = None,
    ) -> None:
        super().__init__()
        self._review_policy = policy
        self._review_exclusion = exclusion
        self.REPO = "acme/widgets"
        self.trailers = trailers
        self.earlier = earlier or []
        self.author_markers = author_markers or []
        self.posted: list[str] = []
        self.labels: list[tuple[int, str, str]] = []
        self.provenance_status = "released-unattested"
        self.issue_acceptance = types.SimpleNamespace(
            report_from_text=lambda _body: object(),
            validate=lambda *_a, **_k: [],
            marker=lambda *_a: "<!-- acceptance -->",
            deferred_note=lambda _body: "",
        )
        self.repairs: list[dict[str, object]] = []

    def gh_json(self, args):
        models = [*self.earlier, *self.trailers]
        return [[{"commit": {"message": f"work\n\nModel: {m}"}} for m in models]]

    def repo_fetch(self, path):
        if path != f"commits/{HEAD}":
            return None
        message = "work\n\n" + "\n".join(f"Model: {m}" for m in self.trailers)
        return {"sha": HEAD, "parents": [{"sha": OLDER}], "commit": {"message": message}}

    def pr_json(self, number):
        return {
            "headRefOid": HEAD,
            "state": "OPEN",
            "isDraft": False,
            "labels": [],
            "headRefName": "x",
            "baseRefName": "main",
        }

    def labels_of(self, pr):
        return set()

    def active_factory_owner(self, labels):
        return None

    def model_comment_bodies(self, number):
        return self.author_markers

    def persist_repair_handoff(self, **kwargs):
        self.repairs.append(kwargs)

    def reconcile_provenance(self, **_kwargs):
        return {"status": self.provenance_status}

    def linked_issue_mode_for_pr(self, *_args):
        return 3, False

    def target_json(self, _number):
        return {"body": "issue body"}

    def implementation_delivery_gate(self, *_args):
        return {"decision": "pass", "reason": ""}

    def redact_review_text(self, text):
        return text

    def run_gh(self, args, **_kwargs):
        if "diff" in args:
            return types.SimpleNamespace(stdout="file.py\n")
        self.posted.append(args[-1])
        return types.SimpleNamespace(stdout="")

    def replace_factory_labels(self, number, owner, stage):
        self.labels.append((number, owner, stage))


def review(state: str = "APPROVED", model: str = "claude-opus-5-5", actor: str = "alice") -> dict:
    return {
        "user": {"login": actor},
        "commit_id": HEAD,
        "state": state,
        "body": f"Looks right.\n\nModel: {model}",
    }


@pytest.fixture
def ctrl(monkeypatch: pytest.MonkeyPatch):
    def make(
        *trailers: str, markers: list[str] | None = None, earlier: list[str] | None = None
    ) -> Ctrl:
        fake = Ctrl(list(trailers), markers, earlier)
        monkeypatch.setattr(fe, "_controller", fake)
        return fake

    return make


def test_review_by_the_head_commit_model_is_refused(ctrl) -> None:
    ctrl("claude-opus-5-5")
    with pytest.raises(ValueError, match="authored the current head"):
        fe.record(pr_number=4, head=HEAD, actor="alice", review=review(), environment=ACTIONS)


def test_review_by_the_recorded_head_author_is_refused(ctrl) -> None:
    marker = policy.agent_model_author_marker(pr=4, head=HEAD, model="claude-opus-5-5", agent="9")
    ctrl("gpt-5.2", markers=[marker])
    with pytest.raises(ValueError, match="authored the current head"):
        fe.record(pr_number=4, head=HEAD, actor="alice", review=review(), environment=ACTIONS)


def test_an_earlier_head_author_may_not_review(ctrl) -> None:
    # #890: every known contributor pair is excluded, not only the head author.
    older = policy.agent_model_author_marker(pr=4, head=OLDER, model="claude-opus-5-5", agent="9")
    head = policy.agent_model_author_marker(pr=4, head=HEAD, model="gpt-5.2", agent="12")
    ctrl("gpt-5.2", markers=[older, head], earlier=["claude-opus-5-5"])
    with pytest.raises(ValueError, match="authored the current head"):
        fe.record(
            pr_number=4,
            head=HEAD,
            actor="alice",
            review=review("CHANGES_REQUESTED"),
            environment=ACTIONS,
        )


def test_unresolved_head_earlier_author_review_routes_to_repair(ctrl) -> None:
    """No trailer and no head marker: the earlier recorded author is not a
    proven head author, so its review is not refused (repair on #573)."""
    older = policy.agent_model_author_marker(pr=4, head=OLDER, model="claude-opus-5-5", agent="9")
    fake = ctrl(markers=[older])
    result = fe.record(
        pr_number=4,
        head=HEAD,
        actor="alice",
        review=review("CHANGES_REQUESTED"),
        environment=ACTIONS,
    )
    assert result["verdict"] == "repair" and fake.repairs


def test_unresolved_head_approval_is_recorded(ctrl) -> None:
    """An unattributable head with released-unattested provenance still
    records an otherwise-valid outside approval under the owner ruling."""
    older = policy.agent_model_author_marker(pr=4, head=OLDER, model="claude-opus-5-5", agent="9")
    fake = ctrl(markers=[older])
    result = fe.record(
        pr_number=4, head=HEAD, actor="alice", review=review(), environment=ACTIONS
    )
    assert result == {"pr": 4, "head": HEAD, "verdict": "approve", "next": "factory:ci"}
    assert len(fake.posted) == 3


def test_independent_request_changes_routes_to_repair(ctrl) -> None:
    fake = ctrl("gpt-5.2")
    result = fe.record(
        pr_number=4,
        head=HEAD,
        actor="alice",
        review=review("CHANGES_REQUESTED"),
        environment=ACTIONS,
    )
    assert result["next"] == "factory:changes-requested"
    assert fake.repairs[0]["reviewer"] == "external-alice"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"user": {"login": "bob"}}, "not written by the claimant"),
        ({"commit_id": "c" * 40}, "not on the claimed head"),
        ({"state": "COMMENTED"}, "Approve or Request changes"),
        ({"body": "no model line"}, "exactly one 'Model:"),
    ],
)
def test_review_shape_is_checked_before_anything_is_written(ctrl, change, message) -> None:
    fake = ctrl("gpt-5.2")
    with pytest.raises(ValueError, match=message):
        fe.record(
            pr_number=4,
            head=HEAD,
            actor="alice",
            review={**review(), **change},
            environment=ACTIONS,
        )
    assert fake.posted == [] and fake.repairs == []


def test_recording_needs_trusted_actions(ctrl) -> None:
    ctrl("gpt-5.2")
    with pytest.raises(RuntimeError, match="trusted Actions"):
        fe.record(pr_number=4, head=HEAD, actor="alice", review=review(), environment={})


def test_external_reviewer_ids_parse_as_trusted_approvals() -> None:
    identity = fe.reviewer_identity("Some_Agent.Bot")
    assert identity == "external-some-agent-bot"
    marker = policy.review_marker(
        pr=4, head=HEAD, reviewer=identity, producer=None, verdict="approve"
    )
    assert policy.REVIEW_MARKER_RE.fullmatch(marker)
    assert policy.current_head_approvers([marker], pr=4, head=HEAD) == {identity}


SUMMARY_URL = "https://github.com/acme/widgets/pull/4#issuecomment-123"


def _summary_claim(fake, monkeypatch, *, comment=None, earlier_author="gpt-5.2"):
    row = {
        "body": f"Reviewed {HEAD}.\n\nModel: claude-opus-5-5\nVerdict: changes-requested",
        "user": {"login": "acme", "type": "User"},
        "author_association": "OWNER",
        "created_at": "2026-12-19T13:10:00Z",
        "html_url": SUMMARY_URL,
    }
    original = fake.repo_fetch

    def fetch(path):
        if path.startswith("pulls/4/reviews?"):
            return []
        if path.startswith("issues/4/comments?"):
            return [{**row, **(comment or {})}]
        if path == "pulls/4":
            return {"commits": 1, "head": {"sha": HEAD}}
        if path.startswith("pulls/4/commits?"):
            return [{"sha": HEAD, "commit": {"message": f"Prior work\n\nModel: {earlier_author}"}}]
        return original(path)

    monkeypatch.setattr(fake, "repo_fetch", fetch)
    return {
        "pr_number": 4,
        "head": HEAD,
        "actor": "acme",
        "offer_at": "2026-12-19T13:00:00+00:00",
        "evidence": SUMMARY_URL,
        "stage": "factory:changes-requested",
        "environment": ACTIONS,
    }


def test_same_account_summary_finishes_after_repair_stage_was_projected(ctrl, monkeypatch):
    fake = ctrl("gpt-5.2")
    result = fe.record_summary(**_summary_claim(fake, monkeypatch))
    assert result["next"] == "factory:changes-requested"
    assert len(fake.repairs) == 1
    assert fake.repairs[0]["reviewer"] == "external-acme"
    assert "Verdict: changes-requested" in fake.repairs[0]["findings"]
    assert fake.posted == []


@pytest.mark.parametrize(
    ("comment", "reason"),
    [
        ({"user": {"login": "someone-else"}}, "no current exact-head"),
        ({"created_at": "2026-12-19T12:59:59Z"}, "no current exact-head"),
        (
            {"body": f"{OLDER}\nModel: claude-opus-5-5\nVerdict: changes-requested"},
            "no current exact-head",
        ),
        (
            {"body": f"{HEAD[:12]}\nModel: claude-opus-5-5\nVerdict: changes-requested"},
            "no current exact-head",
        ),
    ],
)
def test_summary_must_be_current_and_by_the_claimant(ctrl, monkeypatch, comment, reason):
    fake = ctrl("gpt-5.2")
    with pytest.raises(ValueError, match=reason):
        fe.record_summary(**_summary_claim(fake, monkeypatch, comment=comment))
    assert fake.posted == [] and fake.repairs == []



@pytest.mark.parametrize("resource", ["issues/4/comments", "pulls/4/commits", "pulls/4/reviews"])
def test_summary_incomplete_history_cannot_record_or_release(ctrl, monkeypatch, resource):
    from factory_strict_pagination import IncompleteHistory

    fake = ctrl("gpt-5.2")
    args = _summary_claim(fake, monkeypatch)
    read = fake.repo_fetch

    def incomplete(path):
        if path == f"{resource}?per_page=100&page=1":
            return (read(path) + [{}] * 100)[:100]
        if path == f"{resource}?per_page=100&page=2":
            return None
        return read(path)

    monkeypatch.setattr(fake, "repo_fetch", incomplete)
    with pytest.raises(IncompleteHistory, match="unreadable history page"):
        fe.record_summary(**args)
    assert fake.posted == [] and fake.repairs == [] and fake.labels == []


@pytest.mark.parametrize("reported", [250, 251, 249, None])
def test_summary_commit_collection_count_is_required(ctrl, monkeypatch, reported):
    from factory_strict_pagination import IncompleteHistory

    fake = ctrl("gpt-5.2")
    args = _summary_claim(fake, monkeypatch)
    read = fake.repo_fetch
    rows = [
        {"sha": f"{i:040x}", "commit": {"message": "work\n\nModel: gpt-5.2"}}
        for i in range(1, 250)
    ] + [{"sha": HEAD, "commit": {"message": "head\n\nModel: gpt-5.2"}}]

    def capped(path):
        if path == "pulls/4":
            return {"commits": reported, "head": {"sha": HEAD}}
        if path.startswith("pulls/4/commits?"):
            page = int(path.rsplit("=", 1)[1])
            return rows[(page - 1) * 100 : page * 100]
        return read(path)

    monkeypatch.setattr(fake, "repo_fetch", capped)
    if reported == 250:
        assert fe.record_summary(**args)["next"] == "factory:changes-requested"
        assert len(fake.repairs) == 1
    else:
        with pytest.raises(IncompleteHistory):
            fe.record_summary(**args)
        assert fake.posted == [] and fake.repairs == [] and fake.labels == []


def test_summary_cannot_release_with_author_model_or_competing_owner(ctrl, monkeypatch):
    fake = ctrl("gpt-5.2")
    with pytest.raises(ValueError, match="authored a PR commit"):
        fe.record_summary(**_summary_claim(fake, monkeypatch, earlier_author="claude-opus-5-5"))
    args = _summary_claim(fake, monkeypatch)
    monkeypatch.setattr(fake, "active_factory_owner", lambda _: "factory:77")
    with pytest.raises(RuntimeError, match="worker owns"):
        fe.record_summary(**args)
    assert fake.posted == [] and fake.repairs == []


def test_projected_approval_still_requires_canonical_approval_and_acceptance(ctrl, monkeypatch):
    fake = ctrl("gpt-5.2")
    fake.provenance_status = "attested"
    args = _summary_claim(
        fake,
        monkeypatch,
        comment={"body": f"{HEAD}\n\nModel: claude-opus-5-5\nVerdict: approve"},
    )
    args["stage"] = "factory:ready"
    monkeypatch.setattr(approvals, "evaluate", lambda *_a, **_k: approvals.Approval(False, "held"))
    with pytest.raises(ValueError, match="approval is not valid"):
        fe.record_summary(**args)
    assert fake.posted == []
    monkeypatch.setattr(
        approvals,
        "evaluate",
        lambda *_a, **_k: approvals.Approval(True, "valid", HEAD, "claude-opus-5-5", SUMMARY_URL),
    )
    fake.issue_acceptance.validate = lambda *_a, **_k: ["missing acceptance"]
    with pytest.raises(ValueError, match="FACTORY_ACCEPTANCE_V1 report is invalid"):
        fe.record_summary(**args)
    assert fake.posted == []
    fake.issue_acceptance.validate = lambda *_a, **_k: []
    assert fe.record_summary(**args)["next"] == "factory:ready"
    assert len(fake.posted) == 3
    assert fake.labels == []


REVIEW_URL = "https://github.com/acme/widgets/pull/4#pullrequestreview-456"


def _commented_review(fake, monkeypatch, *, state="COMMENTED", **fields):
    args = _summary_claim(fake, monkeypatch, comment={"body": "discussion only"})
    read = fake.repo_fetch
    row = {
        "id": 456, "state": state, "commit_id": HEAD, "user": {"login": "acme"},
        "body": "One finding.\nModel: claude-opus-5-5\nVerdict: changes-requested",
        "submitted_at": "2026-12-19T13:20:00Z", "html_url": REVIEW_URL, **fields,
    }
    monkeypatch.setattr(
        fake, "repo_fetch", lambda p: [row] if p.startswith("pulls/4/reviews?") else read(p)
    )
    return {**args, "evidence": REVIEW_URL}


@pytest.mark.parametrize("url", [REVIEW_URL, REVIEW_URL.split("#")[0]])
def test_commit_bound_comment_review_hands_off_repair(ctrl, monkeypatch, url):
    fake = ctrl("gpt-5.2")
    args = _commented_review(fake, monkeypatch)
    assert fe.record_summary(**{**args, "evidence": url})["verdict"] == "repair"
    assert len(fake.repairs) == 1 and not fake.posted


@pytest.mark.parametrize("fields", [
    {"commit_id": OLDER}, {"submitted_at": "2026-12-19T12:59:59Z"},
    {"user": {"login": "other"}}, {"state": "DISMISSED"},
    {"user": {"login": "acme", "type": "Bot"}},
    {"body": "Model: claude-opus-5-5\nVerdict: approve"},
])
def test_invalid_comment_review_never_mints_trusted_approval(ctrl, monkeypatch, fields):
    fake = ctrl("gpt-5.2")
    args = _commented_review(fake, monkeypatch, **fields)
    with pytest.raises(ValueError):
        fe.record_summary(**args)
    assert not fake.repairs and not fake.posted

@pytest.mark.parametrize("other_time", ["13:10:00", "13:20:00", "13:30:00"])
@pytest.mark.parametrize("source", ["formal", "issue"])
def test_competing_receipts_cannot_resurrect_an_older_comment(
    ctrl, monkeypatch, other_time, source
):
    fake = ctrl("gpt-5.2")
    args = _commented_review(fake, monkeypatch)
    read = fake.repo_fetch

    def fetch(path):
        rows = read(path)
        stamp = f"2026-12-19T{other_time}Z"
        if source == "formal" and path.startswith("pulls/4/reviews?"):
            return rows + [{**rows[0], "id": 457, "state": "APPROVED",
                            "submitted_at": stamp, "html_url": REVIEW_URL + "7"}]
        if source == "issue" and path.startswith("issues/4/comments?"):
            return [{**rows[0], "created_at": stamp,
                     "body": f"{HEAD}\nModel: claude-opus-5-5\nVerdict: approve"}]
        return rows

    monkeypatch.setattr(fake, "repo_fetch", fetch)
    if other_time < "13:20:00":
        assert fe.record_summary(**args)["verdict"] == "repair"
        assert len(fake.repairs) == 1
    else:
        with pytest.raises(ValueError, match="ambiguous order|latest decisive|no current exact"):
            fe.record_summary(**args)
        assert not fake.repairs
    assert not fake.posted

def test_summary_approval_cannot_override_formal_request_changes(ctrl, monkeypatch):
    fake = ctrl("gpt-5.2")
    args = _summary_claim(
        fake, monkeypatch,
        comment={"body": f"{HEAD}\nModel: claude-opus-5-5\nVerdict: approve"},
    )
    read = fake.repo_fetch

    def fetch(path):
        if path.startswith("pulls/4/reviews?"):
            return [{"id": 101, "state": "CHANGES_REQUESTED", "commit_id": HEAD,
                     "submitted_at": "2026-12-19T13:01:00Z", "user": {"login": "acme"}}]
        return read(path)

    monkeypatch.setattr(fake, "repo_fetch", fetch)
    with pytest.raises(ValueError, match="cannot override a formal change request"):
        fe.record_summary(**args)
    assert not fake.repairs and not fake.posted
