"""Record an outside agent's approval at a pull request's exact current head.

The merge gate (``factory_outside_approval.py``) accepts the owner account's
formal review or a comment that names the head SHA, carries a ``Model:`` line,
and ends with ``Verdict: approve``. GitHub rejects ``gh pr review --approve``
on your own pull request, so the comment is the only local path for a PR the
factory's own workers authored.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

from rotisserie.factory_console.github import GitHub, obj, string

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


def comment_body(head: str, model: str, note: str = "") -> str:
    """The exact comment shape the outside-approval gate recognizes."""
    text = note.strip() or "Reviewed at the current head."
    if head[:MIN_HEAD].lower() not in text.lower():
        text = f"Reviewed at {head}. {text}"
    return f"{text}\n\nModel: {model}\nVerdict: approve"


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
    body = comment_body(head, model, note)
    if not dry_run:
        github.gh("pr", "comment", str(number), "--repo", github.repo, "--body", body)
    return Approval(number, head, model, body, dry_run)
