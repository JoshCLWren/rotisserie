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
are recognized as before. For a different adopter vocabulary:

```toml
[split]
class_labels = ["type:defect"]
[split.priority_labels]
"priority:P1" = 3
```

Only map priority and work-class labels, never claim/stage labels. No parent
status is copied. Factory enrollment and unowned are set on creation.

The trusted split sweep inspects open children while checking whether their
parent can close, using the same bounded GitHub GraphQL query. A missing
label is added only for a recorded parent/index/child relationship with the
exact marker and controller author. The sweep acquires the child's target
operation lease and re-reads its state before writing. Explicit class and
priority overrides, held issues and human-authored or title-only matches
are left alone. It never patches issue bodies or runs a new workflow.

Previously persisted plans without an explicit type cannot be safely
reclassified from paths alone. Missing types on old bodies require owner
review; do not delete split events, recreate children, or infer an
evidence-only contract. The operator diagnostic preserves all recorded IDs.
