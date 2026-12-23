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

The result contains the proposed parent body, whether it would change, and
missing sub-issue links. Links outside the declared child set are reported,
not removed. Cross-repository links do not count as local children. Existing
prose and task lists outside the exact `<!-- baste-epic-children -->` and
`<!-- /baste-epic-children -->` block remain untouched. Duplicate, reversed,
or malformed markers and incomplete reads fail closed.

This is the preview slice of #732. Applying the edit, creating sub-issue
links, and automatic refresh after plan apply or child closure are not
implemented. No workflow, adopter configuration, issue or child link changes
are performed by this command.
