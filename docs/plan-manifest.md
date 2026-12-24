# Epic manifest planning

The plan manifest service is the read-only prerequisite for issue #727.
It does not yet expose a `baste plan apply` command.

Construct a `Manifest` with decoded Markdown content, an epic title, optional
epic labels, shared defaults, and one or more `Child` records. Every child
has a unique uppercase key, a title, a body, optional labels, and explicit
dependencies. Dependencies name another manifest key or a positive issue
number such as `#7496`. Keep dependency and parent declarations out of the
authored Markdown: the renderer creates them.

Call `prepare(manifest)` before obtaining any remote issue numbers.
Preparation checks duplicate and reserved keys, unresolved placeholders,
cycles (with names), conflicting priority labels, and ownership metadata.
It validates the rendered dependency graph with the shared dependency parser
that the factory and `baste groom` use, using fictional numbers; those numbers
are never sent to GitHub. It also refuses dependency wording inside a sentence
of authored text, such as "blocked by #9".

Call `render(prepared, epic_number=..., numbers=...)` for a complete allocation.
The same renderer is used for planned and already allocated numbers; it rejects
missing, duplicate, nonpositive, or externally conflicting issue numbers.
Placeholders such as `{ETAG}` and `{EPIC}` become issue references. Child
priority overrides a default priority. Managed label names are normalized
case-insensitively before validation and priority selection; conflicting
priorities and reserved stages remain invalid regardless of case. Custom
label spelling is retained. The standard new-task labels are included in the
rendered data, not applied. Each child contains its plan key
marker, scoped by its generated epic relationship; a future apply implementation
must match both, not a bare key across the entire repository.

The output is immutable: the epic task links, topological child order, issue
titles, bodies, labels and exact dependency numbers can be shown without network
access. It is not a receipt of issue creation.

YAML/file loading, tier and evidence settings, stable marker discovery on
GitHub, idempotent apply, operator CLI and UI integration, and real issue/label
writes are separate remaining work. Do not construct remote requests directly
from unvalidated input.
