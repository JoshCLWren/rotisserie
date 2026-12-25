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
missing sub-issue links. The JSON result also reports `missing_sub_issue_links`.
Each entry gives the local issue number and a numeric ID from GitHub.
The sub-issue API needs the database ID of the issue, not its issue number.
The plan fails if IDs are absent, duplicate, or in conflict.

The snapshot is read-only and does not authorize a write. Before a future
apply step, check the live identities and ownership again.
The result reports links outside the declared child set. It does not remove
them. Cross-repository links do not count as local children.

The command does not change prose or task lists outside the exact
`<!-- baste-epic-children -->` and `<!-- /baste-epic-children -->` block.
Duplicate, reversed, or malformed markers and incomplete reads fail closed.

This is the preview slice of #732. The command does not apply the edit. It
does not create sub-issue links. It does not refresh the list after plan
apply or child closure. This command changes no workflow, no user
configuration, no issue, and no child link.
