# Where the Needs column comes from

In the adopter's default branch, list each check's path patterns and the tools
it runs in `.rotisserie/config.toml`. For example:

```toml
[[job_needs.checks]]
name = "browser audit"
paths = ["ui/*.audit.ts"]
tools = ["node", "browser"]
```

Patterns match repository-relative paths (`*` can span directories). Tools are
`rust`, `postgres`, `node`, `browser`, `python`, and `workflows`. A disposable
PostgreSQL binary satisfies `postgres`; it does not require Docker. A pull
request uses its changed files, including newly added or deleted files. An
issue uses paths named in its title or body that exist on the default branch,
unique file suffixes, or a proposed file under a known folder. A named folder
uses its actual files. The board shows the union of matching tools, not tool
names found in prose or labels. With no named files or no matching rules it
reports **Not known**, not “any”. Adopters without check rules will see no
tool requirements until they configure them. This board result is advisory;
the existing claim syntax is unchanged.
