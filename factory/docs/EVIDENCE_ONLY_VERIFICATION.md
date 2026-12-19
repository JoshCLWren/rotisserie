# Evidence-only issue completion

The existing dispatcher classifies an issue with exactly one structured
`Work type: acceptance-only` or `Work type: investigation` declaration as
verification-only. It attests the issue body digest, main SHA, issue number
and transactional worker claim. Entry executes the verification in its
trusted persistence job instead of launching a model. Ordinary workers
cannot supply their own verification verdict or mint an assignment.

The issue contract must be authored or last edited by the repository owner
or trusted Actions controller, with explicit `## Acceptance criteria` and
`## Verification checks` sections. The latter is a JSON object containing
one to thirty checks, covering every criterion in order (A1, A2, ...).
Model-generated split bodies are not closure authority: a split child must
have an owner-authored or owner-edited contract. Existing prose-only
acceptance tickets need structured checks before they can be completed; they
are never silently treated as successful. The issue receives the revision,
prior delivery provenance, and actual per-criterion evidence before closure.
For example, a previously merged caller migration can be verified with:

```json
{
  "prior_pr": 123,
  "checks": [
    {"criterion": "A1", "kind": "absent", "paths": ["frontend/src"], "text": "/v1/old/"},
    {"criterion": "A2", "kind": "contains", "paths": ["frontend/src/service.ts"], "text": "/v2/new"},
    {"criterion": "A2", "kind": "ci", "workflow": "ci.yml", "job": "Focused frontend tests"}
  ]
}
```

The optional prior PR is independently read and its merge commit must be an
ancestor of the exact main revision. The PR's final head must separately have
independent, trusted semantic-review evidence for the current commit recorded by merge time.
The verifier records both SHAs: a squash does not make the original PR
head an ancestor of main. Missing historical authorization is not success;
a current label or a review added after merge cannot supply it. This check
supports factory controller-attested historical approvals with an identified
producer. It does not infer external approvals or owner exceptions from
current PR labels, descriptions, or branch names. Literal source checks read committed
blobs (not the worktree), and every declared path must exist. A contains
check matches at least one path; an absent check matches none. CI requires a
completed named GitHub Actions job in an exact-SHA main push workflow from
the same repository. Checks are data, not shell commands. A criterion needing
deployed/authenticated QA must declare `authenticated-qa`; without a trusted
environment adapter this is explicitly capability-blocked. Missing, conflicting
or incomplete contracts never produce success. The owner can supply a corrected
contract and remove the blocker when the capability is available.

A failed observed regression re-enters the ordinary implementation lane at
the same issue/main generation. Any resulting PR must satisfy the executable
delivery and independent review required checks; acceptance-only typing no longer
exempts a PR from a real behavioral change. Manual-only, protected, acceptance
parent, outside ownership, open dependencies, successor PRs, stale revisions,
and lost claims prevent automatic completion.

The factory database records `verification_assignment`, `verification_started`,
`verification_authorized` and `verification_outcome` under the exact claim.
Authorization precedes closure; completion credit follows observed canonical
GitHub closure as completed. Dependency eligibility continues to use issue
state and the existing completion triggering event, not a special claim-clearing mechanism.
The terminal run event records action kind verify, with no model, saved
source, PR, merge, or deployment credit; only the verification outcome
records whether the issue contract was satisfied. No workflow permission
or scheduler is added. The controller also prints the canonical
`[factory-outcome]` / `[factory-outcome-class]` terminal lines (kind
`verify`, classes mirroring the factory database execution classes) so log readers
distinguish a verified or held evidence-only run from an unreadable worker
outcome; those lines carry no delivery credit either.

GitHub issue/branch state and the factory database are different systems: the controller
re-reads the live issue, claim, dependency and revision immediately before
closure, and observes the resulting state. It does not claim a cross-system
atomic transaction. A lost closure response can be reconciled only against
the same attested run and a trusted controller close event.
