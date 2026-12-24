# Where the Needs column comes from

In the default branch of the user repository, list each check in
`.rotisserie/config.toml`. Give the path patterns and the tools for each
check. For example:

```toml
[[job_needs.checks]]
name = "browser audit"
paths = ["ui/*.audit.ts"]
tools = ["node", "browser"]
```

Patterns match paths relative to the repository root. The `*` pattern can
span directories. Tools are `rust`, `postgres`, `node`, `browser`, `python`,
and `workflows`. A disposable PostgreSQL binary satisfies `postgres`. It does
not require Docker.

A pull request uses its changed files. New files and deleted files count too.
An issue uses paths that its title or body names. The path must exist on the
default branch. An issue also uses unique file suffixes.

It also uses a proposed file under a known folder. A named folder uses
its actual files.

The board shows the union of the tools from the matching rules. It does not
show tool names from prose or labels. With no named files, it reports
**Not known**. With no matching rules, it also reports **Not known**. It
never reports "any".

A user repository with no check rules shows no tool
requirements. Configure check rules to show them. This board result is
advisory. The claim syntax does not change.
