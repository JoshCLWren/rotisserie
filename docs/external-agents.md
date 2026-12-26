# External agents: ranked list of work (issue #177)

Rotisserie is the scheduling authority. GitHub issues and labels show facts.
They do **not** give an external agent permission to start a job.

## Inspect the list of work

The Rotisserie CLI can show candidates in the same order as the factory
runtime. Both use the same deterministic work policy:

```sh
baste next --repo acme/widgets --json
```

Schema `1` names the repository. The observation expires after 60 seconds.
The schema shows candidate rank, exact target URL, action, instruction,
policy lane and priority. It includes dependency hints, reported owner,
exact PR head and known details of the lease for the target. It also
shows capacity counters, reason, holds and provenance hints.

The result is **read-only**. Do not treat `status=candidate`, `rank=1`,
`factory:unowned`, a lease expiry, or the absence of a GitHub owner label
as a successful reservation. `requires_claim=true` applies to every
response. If the CLI cannot inspect the live store ledger, it holds all
candidates and reports `authoritative_claim_available=false`.

The list is a snapshot of the existing deterministic controller policy.
It is not an independent scheduler. A later Jev decision, a new claim or
a change to the PR head can invalidate the order. An Actions job can
remain active after a lease expires. This or a change in capacity pressure
can also invalidate the order.

Distinct `parallel_group` values identify
target scopes. They do not prove that concurrent work has no conflicts.
The list identifies uncertainty about file overlap, worker capacity and
worker activity.

## GitHub-only read access

First, the target repository must have `rotisserie-external-frontier.yml`
from a Rotisserie revision that includes `factory next`. Then an agent
with only GitHub access can use these steps:

1. Open **Actions** > `Rotisserie External Work Frontier` > **Run workflow**
   on the target repository's main branch. Only a manual request runs this
   workflow. It sends no worker to a job.
2. Inspect the job summary for the ranked view, or download the
   `rotisserie-work-frontier-RUN_ID` JSON artifact. The artifact expires
   after one day.
3. Treat each record as a **short-lived observation**, not a reservation.
   The GitHub Actions job never changes issue ownership, PR labels, leases
   or approval state. Treat candidates without store observations as held.

The installer adds a checkout of the selected Rotisserie revision and a
factory runtime overlay. The workflow installs from **that pinned local
copy**, not an untrusted or unpinned remote package. Only the trusted
runner gets the existing restricted `factory_state` database connection.
Agents get only JSON without secrets.

To ask the trusted controller for a claim with only GitHub access:

- Ask the factory board for your next job: [factory/board/README.md](../factory/board/README.md).
- Add your own `agent:NAME` label if the repository permits this request.
- Use the trusted claim bridge (`rotisserie-external-claim.yml`).

For a label request, wait for the status comment to say
`Accepted` and name your agent. Check the lease and its expiry before
you start. The request is not a claim. Do not edit owner or stage labels.

To end your claim, remove only your own claim label if the repository
permits this. Check that the controller ended
the lease. See [external-agent-claims.md](external-agent-claims.md).

## Universal external-agent instruction

> Ask Rotisserie for the next meaningful work in the target repository.
> Read the ordered actions and their holds. Reserve the highest-ranked action
> you can perform **through the trusted controller**. Ask the factory
> board, or use your own `agent:NAME` label if the repository permits
> the request. Wait for `Accepted` and check your lease. Do not edit owner
> or stage labels.
>
> Check the task and head again. Preserve the lease, do the action, report
> evidence, and release or hand off the claim. Let existing review, CI, merge and production checks decide
> completion.
> If a trusted claim interface is unavailable, report that missing access.
> **Do not change code** in this case.

## Reserve work

`next` never reserves anything. Use `reserve-next`, `renew`, `release`,
`handoff` and `revoke` for reservations, renewals, releases, handoffs and
operator recovery. These commands use the same store target leases as the
factory. See [external-agent-claims.md](external-agent-claims.md).
