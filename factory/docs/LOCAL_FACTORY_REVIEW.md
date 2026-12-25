# Local factory independent review

The maintained instructions and launcher ship with the
[Codex Crouton adapter](../.agents/skills/crouton-factory-codex/SKILL.md).
See its [executable review path and installation instructions](../.agents/skills/crouton-factory-codex/references/review.md).

The repository command `node scripts/local-factory-acp-review.mjs` invokes that
single maintained implementation. Installed skills also include the same launcher
and reference, so local review does not depend on an unmerged repository wrapper.

## Import actual local reviews into canonical required checks

After the two actual local lanes complete, the repository owner can dispatch
`factory-local-review.yml` on `main` with the `evidence` JSON input. The workflow
uses trusted main code and its own bot credential; PR code never executes in
this attestation job. The importer verifies the GitHub run's actor, event,
workflow path and branch. Owner submission attests that the supplied original
reports and session metadata are genuine; this is not a new model review.

The payload contains `pr`, `issue`, full `head`, every local author/repairer in
`contributors`, `acceptance_reviewer` naming the actual lane that produced the
acceptance, the original independent reviewer's structured `acceptance`
object, and exactly two `lanes`. Every lane has a truthful `local-*` `identity`,
`head`, `kind` (`alpha-acp` or `codex`), actual `model`, `verdict: "approve"`, and
original `report`, and `state: "complete"`. The ACP lane additionally has its actual `session`, and `model_confirmed: true` from the launcher metadata; its
original report must end in `FACTORY_GATE_READY`. Never relabel a coordinator's
acceptance report as Alpha output. Do not submit secrets, raw transcripts, logs,
or production data. Incomplete or stale reports require fresh actual evidence.

Clear completed local review claims before submission. The importer rejects all active-owner conflicts and contributor self-review,
validates the original acceptance object against the fresh issue revision and
head, and records truthful local reviewer identities using existing semantic,
model and acceptance attestation formats. It then clears the PR for canonical
`factory:ci` reconciliation and triggers the existing serialized pass that works through all ready PRs. CI, implementation
delivery, unresolved feedback, dependency, main-health and production required checks
remain authoritative. This workflow does not merge directly and cannot waive
post-deployment acceptance requirements.

The historical `alpha-acp` lane kind is a wire identifier, not a model requirement.
Use live-model selection from the maintained launcher; record the actual confirmed
model rather than inferring it from the lane kind.

## Formal approval is the only merge signal

A merge is authorized only by the designated formal reviewer's (`RotisserieOven`,
`FACTORY_FORMAL_REVIEWER`) formal `APPROVED` GitHub review whose commit is the
PR's exact current head, with the reviewer distinct from the PR author. No label
ever grants approval: `factory:approved` is a legacy visibility label the drain
strips whenever no formal approval backs it, and stage/claim labels
(`factory:ready`, `factory:review`, `factory:ci`, owner and WIP labels) only
route work. Approved therefore implies mergeable implies merged: if the head
moves, the approval is stale and the PR returns to review; if it conflicts or
checks go red, it routes to repair; if main is red it waits in the drain queue,
which classifies the newest failed run and spends at most one failed-job rerun --
only a green rerun reopens merging, every other red stays a real break for repair.

Before posting a formal approval, the reviewer must verify on the current commit:
`mergeable == MERGEABLE` and required checks green, rechecking a bounded number
of times while GitHub reports `UNKNOWN`. Never approve into `UNKNOWN`,
conflicting, or red: post `CHANGES_REQUESTED` for a code verdict against the
head, or hold (no approval) naming the pending state. Post formal reviews only
as `RotisserieOven` with a per-command token, never printed or logged, and
verify author, state, and commit afterwards. The approval event triggers the
merge drain; the drain re-verifies head, approval, checks, mergeability, and
green main immediately before merging, serialized one PR at a time.

## Separate writer and reviewer identities

Adopters name both logins in `.rotisserie/config.toml`; they must differ:

```toml
[identities]
writer = "your-writer-account"
reviewer = "your-reviewer-account"
```

Invite the reviewer account as a collaborator with write access (formal
reviews need it), log it in once locally, and store its token as the
`FACTORY_REVIEWER_TOKEN` Actions secret (writer token:
`FACTORY_WRITER_TOKEN`). The reviewer token is injected per command only
into review jobs, where it becomes `GH_TOKEN` for posting the formal
`APPROVED` / `CHANGES_REQUESTED` review; implementation and repair jobs
have it stripped and can never post as the reviewer, and review jobs never
push code. Tokens are never printed or logged. A configured reviewer with
no token fails closed. Review bodies still carry the reviewer model line
and lane receipt, so the human/model behind the reviewer account stays
transparent. Credential separation is not model independence: the
provider/model-pair exclusion still decides who may review.


### Optional native approval on a reviewer-authored PR

The designated primary reviewer cannot native-approve its own PR. An adopter
may explicitly authorize its repository owner as the alternate in the trusted
main-branch `.rotisserie/config.toml`:

```toml
[identities]
alternate_reviewer = "your-repository-owner"
```

The same selector is used for recognizing and publishing native approvals.
The config's `[repository]` owner/name must identify the actual target and the
alternate must equal that repository owner, not an arbitrary login. It applies
only when the primary reviewer opened the PR. Without that opt-in, collisions
fail closed. The existing trusted publisher uses `FACTORY_OWNER_REVIEWER_TOKEN`
only in this case and verifies its authenticated login before publishing; no
new credential is required when the owner token is already configured. Ordinary
approval must still use the primary, with independent source review and current
CI gates unchanged. Environment-only alternate names are not authorization.
