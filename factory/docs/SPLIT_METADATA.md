# Split-child metadata

The split worker must supply an explicit `work_type` for each child:
implementation, docs-only, test-only, planning, acceptance-only, or
investigation. The controller renders exactly one structured declaration and
one path per Files bullet; conflicting headers and impossible delivery scopes
quarantine the entire plan before issue creation. Verification-only children
still require an owner-authored or owner-edited contract; the generated plan
cannot authorize closure. See [Evidence-only verification](EVIDENCE_ONLY_VERIFICATION.md).

New children receive the strongest scheduling label on the live parent, not
all priority labels. An unprioritized parent remains unprioritized. A child
of a user-reported bug retains that scheduling lane and its parent reference,
not the individual `user-reported` label. The baseline Ralph/priority labels
are recognized as before. For a different repository using Rotisserie vocabulary:

```toml
[split]
class_labels = ["type:defect"]
[split.priority_labels]
"priority:P1" = 3
```

Only map priority and work-class labels, never claim/stage labels. No parent
status is copied. Registration in the factory label system and the unclaimed state are set on creation.

The trusted split periodic check-and-cleanup pass inspects open children while checking whether their
parent can close, using the same bounded GitHub GraphQL query. A missing
label is added only for a recorded parent/index/child relationship with the
exact marker and controller author. The periodic check-and-cleanup pass acquires the child's target
operation claim and re-reads its state before writing. Explicit class and
priority overrides, held issues and human-authored or title-only matches
are left alone. Child modifications consume the existing periodic check-and-cleanup pass action
budget. Defining the provenance label, if needed, is a separate repository
operation, attempted at most once per periodic check-and-cleanup pass process. The periodic check-and-cleanup pass never
patches issue bodies or runs a new workflow.

Previously persisted, trusted plans without an explicit type resume under
their original contract after revalidation. The controller retains their
recorded child IDs and does not infer a type, rewrite a body or authorize
evidence-only closure. Newly submitted plans always require explicit types.
Recovery without a recorded ID requires an exact marker on a bot-authored
issue; an unrelated issue is never adopted just because its title matches.
