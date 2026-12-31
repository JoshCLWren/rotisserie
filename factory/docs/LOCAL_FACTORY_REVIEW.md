# Local factory independent review

Local and manual independent reviews follow the same review, approval, CI, and
automerge policy as remote reviews. They are a first-class review source when
the owner enables them, and the owner can turn local/manual review on or off.
They are not a separate ceremonial process or a permanent substitute for
autonomous delivery.

The maintained instructions and launcher ship with the
[Codex Crouton adapter](../.agents/skills/crouton-factory-codex/SKILL.md).
See its [executable review path and installation instructions](../.agents/skills/crouton-factory-codex/references/review.md).

The repository command `node scripts/local-factory-acp-review.mjs` invokes that
single maintained implementation. Installed skills also include the same launcher
and reference, so local review does not depend on an unmerged repository wrapper.

## Review contract

- Reviewer independence is best effort against the model/provider pair that
  authored the PR head or last repair; unknown accepts. Do not exclude all
  historical contributors.
- Review is source-only at the current head; never edit, rebase, merge, push,
  run tests, or poll CI. Required CI must be green before review and merge.
- Approval may be a formal `APPROVED` review or an approval receipt/comment
  ending in `Verdict: approve`. `RotisserieOven` and `JoshCLWren` may approve
  each other; the factory switches to the alternate reviewer account when the
  author is the reviewer.
- Approval is PR-level and durable across later pushes, rebases, main syncs,
  conflict repairs, and CI repairs until an explicit later rejection. Preserve
  existing approval and review evidence.
- Actionable findings remain blocking until fixed/rebutted and independently
  accepted. A new push does not clear earlier findings.
- If a review would approve after a minor repair, rebase, or metadata/body
  correction, do not require another review round: automerge with green CI and
  no unresolved findings. Do not automatically trigger fresh review of an
  unchanged head.
- Assignments/attempts count for measurement; no closure/re-age threshold is set
  here. Provider capacity failures are never charged to the PR.

## Import actual local reviews

The owner can dispatch `factory-local-review.yml` on `main` with the `evidence`
JSON input. The workflow uses trusted main code and its own bot credential; PR
code never executes in this attestation job. The importer verifies the GitHub
run's actor, event, workflow path and branch, and records truthful local reviewer
identity in existing semantic/model/acceptance formats. It does not merge
directly; the normal approval/automerge path performs the merge. Clear completed
local review claims before submission. Do not submit secrets, raw transcripts,
logs, or production data.

## Separate writer and reviewer identities

Adopters name both logins in `.rotisserie/config.toml`; they must differ:

```toml
[identities]
writer = "your-writer-account"
reviewer = "your-reviewer-account"
```

Invite the reviewer account as a collaborator with write access (formal reviews
need it), log it in once locally, and store its token as the
`FACTORY_REVIEWER_TOKEN` Actions secret (writer token:
`FACTORY_WRITER_TOKEN`). The reviewer token is injected per command only into
review jobs; implementation and repair jobs have it stripped and cannot post as
the reviewer. Tokens are never printed or logged. A configured reviewer with no
token fails closed.

### Alternate reviewer account

An adopter may explicitly authorize its repository owner as the alternate in
the trusted main-branch `.rotisserie/config.toml`:

```toml
[identities]
alternate_reviewer = "your-repository-owner"
```

The same selector is used for recognizing and publishing approvals. When the
primary reviewer opened the PR, the factory uses the configured owner/alternate
token to post the formal approval without blocking. Environment-only alternate
names are not authorization.

## Green CI and automerge

Green required CI must exist before a review is assigned and when the PR is
merged; never review red CI. As soon as the PR is approved or a reviewer's
stated condition is satisfied with green CI and no unresolved blocking findings,
automerge immediately. Rebase and minor repairs must not hold a PR open for
redundant review or ceremony.
