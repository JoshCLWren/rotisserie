"""Record an outside agent's approval at a pull request's exact current head.

The merge gate (``factory_outside_approval.py``) accepts the owner account's
formal review or a comment that names the head SHA, carries a ``Model:`` line,
and ends with ``Verdict: approve``. GitHub rejects ``gh pr review --approve``
on your own pull request, so the comment is the only local path for a PR the
factory's own workers authored.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHub, GitHubError, obj, string

MIN_HEAD = 7


@dataclass(frozen=True)
class Approval:
    pr: int
    head: str
    model: str
    body: str
    dry_run: bool

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def comment_body(head: str, model: str, note: str = "", patch: str = "") -> str:
    """The exact comment shape the outside-approval gate recognizes.

    ``patch`` is the ``Patch-Id``/``Patch-Digest`` pair the gate compares to carry
    the approval across a rebase of an unchanged patch.
    """
    text = note.strip() or "Reviewed at the current head."
    if head[:MIN_HEAD].lower() not in text.lower():
        text = f"Reviewed at {head}. {text}"
    evidence = f"\n\n{patch}" if patch else ""
    return f"{text}{evidence}\n\nModel: {model}\nVerdict: approve"


def _patch(github: GitHub, number: int, head: str) -> str:
    """The patch lines for ``head``, or ``""`` when they cannot be pinned to it.

    The head is read again after the diff: if it moved, the diff may be a newer
    patch than the one reviewed, so no patch is bound and the approval stays
    head-only.
    """
    gate = runtime.module("factory_outside_approval")
    try:
        identity = gate.patch_identity(github.diff(number))
        again = string(obj(obj(github.repo_api(f"pulls/{number}")).get("head")), "sha")
    except GitHubError, ValueError:
        return ""
    return gate.patch_lines(identity) if identity and again == head else ""


def approve(
    github: GitHub,
    number: int,
    model: str,
    note: str = "",
    *,
    dry_run: bool = False,
) -> Approval:
    """Post the outside-approval comment, or return it unchanged in dry-run mode."""
    model = model.strip()
    if not model or any(character.isspace() for character in model):
        raise ValueError("Give one reviewer model id, for example opencode-go/subq-savant-1.4-free")
    raw = obj(github.repo_api(f"pulls/{number}"))
    head = string(obj(raw.get("head")), "sha")
    if len(head) < MIN_HEAD:
        raise ValueError(f"PR #{number} has no readable current head")
    body = comment_body(head, model, note, _patch(github, number, head))
    if not dry_run:
        github.gh("pr", "comment", str(number), "--repo", github.repo, "--body", body)
    return Approval(number, head, model, body, dry_run)
