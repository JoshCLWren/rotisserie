# Epic child-list preview

Run:

```sh
baste epic sync issue:123 --repo OWNER/REPO --dry-run
baste epic sync issue:123 --repo OWNER/REPO --json
```

Both forms are read-only. The command reads the parent, every page of open
and closed issues, and every page of its current GitHub sub-issues. A child
declares its parent with the existing standalone `Part of #123.` link.
Pull requests and incidental references are not children. Use a `phase:NAME`
label, or a `## Phase NAME` / `## Phase` heading followed by a name.
Task states and declared dependencies are displayed in phase and issue-number
order.

The result contains the proposed parent body, the `body_changed` flag, and
missing sub-issue links. The JSON result also reports `missing_sub_issue_links`
with the local issue number and the distinct numeric GitHub issue database ID
needed by the sub-issue API. Missing, duplicate, or conflicting IDs prevent
a plan. This is a read-only snapshot, not authorization to write; an eventual
apply path must revalidate live identities and ownership. Links outside the declared child set are reported,
not removed. Cross-repository links do not count as local children. Existing
prose and task lists outside the exact `<!-- baste-epic-children -->` and
`<!-- /baste-epic-children -->` block remain untouched. Duplicate, reversed,
or malformed markers and incomplete reads fail closed.

This is the preview slice of #732. The command does not apply the edit. It
does not create sub-issue links. It does not refresh the list after plan
apply or child closure. This command changes no workflow, no user
configuration, no issue, and no child link.
