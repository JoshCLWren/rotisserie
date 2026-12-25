# Factory operator console

## Hosted control room (GitHub Pages)

A repository using Rotisserie's hosted dashboard (its GitHub Pages site) is generated from the **same** `src/rotisserie/web_ui.html` and `web_ui.js` as `rotisserie web`.
The public GitHub Pages interface reads sanitized factory snapshots from the
`factory-status-live` branch, and does not use a separate controller or
database. The publishing workflow preserves the previous detailed status HTML
as `legacy-dashboard.html` and publishes `factory-status-snapshot.json`
alongside `factory-stats.json`.

**Snapshots are not live operator evaluations.** Signed out, the page shows
status, merges, health, outcomes and reliability from the published snapshot
with its timestamp. Every other view says "Sign in with GitHub to use this".
The provider and model pickers show published history only, and no
historical model can be chosen.

Signed in, the other views (Work queue and Why?, claims, settings, PR checks,
review and conflicts, item follow, runs and history, incidents, the unstick
preview, and live providers and models with their switches) run the same
`baste ... --json` reads in the repository using Rotisserie's read-only
`rotisserie-operator-read.yml` workflow. The page batches reads that start
together into one run, keeps each result for one minute, and labels it with
its GitHub run and observation time. A Refresh button drops the cached
results. Signing out or an expired session drops them too.

### GitHub administrator access

The hosted dashboard has a **Sign in with GitHub** button. It opens GitHub's
normal browser authorization screen and returns the operator to the same
control room. No personal access token, developer-token creation, or manually
pasted credential is required.

`[dashboard] auth_url` in `.rotisserie/config.toml` names the hosted API prefix for sign-in, dispatch, and run results.
The [hosted ownership boundary](adr/0002-hosted-control-room-boundary.md) specifies the portable dispatch adapter and its cutover required checks. The GitHub OAuth
authorization-code flow uses PKCE, a signed, HTTP-only, SameSite=Lax state
cookie, and a server-side code exchange. The GitHub access token and client
secret never enter the public HTML or browser. The bridge verifies GitHub's
`/user` identity and issues a 20-minute signed Rotisserie-only session. The
public page consumes it from a URL fragment, promptly clears that fragment
from browser history, and retains only the short-lived Rotisserie session in
sessionStorage. The session is checked server-side on **every** operator
request and expires automatically.

The existing public snapshots remain completely read-only without login.
Commands from a signed-in administrator go to the sign-in service, which
enforces the GitHub user ID allowlist and the exact Pages origin, then
dispatches the JSON request to `rotisserie-operator.yml` (writes) or
`rotisserie-operator-read.yml` (reads). The workflows enforce the shared
command contract, claims and factory policies. The page waits for the run,
then shows the CLI's own result and the operator run's conclusion: a
rejection such as "Invalid provider/model identifier" appears in the page.
For `run`, the page first checks the model against the live model list and
refuses a model that is not listed, turned off or unavailable.

#### What the sign-in service provides

| Endpoint | Behavior |
| --- | --- |
| `POST <auth_url>/dispatch` | Accept `read` and explicitly enabled operations from `WRITE_OPERATIONS` in `control_contract.py`. Dispatch `read` to `rotisserie-operator-read.yml` and the others to `rotisserie-operator.yml`, with the request JSON as the `request` input. Return `run_id` and `run_url` from GitHub's dispatch response (API version 2026-03-10 returns `workflow_run_id` and `html_url`). |
| `GET <auth_url>/runs/<run_id>` | Check the session. Read the run and refuse any run that is not one of those two workflows in the repository using Rotisserie. Return `run_id`, `run_url`, `status` and `conclusion`. When the run is completed, download the artifact `rotisserie-operator-<run_id>`, unzip its single JSON file (refuse more than 1 MB) and return it as `result`, or `null` when there is none. |

With an older service that returns no `run_id`, a write shows "accepted by
GitHub" only and live reads say the service cannot report results.

The initial administrator is GitHub user ID **4014199** (`JoshCLWren`).
Additional administrators require a trusted configuration update to
`ROTISSERIE_ADMIN_GITHUB_IDS` on the Rust host, not a frontend change.
The GitHub workflow separately restricts the identity of the service account
that dispatches it.

#### Operator workflows and their results

Two installed callers run hosted requests. Both check the dispatching GitHub
user ID against `ROTISSERIE_ADMIN_GITHUB_IDS` before they check out code, and
both validate the request with `src/rotisserie/control_contract.py`, the same
module that `rotisserie web` uses.

| Workflow | Accepts | Token |
| --- | --- | --- |
| `rotisserie-operator.yml` | one write operation (`run`, `claim`, `settings`, ...) | issues, pull requests and actions write |
| `rotisserie-operator-read.yml` | `{"operation": "read", "reads": [...]}`, up to 8 read commands | read-only, plus the factory database (read-only token) |

Each run writes one JSON result and uploads it as the artifact
`rotisserie-operator-<run id>` (kept one day), also when the command is
rejected or fails. A write result holds `request_id`, `operation`, `command`,
`exit_code` and `result` (the CLI's own `--json` output). A read result holds
`request_id`, `exit_code` and `reads`, one entry per read with `name`,
`query`, `command` and `result`. In a public repository any signed-in GitHub
user can download artifacts. The CLI JSON holds no credentials.

#### One-time GitHub OAuth App provisioning

The OAuth client must exist before publishing the hosted sign-in UI.

1. Under GitHub **Settings → Developer settings → OAuth Apps**, register
   `Rotisserie Factory Control Room`.
2. Homepage: the repository using Rotisserie's GitHub Pages URL.
3. Authorization callback:
   `<auth_url>/callback`.
4. Add `ROTISSERIE_GITHUB_OAUTH_CLIENT_ID` and the sensitive
   `ROTISSERIE_GITHUB_OAUTH_CLIENT_SECRET` to the sign-in service's production
   environment, never to GitHub Pages or source control.
5. Confirm the service's `GITHUB_TOKEN` has permission to dispatch
   Actions in the repository using Rotisserie, and verify an allowed login, denied
   login, expired session, and authenticated dispatch before cutting over Pages.

The public UI is intentionally deployed **after** the sign-in bridge is
configured and verified. There are no alternate credential prompts or
unrequested fallbacks.

## Local web control room

The browser interface uses the same `baste` commands and your existing `gh`
authentication. It does **not** install or start an additional controller:

```bash
rotisserie web --repo acme/widgets
```

This opens `http://127.0.0.1:8765/`. Omit `--repo` from a checkout containing
`.rotisserie/config.toml` or a GitHub `origin` remote. Use `--port 0` to
choose an available local port, or `--no-browser` to suppress automatic opening.

The dashboard shows current workers, merges, queue eligibility, health,
provider/model discovery, reliability, outcomes, claims and settings.
The launch form supports next eligible work, a chosen issue or PR, exact model
IDs, normal/forced scheduling, explicit takeover and optional worker assignments.
PR actions include independent review, CI repair, review feedback and conflicts.

**Operator actions are real**: Launch, Cancel, Prioritize, Sync, Unstick,
Update Setting, Doctor Fix and Release Expired Leases call the existing
CLI under a bounded allowlist. The browser explicitly asks for confirmation;
the factory remains responsible for claim, authorization and CI guards.
Launch uses `--no-wait`, so *submitted* means GitHub accepted the request,
**not** that the model started; use the linked Actions run or Workers page
to follow it. Sync defaults to claimed/queued mode, never `--now`.
Unstick previews from live state, then replans when executed.

The Work queue page has an item tracker for one issue or PR: Follow (state,
stage, owner, checks, claim labels and the linked issue), Claim runs, History,
Claim and Finish claim. Claim and Finish claim use `--no-wait`: they change the
label and return, and the label claim controller answers on the item. The item
tracker also shows Estimate. The PR workbench reads checks for a PR or for
`main`, and Close PR closes a pull request and the issue it delivers after it
asks for a reason and a confirmation. The Diagnostics page reads the GitHub API
limits and the automatic pauses, and resets quota automatic pauses after a confirmation. Both
automatic pause controls go through the trusted workflows (`--via github`) locally; the
hosted read workflow reads automatic pauses from the factory database directly. Run history lists the
failed worker runs of the last 10 hours. Back up factory store starts
`baste store export` with `--no-wait`. Migrate store (dry run) starts `baste store migrate --dry-run`,
and Migrate store starts the real copy after a confirmation. Read store run
shows the result of a backup or migration run by its ID. Store
schema reads `baste schema` (the hosted page runs it in the read workflow), and
Apply store schema runs `baste schema --apply --via github` after a
confirmation. `tests/test_control_parity.py` checks that every `baste`
command has a control in both control rooms, or a reason in
`src/rotisserie/control_parity.py` why it has none. The Diagnostics page starts a
label doctor dry run or repair on GitHub and links the run. The Models page
lists each provider with its switch (on, or off with the reason) and turns a
provider or one of its models off or on. Turning off needs a reason and a
confirmation.

The server only binds IPv4 loopback, checks the localhost Host/Origin, requires
a per-process session token for every API request, does not accept shell
commands, and never sends `gh` credentials to the browser. It is a single-user
local operator tool, not a public, remotely hosted multi-user dashboard.
Stop it with Ctrl+C. If GitHub or the installed factory is unavailable,
panels show a failure instead of inventing state.


`baste` operates a software factory installed from `factory/`
in a repository using Rotisserie. It replaces operator scripts local to the repository using Rotisserie.

```bash
baste run opencode-go opencode-go/hy4-flash-free --force
baste status      # who is working on what: provider, model, state, how long
baste report      # what merged, what failed and why, is it running
baste stats       # which providers and models actually deliver
baste settings    # limits, worker counts and priority order
baste why issue:N # why an issue is or is not being picked up
baste refill      # keep local worker lanes hot: claims, queue, next dispatch
baste drain       # arm every approved PR for auto-merge (dry run by default)
baste unstick     # start the workers that clear the bottleneck
baste outcomes    # did the requested work actually happen
baste scorecard   # collisions and stalls as leading indicators, not delivery volume
baste burndown    # how long to close the open issues at the active-lane pace
baste close pr:N --reason TEXT  # close work that should not be done
baste reopen pr:N --yes  # undo a factory closure: release the park, re-age it, reopen
baste parks       # what the factory parked: each head and the reason
baste checks pr:N # why its checks fail, in one line each
baste review pr:N # whose approval counts: known self-review vs missing metadata
baste allow-self-review pr:N  # owner exception: the head author may review this head
baste groom inventory  # the whole open backlog, with evidence per item
baste doctor      # is the factory itself healthy
baste doctor --preflight  # is this console trustworthy before an agent's first read
baste limits      # GitHub API requests remaining and reset times
baste conflicts pr:N  # which of its files main also changed, and where
baste refresh     # merge main into approved branches; dry run by default
```

The repository is taken from `--repo owner/name`, `FACTORY_REPO`, the nearest
`.rotisserie/config.toml`, or the `origin` remote, in that order. The console
uses your existing `gh` login (it needs `repo` and `workflow` access).

## Install

Rotisserie is private, so install it from GitHub with your SSH access:

```bash
uv tool install "git+ssh://git@github.com/JoshCLWren/rotisserie.git"
baste --help
```

Upgrade with `uv tool upgrade rotisserie`.

### Keep it current, and keep the board live

On a computer that stays on, install these systemd user services from a checkout
that stays clean on `main` (do your own work in worktrees):

```bash
<checkout>/factory/install/services.sh <adopter-dir> <board-discussion-number>
```

- `rotisserie-update.timer` checks `main` every two minutes. When it moves, it
  updates the `uv tool` install, the target repository's `.venv` and the factory overlay.
  It refuses a checkout with local edits or on another branch.
- `rotisserie-board-live.service` answers claim comments and republishes the
  board within seconds of a change, and repairs labels (including ready
  demotions in the store) in the background on each pass, at most once every
  10 minutes. The `rotisserie-board` workflow stays as the fallback for when
  the computer is off.

- `rotisserie-re-age.timer` runs `baste re-age --stale` every hour. The
  dispatcher's own schedule stays as the fallback for when the computer is off.

Read their logs with
`journalctl --user -u rotisserie-update -u rotisserie-board-live -u rotisserie-re-age`.

### Is this build made from current main?

The provenance line names what is actually running.

A **wheel install** records its source revision, branch, dirty state and build
time when the wheel is built. `baste --version` prints that record, and
`baste doctor` warns when the source checkout's `origin/main` has moved past it
or the checkout was dirty at build. Refresh it by checking the source checkout
out on main and reinstalling; pulling alone changes nothing:

```bash
git -C <checkout> checkout main && git -C <checkout> pull --ff-only
uv tool install --reinstall <checkout>
```

An **editable install** (`uv tool install --editable <checkout>`) runs the
checkout's code directly, so the frozen build record cannot describe it.
`--version` reads the live checkout instead: HEAD, branch and dirty state, with
no build age. `baste doctor` compares that HEAD with the checkout's
`origin/main` and warns only when the fix is actionable: behind main (pull),
dirty (commit or stash), or on a branch other than main (checkout main). If the
checkout cannot be read, both say staleness is unknown. Refresh an editable
install with `git -C <checkout> pull --ff-only`; no reinstall is needed.

Do not let a stale console pass for factory state: it reproduces behaviour main
already fixed — a hang, a refused argument, a failed `--version`. Check
provenance before trusting a surprising result.

A dedicated tool checkout kept on main is the recommended setup, with factory
lanes in separate worktrees so a lane's branch never becomes the console's
live code.

## Starting work

`baste run` with no arguments asks for the provider, model and
work in menus. In the issue and pull request lists, items someone is already
working on show the provider and how long it has been running. Picking one
offers to **take it over** with your provider and model, or to **stop** that
work.

With both a provider and a model on the command line, it starts at once and
asks nothing. The model may be a full `provider/model` id, a bare model id
(the named provider scopes it: `baste run opencode-go subq-savant-1.4-free`
runs `opencode-go/subq-savant-1.4-free`), or one whole `provider/model`
argument. A full id belonging to another provider is refused, naming the
expected form.

| Option | Meaning |
| --- | --- |
| `--target issue:N` / `pr:N` | work on this item instead of the next task |
| `--force` (alias `--force-slot`) | override the factory's own limits (below) |
| `--slot N` | use worker number N for the provider (implies `--force`) |
| `--action ACTION` | on a chosen PR: `review`, `review-findings`, `ci-repair`, `merge-conflict` |
| `--take-over` | if another worker holds the target, stop it first, then start yours; waits for the scheduler's decision (even with `--no-wait`) and takes over once more if a routine pass re-claimed the item in between |
| `--no-wait` | submit and return immediately |
| `--follow` | watch until the worker finishes and show the PR's checks and review |
| `--json` | print one JSON document instead of progress |
| `--verbose` | also print raw diagnostic detail |

### What `--force` does

The person at the console is right. A forced request always becomes work when
any exists. It ignores everything the factory set for itself to pace
automatic scheduling: open-PR and review backlog limits, retry automatic pauses,
historical model and worker health, daily dispatch budgets, quota pauses,
OmniRoute caps and the number of workers per provider. When every regular
worker for a provider is busy, it uses an extra worker identity instead of
refusing. For a chosen item it also ignores blocked or dependency labels and
CI still running.

It does not take an item another worker currently holds. That would make two
models write the same change. Use `--take-over`, or `baste cancel`.
It also never switches to a different provider or model than the one you
named. If the provider itself refuses (missing credentials, no credit), the
console says so. An item marked manual-only in its description is reported
rather than overridden, because that marker is your own standing instruction.

## Reading progress

By default `run` watches until the model has **actually started working**,
then prints where to follow it. Each line is a real state change read from
GitHub. Nothing is estimated:

```
✓ Request sent  Sat 6:42 PM
• Waiting for earlier factory requests to finish
• Reading open issues and pull requests
• Choosing work and claiming it
✓ Claimed issue #3953  New releases: Fix missing publisher and volume titles
✓ Assigned to OpenCode Go: opencode-go/hy4-flash-free  worker 2
• Worker is double-checking its claim
• Signing in to OpenCode Go
• Checking the model is available
✓ Model started working on #3953  Sat 6:45 PM
```

Being assigned is not the same as working. If the worker stops before the
model starts, the console says "The model never started" and gives the
recorded reason. With `--follow`, a delivered pull request is reported with
its checks, review and merge state, because an open PR is not finished work.

Ctrl+C stops watching only. The request keeps running on GitHub. Resume with
`baste watch RUN`, or stop it with `baste cancel issue:N`.

## Why isn't it picking that up?

`baste why issue:N` answers from the dispatcher's own rules, run
over the same GitHub rows the controller reads. It reads the same store claims and ranking
as `baste ready`, and names the gate that holds an issue with its numbers. Only live outside
claims count toward the open PR work limit; an expired claim holds just its own issue:

```
#5612  Closing a dirty Add Series draft does not ask to discard

! Eligible, but held back by the factory's limits
  • 8 pull requests are waiting on review or checks (limit 6,
    FACTORY_REVIEW_BACKLOG_LIMIT). Only main-breakage issues start new work
    until that drains.

Raise the limit:  baste settings FACTORY_REVIEW_BACKLOG_LIMIT N
Start it anyway: baste run PROVIDER MODEL --target issue:5612 --force
```

It reports blocked, terminal and epic labels, the manual-only marker, open
dependencies (declared in the body and GitHub's dependency links), an existing
pull request, a worker already holding it, the Rotisserie decision on admitting new issues, and
the open-PR and review-backlog limits. `why` with no argument summarizes every
open issue: how many can start now, and how many are held back for each
reason. `--verbose` adds the dispatcher's reasons verbatim; `--json` prints
them all.

The decision on admitting new issues runs the installed Rotisserie, which may be newer or older
than the one the factory workflow uses. A specific worker may still skip an
eligible issue it failed on before (strike retry); that is decided at
assignment.

### Dependency links

An issue waits on another issue when its body has a `Blocked by #N` or
`Depends on #N` line, or a `Dependencies` heading with a list of `#N` items.
A casual `#N` mention elsewhere in the body does not count. Each dispatcher
pass copies these lines into the factory database's `factory_dep` table. The factory
also writes its own links there, for example when it splits a large issue
into child issues. A link has one of five kinds:

- `blocks`: the second issue waits until the first one closes.
- `parent-child`: the child waits on every open issue that blocks its
  parent. An open parent does not block its own children.
- `related`, `duplicates` and `supersedes` are notes and never hold work.

`baste why issue:N` lists each link of the issue and where it came from (the
issue body or the factory). When links form a loop, every issue in the loop
waits on itself. The dispatcher does not take any of them, and `why`,
`ready` and the status page show the loop. Remove one link to clear it. The
factory refuses to write a link that would close a loop.

## The factory board

`baste board` is a derived view of `baste ready` plus live pull request, ownership,
review, check and deploy facts. A row is executable only when `baste ready` offers
it, the factory store was read and its ownership is not contradictory; every other
row says why not and what would move it forward. It claims and schedules nothing.

`baste board` and `baste board --print` write nothing. `baste board --refresh`
publishes the Markdown to the discussion named by `--discussion N` or the
`FACTORY_BOARD_DISCUSSION` repository variable. It publishes only when the store
was read (use `--via github` otherwise) and never over a newer board. The snapshot time is when
the work list was read. A board over GitHub's size limit drops held and
non-executable detail, says so, and never drops an executable row. The control
rooms show the board and do not publish it: the operator workflow token has no
discussion write permission.

The published page is written for a worker that has only GitHub access. **Ready now**
is the `baste ready` order. **New work** lists issues held only because the
implementation limit is full; a claim by name still succeeds on them. **Needs** comes
from the file names an item touches or mentions. The page also explains how to claim
and how to do each kind of job.

The reusable workflow `rotisserie-board.yml` publishes the board from the claim
database. An adopter calls it on issue, pull request and review events and after each
workflow that changes a claim, and passes a token that may edit the discussion.

### Commands in a comment

Anyone with write access can put one of these on the first line of an issue or pull
request comment, alone. The claim database decides, exactly as for an `agent:NAME` label.

- `/help` lists the commands.
- `/next` lists the best jobs now.
- `/status` says whether the item can be taken, or why not.
- `/claim NAME` asks for the item. The claim status comment gives the answer.
- `/release NAME` (or `/finish NAME`) ends the claim, with a hand-off when there is evidence.

`baste answer` answers the waiting commands of the repository owner from their computer.
Run it from a timer when Actions is queued. A named `/release` frees the matching live
lease locally. The eyes reaction acknowledges release, not delivery. Only the trusted
job verifies the recorded PR head and hands it off; a later claimant keeps its lease.

## What will it take next?

`baste ready` lists the work the factory can take now, in the order the
dispatcher takes it, with the stage of each item and the next action:

```
Ready work (9)

#  Item     Stage                      Next action      Title
1  pr:5770  factory:review             review           Post-Rust: support story-arc/overall issue-number aliases an
2  pr:5781  factory:review             review           Post-Rust: bulk read/complete actions must be reviewable and
5  pr:5774  factory:changes-requested  review-findings  ComicPile Rust API migration: resource-oriented v2, remove B
```

An item is ready when it is open, has no factory owner and no `agent:NAME`
label, is not parked, automatically paused or waiting for a split, is admitted when new issues are admitted,
and no open issue blocks it. The list comes from the same function the
dispatcher walks (`factory_ready.pool`), so `ready`, `next` and the dispatcher
cannot disagree about the order. After the list, a worker still checks its
role, review independence, checks that are still running, GitHub's own
dependency list and the claim.

Automatically paused, parks and the links the factory wrote live in the factory database. Without a
factory database connection, `ready` says so and its answer is not authoritative; use
`baste ready --via github` for the factory database's view. Each dispatcher pass also
stores its top ten ready items, and the status page publishes them as the
`ready` block of `factory-stats.json`, so an agent with only GitHub access
can read what comes next. The hosted control room shows that list. `--json`
prints one document.

The dependency links and the ready list follow the ideas of
[Beads](https://github.com/gastownhall/beads) (`bd dep`, `bd ready`, MIT
license). Rotisserie reimplements them on its own factory database and GitHub labels.

### Keeping lanes hot: `baste refill`

A coordinator filling local worker lanes needs several reads at once, and
reading them one command at a time loses the ordering. `baste refill` is one
bounded read that answers:

- which open items hold a `factory:local` claim, with their `via:` model and
  how long since GitHub last saw activity, counted against a hot target
  (`--target N`, or `FACTORY_HOT_TARGET`, default 12);
- the claimable queue, oldest first, grouped by the next blocker from
  `baste prs` classification: `needs-repair` (merge conflict, changes
  requested, failing checks or a rejected check), `needs-review`, and
  `ready-to-merge` -- each without a numeric `factory:<digits>` owner and
  without a fresh local claim;
- the next dispatches, alternating implementer models
  (`subq-savant-1.4-free`, `muse-ember-1.1-free`, `iceman-contributor-free`)
  for repair items and codex/claude-sonnet lanes for review items (Ember is
  never a reviewer);
- local claims with no update for over 60 minutes, marked `STALE-RELEASE`:
  check the worker, then clear the claim;
- one main-verification caution line when main is red, pending or unverified,
  so ready merges are not dispatched into a serialized required checks for merging that will
  not move. On red main it names the `main-breakage` fast lane and, when no
  ready PR carries that label, warns that unlabeled ready PRs may be
  preview-validated with a synthetic merged-tree CI run and that adding
  `main-breakage` to a main-repair PR uses the fast lane.

Every GitHub read is bounded and a read that fails prints `unknown` for that
field instead of hanging the command. `--json` prints one document.
Read-only: it claims and dispatches nothing.

### Arming approved pieces: `baste drain`

The serialized runner that works through all ready PRs normally takes one pull request at a time: move it to
`factory:ready`, wait for checks, merge. When a batch of PRs is already
approved, `baste drain` makes that decision for the whole open backlog in one
bounded pass, oldest first, and can arm them all:

- **approval on the current commit**: the merge gate's own verdict at the current head --
  a comment or review naming that head, a `Model:` line, a final
  `Verdict: approve`, a model distinct from the head's authors, and no
  standing repair or change-request verdict at the same head. An approval
  carried from an earlier head by patch identity does not count here.
- **checks**: green or still running becomes `ARM` (auto-merge waits);
  cancelled or no check run becomes `RERUN+ARM`; a failed check becomes
  `SKIP-checks-failed` with the check names.
- **skips**: numeric `factory:<digits>` owners (the cloud factory owns those;
  `--include-owned` overrides), `factory:local`, hold labels such as
  `factory:blocked` and `factory:migration-wait`, drafts, and a PR GitHub does
  not call mergeable.

Dry run is the default: it prints PR, title, age, verdict, check buckets and
head, and changes nothing. `--execute` replaces the labels atomically with
`factory`, `factory:ready` and `factory:unowned` (every other label is kept),
then runs `gh pr merge --squash --match-head-commit HEAD --auto` -- never
`--admin`, never a direct merge. A cancelled check is re-run first. Each PR is
bounded, so one slow or failing PR is reported and the rest continue. After
arming each PR it reads the PR once to verify the auto-merge request.
`--json` prints one document.

### Memories of closed issues

When the serialized pass that works through all ready PRs closes an issue, the factory stores a short memory of
it in the factory database's `factory_memory` table: the merged pull request's title and
body, its last review, and the files it changed. The text is prose only and
at most 1,200 characters. When a worker starts on an issue, the trusted job
that checks the assignment collects the memories of related closed issues:

- issues joined to it by a dependency link,
- issues with the same parent,
- issues whose pull request changed a file that the new issue's body names.

The worker's prompt gets them as one block of at most 3,000 characters,
nearest first, labelled as background and not as instructions. After 30
days a memory keeps one line (its title and pull request numbers); its file
list stays for matching. This follows the compaction idea of
[Beads](https://github.com/gastownhall/beads) (MIT license).

## Clearing the bottleneck

`baste unstick` turns `why`'s diagnosis into work. It reads the
same board, then plans:

- **Review backlog at its limit** (`FACTORY_REVIEW_BACKLOG_LIMIT`): new issues
  cannot start, so it targets the backlog PRs no worker holds. Reviews come
  first (an approval moves a PR out of the backlog), then CI repairs, review
  feedback, and merge conflicts. It says how many PRs must leave the backlog
  before new issues can start.
- **Nothing backed up**: the issues that can start now, but only as many as the
  review-backlog and open-PR limits leave room for. Every started issue becomes
  a PR in that backlog, and the scheduler fills free places on its own.

PRs the loop breaker parked or holds as looping are outside both limits: they
wait on the owner, not on a worker. They count toward a separate cap,
`FACTORY_PARKED_PR_LIMIT` in the job environment (default twice
`FACTORY_REVIEW_BACKLOG_LIMIT`). When that cap is reached, new issues wait, and
`why`, `unstick` and `turning` report "N parked PRs waiting on the owner". The
console finds parked PRs by their park comment, and reads them only when the
review backlog looks full.

PRs a worker already holds are listed, never taken. PRs `main` has moved past
(half or more of the files they change no longer exist on the default branch,
for example after a program was retired or code moved to another repository)
are listed under "Needs you: probably obsolete", with the commit that removed
the first file. No worker is sent to them: a merge-conflict worker cannot
resolve changes to deleted files. Close them to free their places in the backlog. Each task gets the
best-ranked model that has not missed on that same item in the last 6 hours
(from `outcomes`), so a model that just left a conflict in place is not sent
back to it. Models are ranked by delivered track record over 7 days, from
the published reliability counts: set up in the repository, not paused, at
least 3 runs, at least one PR delivered. Name `PROVIDER MODEL` to choose them
yourself.

```
baste unstick --dry-run   # show the plan only
baste unstick             # show it, ask, then start
baste unstick --max 3 -y  # start at most 3 without asking
```

`--skip pr:N` keeps an item out of the plan and `--only pr:N` limits the plan to
the named items (both repeatable). Every run plans again from live state, so a
plan seen with `--dry-run` can differ a minute later; to start exactly what
you reviewed, pass those items with `--only`.

Starting sends one forced, targeted request per task (the same as
`run PROVIDER MODEL --force --target pr:N --action ACTION`). Outside a terminal
it starts nothing unless you pass `--yes`.

### What the factory clears by itself

The dispatcher runs `factory_self_heal.py sweep` on every pass:

- A PR in `factory:changes-requested` whose newest review verdict names no
  finding goes back to `factory:review`, once per verdict. The next review
  avoids the model that wrote the empty verdict, when a handoff note names it.
- A thread that a bot reviewer started, that the factory answered "**Fixed**
  in `<sha>`", and whose fix commit is in the current head, is resolved. A
  thread a person started or joined, and a rebuttal, stay open.
- A `factory:merge-conflict` PR that GitHub now reports as mergeable gets main
  merged in, at most once per head, never while a worker or person holds it,
  through the same claimed compare-and-swap sync as the queued pass below.
  GitHub still reporting a conflict means the change needs code judgment, so
  merge-conflict work takes it.

Each action posts a factory comment on the PR and records an event in the
factory database. `baste heal [--since 24h]` lists them; `baste recap` shows them
under "Fixed by itself".

`baste attempts [--since 24h]` lists the PRs the factory closed as failed
attempts. For each PR it names the linked issue, found as the factory finds it,
and what the issue did next: a later PR merged it, an open PR works on it, it
was split, it closed, or it waits at its stage label.

`baste splits [--since 3d]` lists each issue held for a split. It shows when
the split was requested, each split run and its result, the reason for each
rejected plan, the runs used out of 3, and the state: waiting, retrying, held
after 3 rejected plans, or done with its child count. A plan rejected before
the factory recorded reasons shows "no recorded reason" and retries after 6
hours. A run that stopped before it gave a plan shows "ended without a plan".
For an accepted handoff, it checks the configured factory store for the exact
trusted plan. It says when the plan is stored, missing, or cannot be confirmed.
Both views are in the control room under Diagnostics.

`baste parks` lists the open pull requests the loop breaker parked. Each row
names the PR, the head the park was recorded against and the reason, read from
the trusted self-heal comment the dispatcher writes after the factory database event. A PR
the periodic check-and-cleanup pass already closed is not listed; reopen it by number. Like `attempts`
and `splits`, it reads GitHub only and is in the control room under Diagnostics.

`baste reopen pr:N [pr:M …] --yes` undoes a factory closure. It refuses a pull
request that is already open and not parked, one held by an explicit
`factory:claimed` claim, one open with a worker owner or `agent:` label, or a
merged one. For each other PR it:

1. records a `loop-released` factory database event and confirms it, so the park and the
   item loop's attempt window are re-aged, then posts the trusted park-clearing comment
   comment the console reads;
2. replaces its factory stage and stale claim labels with `factory`,
   `factory:review` and `factory:unowned` in one atomic request, keeping
   unrelated labels;
3. reopens the pull request last.

If clearing the park fails for any reason it does not reopen: the error names the
failed step and nothing is changed. It shows what it changed and asks first;
outside a terminal it changes nothing without `--yes`. A machine without the
factory database refuses to pretend it cleared the park: re-run the same command
with `--via github`, which runs it in the repository using Rotisserie's trusted label workflow where
the factory database connection lives.

`baste alerts [--follow MINUTES]` checks factory health in one pass and
reads GitHub and, for old accepted split plans, the configured factory store.
It raises an alert when the same worker error repeats 3 or more times in 20 minutes, when `baste turning` says Slowing or Burning (but
not Slowing whose only cause is looping items, which the loop breaker parks by
itself), when no review verdict was recorded in 90 minutes, or when no PR merged
in 150 minutes, both while PRs wait in review or ready. The drought limits allow
for CI that takes about 20 minutes per push. It also raises one
`startup-failure` alert per workflow and event for runs GitHub refused to start
(`startup_failure`) in the last 120 minutes, with the count, first and latest
time and the latest run URL; the error text is only on that run page in the web
UI, and the cause is usually a workflow file error or a GitHub Actions policy or
platform change. If that read fails the alert is `check-unavailable` (exit 4)
and `--follow` keeps the earlier startup-failure alerts rather than clearing
them. A held parent with a trusted split handoff at least one hour old and
no matching durable plan event raises `missing-split-plan`. An unavailable
store, failed read or incomplete bounded inventory raises `check-unavailable`,
not a missing-plan claim; the follow mode preserves earlier alerts. It exits
0 with no alert and 4 with alerts. `--follow` re-checks every 10 minutes (or
MINUTES) and prints a line only when an alert starts or clears. It is in the control room under
Diagnostics.

## Closing work that should not be done

`baste close pr:N [pr:M …] --reason TEXT` is for work you
cancelled, or that `main` has moved past (see `unstick`'s "probably obsolete"
list). It shows what it will do and asks first (`--yes` skips the question;
outside a terminal it closes nothing without it). For each pull request it:

1. stops the worker holding it, if any, and waits for the claim to be cleared;
2. closes the PR with your reason as the comment;
3. closes the issue it delivers as **not planned**, with the same reason, so
   admission of new issues does not pick it up again (`--keep-issue` leaves the issue open).

## Did it work?

A worker's own verdict is not proof. A merge-conflict worker can finish
"without changes" while the pull request still conflicts.
`baste outcomes` follows each targeted request (from `run --target`
or `unstick`) through to its effect: what the scheduler decided, what the
worker reported, and whether the goal holds **now**:

| Action | Goal checked |
|---|---|
| `merge-conflict` | GitHub no longer reports the PR as conflicting |
| `ci-repair` | the PR's checks pass on its current head |
| `review-findings` | the PR left the changes-requested stage |
| `review` | the PR has a review decision (ready or changes requested) |
| implement (issue) | the worker delivered a pull request |

A failed worker never counts as done, even when later work fixed the item.
When a worker's change was rejected by a factory check (for example the fast
checks), the row says which one; that detail is otherwise only in `/tmp` on
the runner.
Requests the scheduler deferred count as "not started", not as misses. The
"Not done" list shows each item whose latest started request missed its goal.
A PR someone closed counts as "closed" (overtaken), not as a miss.

`outcomes --by-item` shows one line per item: rounds, misses, actions and the
latest result, most-missed first. An item that missed twice or more with
nothing done is marked "going in circles": another round on the same models
is unlikely to help. `--limit N` reads more scheduler passes (default 40,
newest first) for long windows.

### Leading indicators: the scorecard

```bash
baste scorecard                 # the last 24 hours
baste scorecard --since 7d      # a longer window
baste scorecard --json          # one machine-readable document
```

The scorecard is a **leading-indicator scorecard, not a delivery report**.
Success is collisions that never happened, so it tracks the signals that
predict them, and every number names its window and its method. A metric it
cannot read is `unknown`, never zero.

| Metric | Window | Method |
| --- | --- | --- |
| Time to merge (median / p90) | `--since` | `created_at` to `merged_at` for every merged factory PR; nearest-rank p90; one listing of the 100 most recently updated closed PRs |
| Oldest open PR | now | age and factory stage label of the oldest open factory PR from one oldest-first GraphQL read (REST fallback) |
| Oldest open issue | now | age and factory stage label of the oldest open issue from one oldest-first GraphQL read (REST fallback) |
| Re-merge rounds per PR (median / worst) | `--since` | merge commits (two or more parents, message starts `Merge `) on each sampled final head; a factory branch only merges its base; the newest 12 merged PRs are sampled and the worst row names its PR |
| Approvals invalidated by a no-op sync | `--since` | trusted approval markers for a prior ancestor head (not the current commit), counted when every commit after that approved head is a main-sync merge; a proxy, because a sync can still carry a fix from main |
| Collision repairs per merged change | `--since` | entries onto `factory:merge-conflict` in each sampled PR's label timeline, per PR and in total; a proxy for routing into conflict repair, not proof it succeeded |
| Dispatcher crashes (fingerprints / occurrences) | `--since` | the existing crash groups recounted over the window and grouped by fingerprint; dispatcher groups lead, other factory scripts stay in the total |
| Quota exhaustion events | not instrumented | `unknown` until the rate-limit lane lands an explicit quota-exhaustion state; throttles are not counted as exhaustions |

Reads are bounded: one closed-PR listing, one oldest-first read for open
items, the already-published crash groups, and one batched GraphQL read for the
newest 12 sampled PRs (commits, comments and label timeline). If GraphQL is
unavailable, three REST reads per sampled PR replace it. When the REST quota
left to this credential cannot pay for them, the depth sample shrinks and the
output says so. `--compare` is not implemented: it would need a stored previous
snapshot, and the console keeps no new persistence for it.

### Issue burn-down: how long at the current pace

```bash
baste burndown                  # the last 7 days' pace
baste burndown --since 24h      # a shorter or longer window
baste burndown --json           # one machine-readable document
```

`burndown` answers how long it takes to close every open issue at the current
pace. It reads the open issue count, the issues closed in the window with their
`via:` labels, and the issues opened in the window. A closure counts toward the
pace only when its `via:<route>/<model>` lane is active now: the provider is
set up and not turned off with the fleet switch, and the model is not turned
off, excluded by the published worker exclusions, paused or retired. Local
lanes (`via:local/...`) follow the same model rule without needing a cloud
provider. Closures from inactive lanes and closures without a `via:` label are
reported separately and left out of the pace.

The headline projection is straight-line net burn: active-lane closures per day
minus new issues per day, applied to the open count. When admission of new issues outpaces
active closures, it says the backlog never reaches zero at this pace; a second
line shows the hypothetical closure-only time if no new issues arrive. It is a
projection of the window's pace, not a promise about future admission of new issues or capacity.
The Diagnostics page has Issue burn-down.

### What one worker run did

```bash
baste outcome 45635205302          # or the run's URL
baste outcome RUN --follow         # wait for an unfinished run first
```

`outcome` reads every job log of the run on its own, so a long run that
`gh run view --log` truncates still shows everything. It prints the
`[factory-outcome-class]` record (class, source, model, target, kind and
selection), the worker's verdict, each `##[notice]` line, the error
annotation, the job and step that failed, and links to the run and its failed
jobs. `--follow` waits until the run finishes. It retries a dropped or garbled
GitHub answer (such as "unexpected end of JSON input") up to five times in a
row, and it never retries a login, permission, rate limit or not-found error.
The Diagnostics page has Run outcome.

## How long will it take?

`baste estimate issue:N` (or `pr:N`) compares the item with recent
finished factory work and prints three figures. Each figure has a median, the
middle 80% (10th to 90th percentile) and the number of past items behind it:

- attempts to merge: worker claims (controller-claim markers) on the issue and
  its pull requests. The controller writes one claim on both a few seconds
  apart, so one worker's claims less than a minute apart count once.
- time to merge: for `issue:N`, from the first factory claim to the merge; for
  `pr:N`, from the merged pull request's creation to the merge.
- the chance it finishes without a human, with an 80% Wilson interval. A human
  counts when a person merged it, the owner claimed it (`factory:claimed` or
  `factory:local`), it was parked in `factory:blocked`, or the author marker
  says a person wrote the change.

The sample is the `--sample` (default 100, at most 300) most recently updated
closed `factory` pull requests, grouped with their linked issue, kept only
when a factory worker touched them. Similar means the same start (an issue or a
standalone pull request) and the same work category, then the same admitting new issues
labels (`bug`, `user-reported`, `code-debt`, `frontend`), then the same issue
size. The command drops size first, then labels, and needs at least six
similar finished items. With fewer it says so and gives no number. Items still
open are not counted, so the chance is optimistic. By default it reads only
GitHub and `factory-stats.json`, never the factory database. The web UI runs it as the
`estimate` read (the Estimate button in the Item tracker).

GitHub shows only the first and last 100 label changes of an item, so the
default can miss an owner claim, and marker comments are only a stand-in for
worker runs. `estimate issue:N --via github` reads exact history instead:

- It starts the repository using Rotisserie's `rotisserie-label-claim.yml` in `estimate-history`
  mode. That job runs one read-only query (a read-only transaction with a
  30-second statement timeout) over `public.factory_state_events`, limited to
  this repository, the last 45 days and 40,000 rows. Model rows that never
  ran (no exit code and no duration) collapse to one counted row per run and
  outcome class before the row cap, so a refusal burst of hundreds of rows
  does not use up the cap. It publishes per-item counts only: no claim UUIDs,
  logins, prompts or failure log tails. This machine never connects to the factory database.
- An attempt is one worker run that reached a model: a model row that ran
  with an attempt class, or a delivered run. A catalog refusal (a model row
  that never ran) or a capacity answer is counted as a refusal and is never
  an attempt. A run with no model row is decided by its terminal class. Runs
  where no model worked are counted separately. An evidence-only verify
  terminal (`action_kind` `verify`) reached no model by construction, so it
  is never an attempt whatever its terminal class; that class is still
  published in `terminal_classes`.
- `src/rotisserie/factory_console/service/estimate_outcomes.py` maps each
  outcome class to attempt, capacity or idle in one table. A class it does
  not know counts as an attempt, and the output names it. An owner claim
  through `factory:claimed` (client `label`) and an operator revocation count
  as a person; an outside agent's claim does not.
- The factory database replaces only the attempt counts and person signals. Similar items,
  merge facts and `factory:blocked` still come from GitHub. The window covers
  an item when its first factory claim (or its pull request) falls inside it,
  whatever the issue's age. An item with no factory database run in the window (it
  started earlier, or no run was recorded) keeps its marker count, and the
  output says how many did. A recorded owner claim counts either way.
- If the run cannot start, fails, or returns no usable history (for example,
  a repository using Rotisserie whose installed caller does not list the mode yet), the estimate
  falls back to GitHub and says why. The output always names its source.
- `--no-wait` starts the run and prints its ID; `--run ID` uses that run's
  history later. The web UI's Exact estimate (store) button does both and shows
  the result in the Item tracker. The hosted control room can start the run
  through the operator workflow but cannot show the result until it has a
  signed-in read path.

## Whose review counts?

The owner's rule (2026-11-24) is narrow: **the model that authored the current
head must not approve it.** A model that authored only an earlier head may
review once a later commit by someone else is the head. One eligible approval
is always enough. Long-lived PRs ran out of reviewers under the old rule, which
excluded every model that authored any head.

- The head author comes from the controller's author records for that exact
  head (what the runtime actually executed). Every model those records name is
  excluded, even when they disagree. A head that a factory worker pushed
  without a model record keeps every recorded PR author for audit and
  selection-time avoidance, but excludes none at the required checks (see the
  unresolved-author rule below). Without either record, the head commit's
  `Model:` trailer counts.
- A sync (a merge of the default branch with no change of its own, proven from
  GitHub's compare API) carries the author of the commit it merged into, even
  over a `human` record on the merge. A merge that resolved conflicts or
  edited files does not carry an author.
- Fail closed: a merge that cannot be proven either way (an unreadable read, or
  300 or more changed files), more than five syncs in a row, or an unreadable
  head commit excludes every model recorded on the PR.
- `factory_review_exclusion.for_pull` is the one resolver. Reviewer selection,
  the outside-review bridge, the required checks for merging, `baste review` and `baste unstick`
  use it or the same policy function.
- The reviewer's model is the controller's record of what the runtime executed
  for that approval, never a worker's historical roster position. A worker that
  switched models may review its own earlier PR with the new model.
- Models are compared by canonical identity: provider, route and pricing-tier
  spellings of the same weights (`opencode-go/hy4-flash-free`, `zen/hy4-flash`)
  are one model; `glm-4.6` and `glm-4.5` are different models.
- A head resolved to a human author (a `human` controller record or trailer,
  attested from trusted GitHub identities): any model may review. A head with
  no author evidence at all is *unattributable*, and a head a worker pushed
  with a contributor record but no model is *unrecorded-worker*: in both
  cases the model author stays honestly unknown (for `unrecorded-worker`
  the contributor is recorded, the model is not) and the required checks warn instead
  of blocking (owner ruling 2026-12-15). No model is proven to have authored
  the head, so no model is excluded and a model-attested approval counts
  (a reviewer-model record, or a recognized `external-`/`local-` bridge
  identity attesting the reviewer authored no head commit); a bare marker
  with neither does not count, exactly as on a resolved head. `baste
  review` reports this as `author_unresolved: true` with
  `head_author_source` naming the source; recorded PR authors remain
  visible informationally in `author_models`.
  The shared reader still finds a `Model:` line in legacy split-paragraph
  shapes in merged history; new commits must carry one contiguous final
  trailer block (`Model:` last), enforced by
  `factory/.github/scripts/check-model-trailer.py` in the `commit-msg`
  hook and in CI on pull-request commits.
- A known self-review, or an approval whose model was not recorded while the
  head has an author, sends the PR back to `factory:review` for a different
  model. The dispatcher also refuses to start a review on the head author: it
  re-picks across the fleet before the session starts.

`baste review pr:N` shows the head author (and the sync it was carried
through), the models excluded from reviewing the head, earlier-head authors
that may now review, the approvals and their recorded models, and the
verdict. `--blocked` checks every open factory PR parked in
`factory:blocked`. `--requeue` (confirm, or `--yes`) moves PRs parked there by the retired
review check back to review, together with their linked issue. It
refuses a PR blocked for any other reason, one a worker holds, or one whose
head moved since it was inspected, and it never writes authorship markers.

### The owner's self-review exception

When no other reviewer is available (for example during a production
incident), a person may add `factory:allow-self-review` to one pull request.
While the label stays on, the model that authored the current head may review
and approve it. Every other gate still applies: the current commit, green CI,
acceptance and main health.

- Only a person can grant it. The most recent `labeled` event for the label
  must come from a human GitHub account: not a bot, not a GitHub App and not
  GitHub Actions. If the events cannot be read, the exception does not apply.
- It covers one head. A head committed after the label was added, a
  force-push after it, or a head other than the one the factory announced the
  grant on is not covered.
- The serialized runner that works through all ready PRs announces a new grant once on the PR ("Owner allowed
  self-review on this PR (label added by LOGIN)") with a marker that binds the
  head, and records a factory database event. The PR reconciler and the runner that works through all ready PRs removes the
  label when the head changes or the PR closes.
- Reviewer selection, the outside-review bridge and the required checks for merging all read it
  through `factory_review_exclusion.resolve`. An approval it admits carries
  "Self-review allowed by owner (label by LOGIN)" in its reason.

`baste allow-self-review pr:N` (confirm, or `--yes`) adds the label as the
signed-in person and checks that the factory accepts it. `baste review pr:N`
shows "self-review allowed by owner (label by LOGIN)". The control rooms run
the same command. The hosted control room runs it with the workflow's token,
which cannot grant the exception, so add the label in GitHub or use the local
console.

The factory grants the same exception itself after a long wait
(`factory_self_heal_self_review.py`). A review run that finds no eligible
reviewer model, because every eligible model authored the current head, ends
`no_capacity` with "No reviewer model". The trusted Entry persister stores that
worker event with `no_reviewer`, the assigned PR and the assigned head (that
run's log names no target), so the factory database dates the wait. When the first such event for the PR's current head is 6 hours old, the
newest is at most 3 hours old, and the head author is still excluded, the
self-heal periodic check-and-cleanup pass posts a trusted comment whose first line is a marker that
binds that one head ("The factory allowed self-review on this PR: ..."); a
marker quoted anywhere else in a comment never grants, and records a
`self_review_allowed` factory database event marked `automatic` with its reason. No label
is added. A new head is not covered. `factory:override`, a claim or an
outside agent's label skips the PR, and one periodic check-and-cleanup pass grants at most two. An
approval it admits carries "Self-review allowed by the factory: no eligible
reviewer for 6 hours" in its reason.

## Why are its checks failing?

`baste checks pr:N` reads the failing check runs on the PR's
current head and pulls the first real error out of each log: a `cargo fmt`
diff (with the files), failing test names (and a hint when the failure is a
stale checked-in generated contract), or a compile error. A review-feedback
round cannot validate while these are red, so `unstick` plans **ci-repair**
instead of review work for such PRs, and for one a worker already holds it
says to take it over (`run … --action ci-repair --take-over`).
`--since 2h` sets the window; `--all` also follows routine scheduler passes,
one row per worker each pass started.

The factory merges a PR only when every check reported on its current commit is
green, not just the ones branch rules require. Rules often require one
aggregate check while path-filtered workflows (a Rust build that runs only when
Rust files change) report beside it; a red one of those still blocks the merge,
and a pending one waits. A check that is purely advisory can be exempted by
listing its exact name in the `FACTORY_ADVISORY_CHECKS` environment variable
(comma-separated) of the merge workflows. Nothing is exempt by default.

### Failing because of main

A PR is tested as if merged into the default branch, so a breakage that lands
on main turns every open PR that runs the same check red. Repairing it PR by PR
wastes workers: fixing main's files is outside the PR's scope (the factory
rejects it), and leaving them keeps the check red.

`checks`, `unstick` and `doctor` tell the two apart, from GitHub alone and with
no repository-specific names:

- **File evidence**: the failure names files (a formatter diff, a compile
  error's path) that the PR does not change.
- **Main evidence**: the same check's latest run on the default branch, found
  through the failing run's own workflow, and whether it fails the same way. A
  green result older than the change that broke the files is reported as out of
  date (merges made with the workflow token start no push CI).
- **Spread**: failures naming the same files are one incident, even across
  checks (two workflows running the same formatter).

Each failing check is **own**, **inherited** (main still fails), **fixed on
main** (main changed the files, or the check passed on main, after the PR's
run) or **mixed** (fails in the PR's own files and in main's).

- While main still fails, `unstick` sends no worker to PRs whose failures are
  all inherited or mixed, and lists the incident under "Failing because of
  main" with the likely cause (the main commit, and its PR, that last changed
  the files). `doctor` fails the "shared failures" check. Fix main once.
- Once main has moved past a failure, the repair is merging main into the
  branch. `unstick` plans a **sync** for each PR no worker holds (GitHub's
  update-branch, refused if the head moved since the plan or a worker took the
  PR); its own failures get a worker after the checks run again. `doctor --fix`
  makes the same syncs. PRs a worker holds are left alone.
- If a PR's changed files cannot be read, its failures count as its own.

## Which pull requests are ready to merge?

`baste prs` groups open PRs by the factory's own blocker labels. A
coordinator who merges by hand needs a different cut: which PRs GitHub itself
would let merge into `main` right now. `baste prs --ready` answers that in one
bounded read:

- **ready** -- base is `main`, not a draft, GitHub calls it mergeable, and
  every check run on its exact current head completed (at least one passing,
  none failing or pending) with a successful `CI Summary` conclusion. The
  ready rows show the head SHA (short), the pass/fail/pending counts and the
  CI Summary conclusion.
- **pending** -- checks are still running, none has passed yet, GitHub has
  not computed mergeability, or the detailed check read could not verify
  this head (a green status rollup alone is never claimed ready).
- **failed** -- a check run failed, or the CI Summary conclusion is a failure.
- **conflicting**, **draft** and **stacked** (base other than `main`, which is
  therefore never ready for a `main` merge) -- counted honestly, never
  fetched for detail.

The read is one GraphQL enumeration of the first 100 open PRs plus aliased
batches of ten PRs each for the candidates' head-commit check runs, so 100
open PRs cost at most eleven GraphQL requests; a failed batch falls back to
the per-PR check-runs read at the enumerated head. Detail read against a head
that moved between the two reads is discarded. `--json` prints the same
classification as one document (`ready`, `by_class`, and every pull with its
class, base, head, mergeable state, counts and CI Summary conclusion).
Read-only: it merges, cancels and changes nothing.

## Syncing branches with main

`baste sync pr:N [pr:N ...]` or `baste sync --all-stale`
merges the default branch into pull requests. Rotisserie owns this operation: it
replaces the hand-run `sync_watch.py` watcher, which is retired and must not be
restarted. One implementation (`factory_branch_sync.py` in the factory runtime)
serves the scheduler, `sync`, `unstick --yes`, `doctor --fix` and the self-heal
periodic check-and-cleanup pass's conflict sync.

- **Ownership comes from factory database claims.** A sync first takes a short (5 min)
  operation claim on the PR's factory database target key, which is the key a worker claim
  checks. No worker can be assigned the PR mid-sync, and a PR a worker holds is
  never touched. Owner labels are used only where the factory database cannot be reached, and
  then every result says "store leases were not consulted".
- **Never overwrites work.** The write is GitHub's update-branch with
  `expected_head_sha`: if a worker pushed since the snapshot, GitHub refuses and
  the result is `head-moved`. It never force-pushes and never pushes to the
  default branch.
- **Conflicts go to merge-conflict work.** A conflicting PR is reported as
  `conflicts` and left for the scheduler's merge-conflict routing. It isn't
  retried.
- **Results** per PR: `synced`, `held-by-worker`, `already-current`,
  `conflicts`, `head-moved`, `closed` or `error`, each with a sentence of text.
  `--json` prints them as data.
- **Where it runs.** On a laptop without the factory database, `sync --yes` *queues* each PR
  with the `factory-sync-main` label. The dispatcher's routine pass, "Sync queued
  factory PRs with main under factory database claims", performs queued syncs under a claim
  and removes the label once a PR is synced, current, conflicting or closed.
  The self-heal periodic check-and-cleanup pass above uses the same sync path for merge-conflict PRs, and
  both passes share one budget of at most 5 sync writes per tick (the periodic check-and-cleanup pass
  spends first; the queued pass takes the remainder, and a PR the periodic check-and-cleanup pass synced
  has its queue label cleared so the pass does not sync it again). `--now` syncs
  right away on owner labels alone. `--contains SHA` treats a PR whose head
  already has that commit as done.
  `--all-stale` picks the PRs `unstick` would sync: red only because main has
  since moved past the failure, not conflicting.
- **GitHub cost.** A pass reads the open-PR list once and passes it to every
  step. Each candidate then costs one compare, plus one update-branch (and, for
  a queued PR, one label removal) when it's written. The scheduler tick is one
  paginated list call plus about 3 calls per PR it syncs. A tick with nothing
  queued costs one list call.

### Refreshing approved branches locally

`baste sync` asks GitHub to merge the default branch into a PR. When that merge
conflicts, GitHub refuses and the PR waits for a merge-conflict lane. The usual
cause is a shared registration file or the generated API snapshot
(`frontend/src/generated/openapi.json`), which must be regenerated from the
merged Rust source, never hand-merged.

`baste refresh` does that merge locally, in a throwaway shared clone, and is a
dry run unless `--execute` is given:

```bash
baste refresh --snapshot-path frontend/src/generated/openapi.json
baste refresh --execute --snapshot-path frontend/src/generated/openapi.json
```

It considers open pull requests with a GitHub `APPROVED` review at the current
head (the `factory:ready` label alone does not count: it is not tied to a head
SHA and can predate it) and behind main, and
skips drafts, forks, PRs with a numeric owner label, a `factory:local` claim, or
a blocked/parked label. Each candidate gets a trial merge (bounded, in the
clone) and one verdict: `REFRESHABLE-CLEAN` (merges with no conflict),
`CONFLICT-SNAPSHOT-ONLY` (every conflicted path is a `--snapshot-path`),
`CONFLICT-OTHER` (a person resolves it), or `SKIP-<reason>`.

`--execute` pushes only the safe ones, without force: a clean merge is
committed and pushed to the PR's own branch; a snapshot-only conflict is
resolved by running `--regenerate-command` and then `--check-command` in the
clone and committing only the regenerated snapshot. If the branch moved, the
push is refused and reported. Labels and claims are never touched. A refreshed
head is a new head, so its approval on the current commit has to be renewed (a pure sync
merge keeps its approval under the review policy; a merge that edited files,
such as a regenerated snapshot, does not).

`baste re-age` is for a pull request that has become old. GitHub keeps a trial
merge of each open pull request with main. The command puts that result in one
commit on main and opens a new pull request for it:

```bash
baste re-age 123 --dry-run
baste re-age 123
baste re-age --stale
```

The new pull request keeps the title, description, labels, credits and open
review findings. It also shows the date of the first pull request and how many
times the work was re-aged. It goes to the front of the queue with
`ralph-priority:critical`. It needs a new review and new checks. The old pull
request closes with a link, and its branch stays.

The command does not change a pull request that is approved, held by a worker,
on hold, a draft, from a fork, marked manual-only or kept by a dependency bot.
If the pull request conflicts with main, the command changes no code. It moves
the pull request to the front of the queue and lists the files that changed on
both sides. You can run the command again after a failure: it completes the same
new pull request.

`--stale` does this for every pull request that is older than the adaptive age
limit, and says why it left one alone. The dispatcher does the same on its
schedule. It does not do this while main is red, or when
`PR_REBASE_TOKEN` is not set.

`baste leases [pr:N ...]` shows who holds what: every worker and
target claim row from the factory database (active or expired, with its claim and holder) where
the factory database is reachable (`FACTORY_TURSO_URL` set and the ledger importable).
Otherwise it says claims are visible only to the trusted runtime and shows owner
labels instead. `leases --release-expired` deletes claim rows that expired over
an hour ago. Expired rows already block nothing, so this is cleanup only and
can never take an active claim. Stranded *active* claims are cleared by the
dispatcher's stale-claim reconciler, not by this command.

## What does it conflict with?

`baste conflicts pr:N` compares each file the PR changes (files it
added are skipped) at the PR's merge base with the default branch, and names
the merged PR behind each difference. It is exact for any branch age; the
compare API's file list stops at 300 files, and commit `since` filters miss
merged commits that keep older dates.

`unstick` adds this overlap to every merge-conflict task. Once three different
models have failed an item's conflicts in the last 6 hours, it stops planning
workers for it and lists it under **Needs you: models keep failing**: merge it
by hand, or close it if the overlapping merged PR already did the work.

## Grooming the backlog

`baste groom` reconciles a repository using Rotisserie's open issues and PRs with
reality in two steps, with a person (or an agent working for one) between them.

```
baste groom inventory --out inventory.json   # read everything, attach evidence
baste groom apply plan.json                  # check a reviewed plan (dry run)
baste groom apply plan.json --yes --log groom-audit.jsonl
```

**inventory** reads every page of open issues and PRs and refuses, rather
than truncates, if any page cannot be read. Each item gets evidence: who holds
it, the PRs that implement an issue and the issues a PR implements, declared
dependencies (`Depends on #N`, `blocked by #N`) that are already closed, merged
PRs that claim to close or be part of the issue (a bare mention does not
count), near-identical titles, and text about the factory runtime (which
belongs upstream). A disposition is proposed only where evidence alone decides
it: a PR whose issues are all closed is `superseded`, a structured
manual-only issue is `manual-product-decision`. A merged PR is evidence to
verify, never proof that an issue's acceptance criteria are met, so such issues
are `unknown` until someone checks.

**apply** runs a JSON plan of reviewed actions:

```json
{"actions": [
  {"id": "unhold-1234", "op": "edit-body", "target": "issue:1234",
   "why": "the hold on #100 was lifted on 2026-01-15", "body": "...new body...",
   "expect": {"body_sha256": "<from the inventory>"}},
  {"op": "labels", "target": "issue:1234", "why": "...", "remove": ["factory:blocked"]},
  {"op": "close-issue", "target": "issue:99", "reason": "completed",
   "why": "PR #120 delivered every acceptance item; verified on production",
   "comment": "..."},
  {"op": "duplicate", "target": "issue:98", "duplicate_of": 97, "why": "...", "comment": "..."},
  {"op": "close-pr", "target": "pr:130", "why": "...", "comment": "...",
   "expect": {"head": "<reviewed head SHA>"}}
]}
```

Operations: `comment`, `edit-body`, `labels`, `close-issue` (`completed` or
`not_planned`), `duplicate` (posts "Duplicate of #N" and closes), `close-pr`,
and `transfer` (moves an issue that belongs to another repository, such as a
factory-runtime ticket filed in the repository using Rotisserie, with its comments; set `to_repo`). Every action needs a `why`; closures need a comment; body edits need
the hash of the body that was reviewed; closing a PR needs its reviewed head.
Before each write the item is read again, and the action is **refused** when a
worker holds it, when its body, labels or head changed since review, or when it
would close an issue that an open PR still implements (decide the PR first).
Closing a PR never closes its issue: that is a separate action. Each applied
action leaves a marker comment, so running the same plan again changes nothing.
Without `--yes` nothing is written; `--log` appends every result to an audit
file.

## Is the factory turning?

`baste turning` answers one question: is the factory moving work right now? The
verdict comes first, then the evidence.

- 🍗🔄 **Turning**: a worker started within `--idle` (45 minutes), or there is
  no work and no worker to start.
- 🐢 **Slowing**: `--failures` (3) or more control workflow runs failed in
  `--window` (1 hour). An Entry run counts only when its persist job failed
  before it recorded an outcome; a run that is red for its recorded outcome
  (for example `work_failure`) is a worker result, not a control failure.
  Slowing also names a looping item (reason `item-loops`, next `baste recap`),
  when no control failure comes first.
- 🔥🔥 **Burning**: no worker started for longer than `--idle` while eligible
  work or eligible workers exist. A stopped rotisserie burns the food.
- ❔ **Unknown**: the worker runs could not be read. `--follow` does not alert
  on it and checks again on the next interval.

Each verdict names the most likely reason and the command that digs further
(👉). Burning reasons, in the order they are checked:

| Reason | Means | Next |
|---|---|---|
| store-unreachable | the factory database step failed on the last dispatcher pass, or Turso reports BLOCKED | `baste schema --via github` |
| dispatcher-none | every recent pass had eligible workers and the controller answered "none" for all of them | `baste unstick --dry-run` |
| dispatch-broken | the dispatcher failed to assign or start a worker | `baste doctor` |
| review-limit, wip-limit | the review backlog or open-PR limit holds new work | `baste unstick --dry-run` |
| no-capacity | no worker was eligible: every provider capped, automatically paused, out of budget or off | `baste backoffs --via github` |
| scheduler-stopped | the dispatcher has not run in 20 minutes | `baste doctor` |
| unknown | none of the above | `baste why` |

The evidence:

- 🧑‍🍳 when the last worker run started and 🍽️ when the last one finished.
  These come from GitHub runs of `free-model-factory-entry.yml`; the factory database's
  lifecycle events are readable only inside trusted jobs.
- 🎛️ the last `--passes` (3) dispatcher passes that ran the assign step: eligible
  workers, assigned, "none", and the controller's reason when the dispatcher
  logs one ("reason not logged" otherwise), plus the sources the filters
  skipped (daily budget reached, turned off, missing credentials).
- 💥 failed runs of the dispatcher, status pages, label claim and serialized runner that works through all ready PRs
  workflows in the window, and Entry runs whose persist job
  failed before recording an outcome, with links. Workflows are matched by file path, not run name.
- 🔁 looping items: each open PR that had 4 or more finished worker runs in the
  last 6 hours, at least half of them wasted (a failure, or a run that ended
  with no work), while it stayed short of `factory:ready`. A run that never
  reached a model, or failed for a factory or provider reason (control plane,
  runner environment, quota, throttle), does not count. Each row names the item, its
  runs (time, action, model, outcome class), the most common wasted outcome and
  the next step.
- 🧊 providers whose models are all automatically paused, 📦 eligible issues, open factory
  PRs and any backlog limit, ⏰ expired holds (factory database claims; readable only where
  the factory database is configured), 🗄️ the factory database step of the last pass and the age of
  the published `db_usage` snapshot.

It reads a bounded set: one page of worker runs, eight dispatcher runs (jobs
and logs for at most `--passes` of them), one page of failed runs, the jobs of
the five newest failed Entry runs, the reliability snapshot and the open
issue and PR lists. Looping items add the worker runs of the last 6 hours (at
most three pages) and the persist-job log of at most 60 of them; a finished
job's log is cached for good once read.

`baste turning --follow [--every 5m]` checks again on an interval and prints
only changes. On Burning it prints a 🚨🔥 alert line and exits 10; on Slowing it
exits 11. The first reading counts, so starting on a burning factory exits at
once. `--notify` also shows a macOS notification (osascript) and does nothing
elsewhere. `--json` keeps plain values (`"verdict": "burning"`), no emoji.

`baste doctor` runs the same logic as its `work turning` check, and
`baste recap` names the longest stretch over 45 minutes without a worker start
inside the recap window. It says 🔥🔥 Burning only when that stretch is still
going and the doctor's `work turning` check fails; otherwise it states the gap. Both control rooms show the verdict at the top
of the overview, above the morning recap.

### Factory state labels

These labels mirror facts the factory already holds. They never start or stop
work: the factory database and the controllers decide, and the label-triggered workflows
ignore their events. The code that changes the state writes the label with the
workflow token. The label doctor (`baste labels --audit`, `--repair`) fixes the ones it can read.

| Label | On when | Off when | Written by |
| --- | --- | --- | --- |
| `factory:parked` | The loop breaker holds the PR at its head | New head, `factory:override`, a claim, incident work | Self-heal periodic check-and-cleanup pass, doctor |
| `factory:needs-split` | The issue is over the size limit or labeled epic, umbrella or tracking | The issue fits, or gets `factory:override` | Dispatcher, doctor |
| `factory:gate-rejected` | The acceptance check rejected an approval at the PR's head | New head, or the required checks pass at the head | Review controller, self-heal periodic check-and-cleanup pass, doctor |
| `factory:duplicate` | An older open PR delivers the same issue (put on the newer PRs) | One PR is left | Self-heal periodic check-and-cleanup pass, doctor |
| `factory:cooling` | The factory database holds the PR with automatic pause between retries or review pointless repeat activity (re-runs, rebases, handoffs) (not a park) | The hold expires | Self-heal periodic check-and-cleanup pass only |
| `factory:incident-work` | The item is an active incident's issue or one of its open PRs | The incident ends | Self-heal periodic check-and-cleanup pass, doctor |
| `factory:split-user-bug` | The child inherits a user-reported parent defect’s scheduling lane, not an independent report, claim, or stage | The child is no longer related to the parent defect | Trusted split creation or reconciliation |

A closed or merged item loses every state label: the periodic check-and-cleanup pass finds them with one
search per pass. `factory:incident` is not in this table. It is the owner's
input that declares an incident, so its events still trigger work.

### Label glossary

`baste labels` prints every factory label and state. Each entry says what the
label means, what sets it, what clears it and what it blocks or allows. The
glossary lives in `src/rotisserie/factory_console/service/label_glossary.py`.
A test reads the label constants of the factory runtime and fails when a label
has no entry.

`baste labels N` (or `issue:N`, `pr:N`) reads the item's labels from GitHub on
the `--repo` repository or the saved default. It prints one line per label
with its meaning. A label with no entry is "not a factory label". The last line
says what the labels show the factory does next, for example
`held: no worker until a new head, factory:override or a claim`. When the
labels leave the next step open, the line names `baste why issue:N` or
`baste follow pr:N --once`. Labels only mirror the factory database, and those two
commands read the full state.

```bash
baste labels                 # the glossary
baste labels 5963            # each label on #5963 and what the factory does next
baste labels 5963 --json     # the same as JSON
baste labels --audit         # label doctor dry run (was bare `baste labels`)
```

Any doctor flag (`--audit`, `--repair`, `--delete-legacy`, `--run`,
`--no-wait`, `--via github`) runs the label doctor. An item number with a
doctor flag is refused. Both control rooms serve the glossary (the Label
glossary button under Diagnostics) and the item form (the Labels button on an
item). The hosted control room runs both as live reads after sign-in.

### Label projection from the store

`baste labels --projection MODE` compares each open item's owner and stage
labels with the store (issue #742). `MODE` is `off`, `shadow` or `enforce`;
without it, `FACTORY_LABEL_PROJECTION`, else `off`.

* `shadow` reports drift and writes no label. The control room's **Label
  drift** button runs it.
* `enforce` replaces each drifted item's whole label set in one request. Do not
  run it until every stage writer records stage in the store.
* An unreadable store stops the run before any label write.

Only owner labels (`factory:unowned`, `factory:claimed`, `factory:<n>`) and
stage labels change, plus the `factory` marker and `factory:available` beside a
new owner. Priority, bug, epic, area, `via:` and blocked-reason labels are
never touched. `factory:local`, `agent:*` and manual-only items are preserved.

`baste labels --backfill-stage` copies current stage labels into the store as
`inferred`. An inferred stage never changes a stage label.

### Plain-English glossary and disposition

`baste glossary` is the plain-English companion to the label glossary above:
it prints what factory words mean (lease, receipt, store, lane, …) grouped as
labels & disposition, claims & ownership, reviews & merges, and system parts,
and `baste glossary TERM` prints one entry. Label meanings are read at run
time from the same `label_glossary.py` above, so this page does not mirror
them by hand; factory-word definitions live in
`src/rotisserie/factory_console/service/glossary.py`. An unknown term exits
non-zero with the closest matches.

`baste disposition` turns one label combination into one plain sentence —
who holds the item, what step the labels say it is on, any blocker the labels
signal, and the next step. Claims are phrased as what the labels say;
conflicts and red checks cannot be known from labels and are never invented.
Use `--labels a,b,c` for a pure, fetch-free sentence, or `--pr N`/`--issue N`
to read the item's labels (in `--repo` or the saved default). For a PR it
also reads the formal review decision: when the `factory:approved` label is
present but no formal APPROVED review exists on the current commit, the
sentence warns that the label alone never merges it.

### Duplicate PRs

Two or more open PRs that deliver the same issue (the `factory:duplicate`
rule) are handled in the self-heal periodic check-and-cleanup pass
(`factory_self_heal_duplicates.py`). The periodic check-and-cleanup pass keeps the PR with green CI at
its head. Among several green PRs, or none, it keeps the one with the fewest
unresolved review threads, then the older one. For each other PR it posts a
trusted comment that links the kept PR and lists the files that PR changed and
the kept PR does not, leaves the same list on the kept PR, labels the duplicate
`factory:duplicate`, and records the judged head in the factory database. It does not
close the duplicate: the branch stays and a person decides. The kept PR's next
repair run reads the file list as context
(`factory_duplicate_context.py`, staged from trusted main) and ports what
applies. Only PRs that claim the whole issue are handled: a `Part of #N.` slice
or a `factory/work-checkpoints/` branch never is. The factory database event is written
after the comments, so a failed pass is finished by the next one without a
second comment, and a PR handled once is not handled again. While any PR of the
group has a worker owner label (`factory:N`, `factory:local`) or an `agent:*`
label, the whole group waits. One periodic check-and-cleanup pass handles at most two groups.

### Holds on admitting new issues

The dispatcher's pool pass sends no implement run to an issue in two cases
(`factory/.github/scripts/factory_issue_intake_guard.py`):

- An open PR delivers part of it: a `Part of #N.` line or a
  `factory/work-checkpoints/issue-N/` branch. A closing PR (`Closes #N`) already
  holds its issue. Merged slices do not hold it; the implement run's prompt
  names them and asks for only the remaining work.
- It is too large for one task: its body is over 16,000 characters
  (`FACTORY_ISSUE_BODY_LIMIT`), or it carries an `epic`, `umbrella` or
  `tracking` label. The factory comments once and adds `factory:needs-split`,
  then splits the issue on its own (`factory_self_heal_split.py`):
  - The dispatcher's self-heal periodic check-and-cleanup pass sends one `split` run (target `split:N`)
    to the model with the best track record for splits. A `factory` issue
    labeled `umbrella` is split even after a merged slice made it
    `factory:ready`. An epic or PRD, an acceptance parent, an issue that
    already lists its children (`- [ ] #N`) and a claimed issue is not split.
    The run edits nothing:
    the model answers with a plan of 2 to 8 child issues, each with a title, a
    body, 1 to 3 acceptance criteria, the files it touches and its blockers
    among its siblings. A run whose plan is missing or invalid fails, and the
    periodic check-and-cleanup pass tries again after 6 hours, at most 3 times.
  - The worker validates the plan, and the trusted Entry persister validates it
    again, checks the dispatcher's `action=split` claim, and records it in the
    factory database once per parent, so the parent never gets a second, different set.
  - Trusted code writes each child body: a `Part of #N.` line, the acceptance
    criteria, the files and a `Blocked by:` list of sibling issues. Each body
    must pass the factory's own parsers: under the size limit, not held for a
    split, not manual-only, not an acceptance parent, and declaring exactly its
    sibling blockers.
  - The periodic check-and-cleanup pass creates the children in blocker order with `factory` and
    `factory:unowned`, records each in the factory database, and resumes the same plan on
    the next pass after a failure. It adopts a child it created but did not
    record (by the child marker in its body) before it creates another.
  - The periodic check-and-cleanup pass writes a `parent-child` link per child and a `blocks` link per
    sibling blocker to the dependency database (`factory_deps`).
  - The parent gets the `tracking` label and one comment with the checklist
    and a split-done marker. A parent is never split twice and a child is never
    split. The periodic check-and-cleanup pass leaves the parent open once every child is closed as
    completed, with a comment for a person. To undo a split, close the children
    (as not planned): the parent stays open.

A targeted run, `factory:override` and `factory:claimed` are never held.

### Looping items and the breaker

One rule, `factory/.github/scripts/factory_item_loop.py`, decides whether an
item loops; `baste turning`, `baste doctor`, `baste recap`, both control rooms
and the dispatcher all call it. The defaults are 4 runs and 6 hours
(`FACTORY_LOOP_RUNS`, `FACTORY_LOOP_WINDOW_SECONDS` in the job environment).

The factory acts on it in two places:

- The dispatcher's pool pass holds a looping PR or issue, so no new worker of
  any kind (review, review findings, merge conflict, CI repair, implement) goes
  to it. Its `none` reason names `held: looping`.
- The dispatcher's self-heal periodic check-and-cleanup pass parks a looping PR once per head: one
  trusted comment that says why and what to do next, and a `loop-parked` factory database
  event. The park holds while the PR's head stays the same, in any stage, and
  the `none` reason names `held: loop-parked`. A stage change does not clear the park,
  because a failed worker's own claim-clearing flips the stage. A new head
  clears the park, and only runs after the park count again.

The park adds the `factory:parked` label. The same periodic check-and-cleanup pass removes it when the
hold ends: a new head, an owner `factory:override` label, a `factory:claimed`
claim or active incident work. The label doctor (`baste labels --repair`) fixes it to match
the park at the PR's current head. The label never holds or clears anything;
the factory database does. A targeted or forced run (`baste run --target pr:N`), an owner
`factory:override` label and a `factory:claimed` claim are never held. A
targeted or forced run on a parked PR ends the park, even if it pushes nothing:
the dispatcher records a `loop-released` factory database event and removes the label.
Only runs after the park is cleared count toward a new park.

A park is never a closure. A later periodic check-and-cleanup pass re-reads the evidence and either
clears the park for one targeted repair (a small real diff) or leaves it
parked and prints an operator note:

- The note names the head it judged and what the periodic check-and-cleanup pass observed, and says what
  a person might do: close the PR, push a fix, or re-age the park with
  `baste reopen pr:N --yes`.
- `baste reopen` clears the park, re-ages the attempt window and puts the PR
  back in the queue. `baste close pr:N --reason TEXT` closes work that should
  not be done.
- The factory never closes a pull request by itself. ComicPile #6726 was closed
  as a failed attempt at 02:41, reopened by its owner at 02:56 with the same
  never-reviewed head, and closed again at 03:06 by the same heuristic. A
  heuristic is not trusted with an operator's work.

An owner override, a claim, an outside agent, incident work or a live claim
exempts the PR, as for the park itself.

Every terminal worker run records the head it observed, so a run that names a
head other than the one the PR currently has is not evidence about this head.
A run with no head at all counts only while no park holds a different head.

`FACTORY_LOOP_RUNS` and `FACTORY_LOOP_WINDOW_SECONDS` still control when a PR
is parked; nothing else consumes them.

A run that delivered work (pushed repairs or opened its PR) counts as progress
even when its agent then hit the deadline. Runs that failed for a provider or
model-catalog reason, or with no class at all (`provider_failure`,
`unknown_failure`, `model_unavailable`, `model_retired_410`), do not count. A second park at the same head is never posted. Issues are not
parked: the live rule holds a looping issue until its runs age out of the
window. `baste
recap` finds parked PRs by their park comment, however old, and lists each
looping or parked PR under "Needs you" with
the reason and the next step: review it yourself, merge it, or force one more
try with `baste run --target pr:N`.

`baste recap` also lists, under "Needs you", each factory PR merged in the
window whose issue is still open. Merge closure keeps an issue open when the PR
says it is only part of the issue (`Part of #N.` or "does not close #N"), or
names the issue only in its title. That issue stays claimable, so a worker can
take it again. The row says which case applies and how to close the issue when
the merge finished it. Both control rooms show the same rows.

## Is the factory itself healthy?

`baste doctor` runs the checks behind problems that were first
found by hand. It exits 4 when any check fails. A check that fails with a
traceback, hangs, or rejects an argument the docs print is usually a stale
install rather than factory state — see
[Is this build made from current main?](#is-this-build-made-from-current-main).

| Check | Fails when |
|---|---|
| reliability snapshot | `factory-stats.json` was never published, or is over an hour old |
| database usage | the published Turso usage is critical (fail) or warn, or over an hour old (warn); it reads `db_usage` from the same `factory-stats.json`, never the Turso API |
| dashboard publisher | the last `factory-status-pages.yml` run failed; names the step and error |
| scheduler | no scheduler run in 20 minutes |
| work turning | `baste turning` says Burning (fail) or Slowing (warn) |
| Rotisserie admitting new issues | the decision on admitting new issues cannot be made, so no fresh issue is admitted |
| worker rejections | one factory check rejected at least half (and 3+) of recent finished workers; that points at the check or the repository, not the models |
| main verification | the exact default-branch commit failed product CI (fail), or has no product CI run yet (warn: *unverified*, never green) |
| install provenance | the installed console was built from a dirty checkout, or a wheel's source checkout's `origin/main` has moved past the revision it was built from (warn); for an editable install, the live checkout is dirty, is not on main, or is behind or ahead of `origin/main` (warn); unknown when no checkout is available |

A check that cannot reach GitHub says so instead of failing. Every check is
time-bounded, and so is the whole scan: a check that runs past its budget
reports `timed out; not checked`, and once the scan's own budget is spent the
remaining checks are listed as skipped. The doctor always answers instead of
waiting indefinitely on a slow API or a stuck `gh` call.

`baste doctor --preflight` is the fast trust check an agent runs before its
first read: one line each for install provenance, the GitHub credential, and
factory database reachability. It makes one cheap authenticated GitHub call, never scans
or dispatches workflows, and exits non-zero when the console cannot be trusted.
A factory database that is not configured here only warns, because operator laptops
legitimately run without one.

`doctor --fix` makes the safe repairs it finds: re-running the stats publisher
(`factory-status-pages.yml`) when the snapshot is missing or stale (GitHub's
15-minute schedule can lag by hours), and dispatching product CI on an
unverified main. That re-reads main first, so it never stacks a second run.
Without `--fix` it only says a repair is available.

### Turso usage and the free plan

The factory moves its state to Turso's free plan (#253). The free plan allows
5 GB storage, 500 M rows read and 10 M rows written per month, and 3 GB of
sync. Row reads count scanned rows. When any quota is exceeded, every database
in the organization answers `BLOCKED` until the month resets. Turso counts
usage per calendar month. The exact reset hour is unverified, so Rotisserie
shows the start of the next UTC month.

```bash
baste db-usage                # last value the status page published
baste db-usage --via github   # fresh read in the label claim workflow
baste db-usage --live --json  # Turso API; trusted jobs with the token only
```

The status page job runs `.github/scripts/factory_turso_usage.py` with the
`FACTORY_TURSO_API_TOKEN` (Platform API token) and `FACTORY_TURSO_URL` secrets.
It adds the result to `factory-stats.json` as `db_usage`. The organization
and database names come from the URL (`{database}-{organization}.<region>.turso.io`,
split at the last hyphen). Set the `FACTORY_TURSO_ORG` or
`FACTORY_TURSO_DATABASE` repository variable when a name contains a hyphen at
the split. The published value holds counts, status and dates only.

| Status | When |
|---|---|
| `ok` | nothing below |
| `warn` | any allowance projected over 70% at month end, the factory database projected over the owner targets (50 M reads, 1 M writes, 250 MB storage), or overages enabled |
| `critical` | any allowance over 90% used now, or Turso reports blocked reads or writes |
| `not_configured` | the token or URL secret is missing |
| `error` | the Turso API could not be read |

Projections are a straight line from the month so far to month end, from at
least one elapsed day. Storage is compared as it stands. Allowances come from
the organization's plan quotas (`/plans`), or the documented free plan when
those are missing. A workflow without the factory database URL labels the usage "not in
use yet".

`pause_new_claims(report, error)` in `factory_turso_usage.py` returns a pause
when the status is critical or a database error says `BLOCKED`. Claims do not
read the published report: `claims_paused` reads usage live from the Platform
API at claim time (one read per minute per process), and `acquire_lease` and
`acquire_slot` raise `ClaimsPaused` at critical usage, so the factory starts no
new work. The published snapshot stays display-only (the dispatcher shows its
status with its age). When a Turso factory database is configured but usage cannot be
read — no `FACTORY_TURSO_API_TOKEN` in the claiming job, or an error report —
new claims fail closed with the reason recorded. An operator's explicit
target, renewals, claim-clearings and outside-agent claims are not paused by usage;
a `BLOCKED` factory database refuses them on its own.

Both control rooms show it on the Diagnostics page (Database usage). The
hosted page serves it from the published snapshot without sign-in.

### Numbered migrations

```bash
baste migrations             # who claims which version, and what is free
baste migrations --json      # the same view for scripts
```

Two factory PRs can each add `V9__x.sql` while main has only `V8`. The
required checks for merging then denies the second one and the migration lane parks it in
`factory:migration-wait` until someone renumbers it by hand — discovered
late, in CI, instead of up front. Run `baste migrations` before choosing
a version for a new migration. It reads the repository using Rotisserie's `[[migrations]]`
families from `.rotisserie/config.toml` on the default branch (the
Alembic default applies, and says so, when none are declared), lists
each family's versions on that branch and the migration files every
open factory PR adds, flags every version claimed twice (on the branch,
across PRs, or within one PR), and suggests the next free version for
new work plus a renumber target for each colliding PR — the
lowest-numbered claimant keeps a contended version that is free on the
branch. The scan is bounded (one page of open PRs, one page of files
each); a PR whose files cannot be read is named in place instead of
failing the view. Read-only.

Why allocate at landing instead? The audit behind this command found
landing-time renumbering is the wrong layer for this factory: the
migration lane is a label-only controller whose workflow holds
`contents: read`, so it cannot push a rename to a worker branch without a
permission escalation; any push changes the head and invalidates the
review of the current commit and checks that gate the merge; and regenerating a
schema fixture at landing needs a database the lane does not run. The
resource is also avoidable in the first place: refinery (and tools like
it) can apply unversioned migrations (`U<epoch-seconds>__slug.sql`) in any
landing order, with only uniqueness required — the scheme on the repository-using-Rotisserie side
`baste migrations` now verifies. Sequential families keep the view and
the helper as diagnostics; unique-version families should never collide.

A free number is not permission to land now. Unique identifiers are not
dependency ordering: a late-arriving migration can still collide with a
newer claim on main or in an open PR, a migration that depends on another
must carry a later number than its dependency (the view mints strictly
above every existing number, and worker guidance says the same), and
fresh-install replay still applies migrations in number order — so
dependent ordering is preserved exactly when numbers reflect dependency
order, while independent migrations may land in any order. The view
checks uniqueness and ordering claims; it does not replace the repository using Rotisserie's
replay tests for a dependent chain.

This view, the renumber helper, and the allocation guidance are
**interim**. Retirement criteria: delete them when the repository using Rotisserie's
unversioned-migration adoption has landed and been observed in
production — late, independent, and dependent migrations landing and a
fresh-install replay all proven on the unique-number scheme — and no
sequential family remains that needs them. Guidance that outlives the
shared resource it guards becomes permanent friction.

To renumber a colliding PR, use the helper the factory overlay installs
at `.github/scripts/renumber_migration.py` (dry run by default):

```bash
python3 .github/scripts/renumber_migration.py native/migrate/migrations/V9__x.sql --to 10
python3 .github/scripts/renumber_migration.py native/migrate/migrations/V9__x.sql --next-free --execute
```

It renames the file, rewrites the exact filename references it finds in
text files (listing every file it touches), verifies the directory holds
each version once, and refuses — changing nothing — on a lockfile,
binary, oversized file, or a longer token containing the old name. It
never overwrites a file or edits another migration. Fixtures derived
from the migration set are never hand-edited: declare
`fixture_command = "..."` on the `[[migrations]]` family to have the
helper run the repository using Rotisserie's regeneration command on `--execute`, or it
prints that next step. `--baste-json` can feed a saved
`baste migrations --json` document into `--next-free`.

Both control rooms show it on the Diagnostics page (Migrations).

### Factory database schema

```bash
baste schema --via github           # status, read with the read-only store token
baste schema --apply --via github   # run every schema statement now
baste schema --json                 # direct, inside a trusted job with the store
```

The status lists each table and index that `factory-state.sqlite.sql` creates
and whether the factory database holds it, the stored `_schema_version` against the
code's `SCHEMA_VERSION`, and the last upgrade attempt from the
`_schema_upgrade` table: its result, the objects it created, the workflow run
and the error. `--via github` runs the read in the Rotisserie Operator Read
workflow. `--apply` runs the `schema-apply` mode of the label claim workflow,
which holds the write token. Each schema statement is `IF NOT EXISTS` or
`INSERT OR IGNORE`, so apply only creates what is missing. It also restores an
object that is missing at the current version, which the upgrade for older schema versions
skips.

| Status | When |
|---|---|
| `ok` | every object exists and the stored version matches the code |
| `missing` | one or more expected tables or indexes do not exist |
| `behind` | the stored version is lower than the code's version |
| `failed` | the last upgrade attempt failed |
| `ahead` | the stored version is higher than the code's version |

The status page job publishes the status as `schema` in `factory-stats.json`.
`baste doctor` reads that value and warns when the status is not `ok` or is
over an hour old. A repository using Rotisserie must re-run the installer to get the
`schema-apply` option in its label claim caller.

### Moving the factory state from Neon to Turso

`baste store migrate` copies the factory's Neon state into the libSQL factory database
once, before the cutover (#257). It starts `factory-store-migrate.yml` in the
repository's Actions, which reads Neon with the `NEON_API_KEY` secret and the
`NEON_PROJECT_ID` variable and writes with `FACTORY_TURSO_URL` and
`FACTORY_TURSO_TOKEN`. This machine never connects to either database.

```bash
baste store migrate --dry-run      # read and count only; writes nothing
baste store migrate                # copy, then count every copied row back
baste store migrate --run ID       # read an earlier run's summary
```

Run the dry run first. It reports what would be copied and what is skipped,
with a reason for each skipped row. It also reports the number of
`factory-projection-v1` keys, every provider budget row that holds a limit or
an automatic pause (the source and the column names only), and the row count of every
Neon factory table. A table that does not exist is reported as absent.

The tool (`.github/scripts/factory_turso_migrate.py`) reads Neon inside one
read-only snapshot. It maps claim, automatic pause and health reset keys to
`factory_lease`, `factory_backoff` and `factory_repo_state`, and copies events
and the typed tables. Projection, GitHub read and open-list keys stay in Neon.
Expired reservations are not copied. Expired external claims are copied,
because they still hold their targets. An event without an `event_id` gets
`neon:<id>`, so a re-run finds it again.

Each batch is one transaction of inserts that skip a row whose key is already
stored, so a stored row is never overwritten. After each batch the tool
counts the copied keys in the factory database. The run reports `mismatch` and exits
non-zero when a count does not agree. An interrupted run is started again from
the beginning and copies only what is missing. A completed run writes a
marker event, and a later run reports `already_migrated` and copies nothing:
copying again after the cutover would bring back claims and automatic pauses that the
factory has cleared since. Copy before the factory writes to the factory database, so
the copied events keep their order.

The summary artifact `factory-store-migrate-<run>` holds counts, table names,
row category names and provider source names only.

### Serialized merges

Workers build and review concurrently, but merges are serialized:

1. Only the factory's pass that works through all ready PRs merges ready PRs, at most one per run.
   The dispatcher triggers it each tick and never merges itself. A worker's
   canonical merge route goes through the same required checks.
2. A merge lands only onto a main commit whose product CI passed (`green`).
   `pending` waits. `unverified` (no run) waits too, and gets CI dispatched,
   because factory merges use `GITHUB_TOKEN`, which fires no push event.
3. Before merging, the route takes an exclusive claim on main's exact SHA (an
   annotated tag `factory-merge-claim/<sha>`; GitHub refuses a second create).
   Two actors that both saw the same green main cannot both merge. A claim older
   than 15 minutes belongs to a crashed run and is reclaimed. Claims are
   deleted after the merge.
4. After a merge, the route dispatches product CI on the new main. The next
   merge waits for that verdict.
5. A `red` main admits the main-repair fast lane: ready PRs carrying
   `main-breakage`, still under every normal authorization and the required
   checks on the current commit. When no ready PR carries the label, an authorized ready candidate
   without it may be preview-validated with a synthetic merged-tree CI run;
   only a green preview is landed. Each pass that works through all ready PRs probes at most
   `FACTORY_DRAIN_REPAIR_PROBE_LIMIT` non-green repair previews (default 3,
   clamped 1-10), clears each claim, logs the remaining candidates and
   leaves the rest for later runs. The probe order rotates by run (an offset
   from the run id modulo the candidate count), so every candidate gets its
   turn instead of the first non-green ones being re-probed forever, and a
   queue of non-fixing PRs still cannot hold up the pass that works through all ready PRs for hours. When opening
   or updating a PR intended to repair red main, add `main-breakage` so it gets
   the direct fast lane and priority instead of preview validation. A broken
   main can't deadlock merging.

Product CI defaults to `ci.yml`. Set `FACTORY_MAIN_CI_WORKFLOWS` (comma list
of workflow files) to require more. Each must accept `workflow_dispatch`. A
path-filtered workflow still runs when dispatched. Per workflow, the newest
run on the commit is the verdict, so a re-dispatched run supersedes a flaky one.
Cancelled counts as failed.

The service behind this (`rotisserie.factory_console.service.main_health`)
accepts already-fetched data, so one snapshot can serve several checks.

## Outside agents (ChatGPT, Codebuff, Claude Code, a phone)

Any agent can ask for the next meaningful work and reserve it through the same
claims the factory's own workers use:

```bash
baste next --json                       # ranked offers, read-only
baste reserve-next --client chatgpt --json
baste renew UUID --client chatgpt
baste release UUID --client chatgpt
gh workflow run rotisserie-external-claim.yml --ref main \
  -f operation=handoff -f client=chatgpt -f claim_id=UUID -f evidence=PR_URL
baste revoke UUID --reason TEXT         # operator: remove a claim
```

Handoff always runs in the bridge workflow, which records the head's author
model so it can never approve its own work. `run --take-over` also removes an
outside agent's claim on the target. Agents
with only GitHub access use the installed **Rotisserie External Claim
Controller** workflow. Full rules: [external-agent-claims.md](external-agent-claims.md).

### Label claims from the console

These commands drive the label claim controller (#191). They need no connection
to the factory database on your machine. Each one waits for the controller's own answer:

```bash
baste claim pr:N                # add factory:claimed, show accepted/rejected
baste finish pr:N               # remove it, show the hand-off or release
baste wait-for-work --claim --via github   # wait, then claim the first item
baste runs pr:N                 # the controller's recent runs and results
baste runs                      # workflow runs in this repo since --since (24h default)
baste runs --since 3d --status failure --limit 50
baste runs --workflow ci.yml    # one workflow only
baste follow pr:N               # print each stage change until done or held
baste follow pr:N --once        # where it stands now
baste labels --via github [--repair]       # label doctor report
baste leases pr:N --via github  # who holds it in the factory store
baste why issue:N --via github  # eligibility plus the store holder
```

`wait-for-work` never offers a review of a PR you authored, because GitHub
refuses that review. `claim`, `finish` and `labels --via github` take
`--no-wait` to start and return at once (the web UI uses that form). Any GitHub failure now names the request that failed (`failed_request` in `--json`), without field values.

If only the reusable workflow exists (Rotisserie's own repository), you can also dispatch the label claim workflow directly.
Do this only for read-only factory database reports (`leases`, `backoffs`, `estimate-history`, `db-usage`).
Factory database writes stay on the caller path of the repository using Rotisserie.
You can read claims from the factory database only where the repository holds the database secrets.
Without those secrets, the report falls back to owner labels with a note.

<a id="handing-an-item-to-an-outside-agent"></a>
### Hand an item to an outside agent

```bash
baste assign pr:N --agent claude                 # claim, label agent:claude, post the task
baste assign pr:N --agent chatgpt --task-file task.md
baste assign issue:N --agent freebuff --kind implement
baste assigned                                   # who holds what, and for how long
baste finish pr:N                                # the agent ends it; removes agent:NAME too
```

`assign` adds the `agent:NAME` label (if the label does not exist, it creates it).
That label asks for a claim in the factory database under the agent's own name, so
factory workers stay off the item. `assign` first ends the claim of any other
`agent:*` label on the item. Then it posts one task comment.

Without `--task` the task follows the item's stage: review, merge-conflict, ci-repair,
review-findings or implement. It adds the files main also changed (as
`baste conflicts` shows them), the failing checks (as `baste checks` shows
them) and the linked issue's acceptance criteria. Each task tells the agent
to put a `Model:` line on its commits or review, and to end with `baste finish`. A PR at another stage (building, ready or blocked) has no
default task, so `assign` refuses it unless you pass `--kind` or `--task`.

With `--no-wait` (the web UI uses it) the label only asks for the claim.
The task comment says so, and the agent starts after the factory's `Accepted` comment.
`--no-wait` also refuses an item that has another `agent:*` label, because nobody
waits to see that claim end.

When the controller refuses the claim, it removes the label and `assign` posts no task. A `factory:claimed` claim also refuses it: run `baste finish` first.
A repeated `assign` with the same task does not post it again.
The web UI's Item tracker has Assign to agent and Agent holds.

### Resetting one model's health

```bash
baste health reset nvidia/moonshotai/kimi-k3.1-pro --via github
baste health reset MODEL --source nvidia --via github
```

`health reset` deletes one model's health bench rows and model automatic pause rows,
for every source or only `--source`, through the trusted model health reset
workflow. MODEL is the ID that `baste backoffs` lists, or the `source/model`
form that run titles print. It lists each deleted row. Worker, provider and
pool automatic pauses stay, retired (HTTP 410) records stay, and so does every other
model's state. The repository's reset
marker stays too, so a new failure of this model can still count its recent
failures. `backoffs reset --quota-only` is the repository-wide reset. An
repository using Rotisserie whose reset caller predates the `model` input gets "re-run the
Rotisserie installer". The Diagnostics page has Reset one model.

### Pausing the factory for maintenance

```bash
baste pause --reason "store migration"   # turn off dispatch, claims and state writers
baste resume                             # turn back on what pause turned off
```

`pause` turns off the dispatcher, dispatch recovery, the compatibility
dispatcher, the roster successor, the label and external claim controllers,
the runtime observer, check projection, status pages and the factory board.
It records the
reason, the time and the list in the `FACTORY_PAUSED` repository variable.
`status`, `turning` and `recap` then start with "paused since TIME: reason".
Running work is not cancelled. `resume` turns on only the workflows in that
list, so a workflow that was already off stays off, and it lists each one.
A second resume with no pause record changes nothing; an unreadable or invalid
record refuses to change any workflow, rather than guessing what to restore.
Both need your own `gh` login with the workflow scope
(`gh auth refresh -s workflow`), so they are CLI only: neither control room
has a Pause or Resume button, because the operator workflow's Actions token
cannot turn workflows off or write the variable. While paused, `assign`
refuses, because no claim controller answers.

## Other front ends

The console's logic lives in `rotisserie.factory_console.service`, which never
prints, prompts or parses arguments. It returns typed results with `to_dict()`
and structured reason codes (`Reason.code`, plus the issues, PRs and setting
involved), so a TUI, web page or MCP server can call it directly:

```python
from datetime import UTC, datetime

from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import providers, queue, unstick

github = GitHub("owner/repo")
now = datetime.now(UTC)
summary = queue.summarize_queue(
    github, now=int(now.timestamp()), variables=providers.repository_variables(github)
)
plan = unstick.plan(github, now=now)
print(plan.to_dict())
```

`queue` (why), `unstick` (plan and start), `outcomes` (did it work),
`catalog` (models offered now), `dispatch` (submit a request),
`reliability` (track record), `providers` (setup), `labels` (label doctor) and
`claimops` (label claims, controller runs, following an item) are in the service so far.
Older commands still mix reading, deciding and printing in `commands.py` and
move into the service when they are next changed.

## GitHub API limits and retry times

`baste limits` shows REST core, GraphQL, and search quotas for the
**authenticated local GitHub CLI credential**, including used/remaining requests,
local reset times and countdowns. `baste limits --json` exposes the
same resource counters and UTC reset timestamps as structured data. Factory
worker GitHub App installation tokens may have **different limits**, so
`limits` also shows the factory App installation's REST budget. It reads the
"Factory installation REST budget" line that the newest successful dispatcher
run's quota check printed, with its age. It warns near the dispatcher's
1,200-request reserve, below which the dispatcher skips dispatch, and it says
when that reading is stale because its reset time has passed. It costs this
credential about three REST calls, so it is skipped when this credential's own
core quota is spent.

If GitHub rate-limits an operation, Rotisserie consults the quota endpoint and
prints the earliest **known** retry time. A primary REST quota reset is shown
only if the REST core bucket is confirmed exhausted. For secondary throttling,
the server's Retry-After is used when available; otherwise the retry time is
**unknown**. A quota reset is not a promise that GitHub will lift a separate
secondary limit. If even the quota endpoint fails, the CLI reports that instead
of guessing an ETA. `doctor` stops querying GitHub after a throttle and marks
later health checks as **not checked**, not as unhealthy. `doctor --fix` does
not attempt repairs until it can read GitHub.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | accepted, started, or finished |
| 2 | used incorrectly (unknown provider, bad model ID, bad target) |
| 3 | no work assigned: nothing waiting, or the item is held by another worker |
| 4 | the scheduler, worker or model failed |
| 5 | GitHub unreachable, not logged in, or rate limited |
| 6 | the outcome could not be confirmed |
| 10 | `turning --follow`: the factory is Burning |
| 11 | `turning --follow`: the factory is Slowing |
| 130 | you stopped watching; the factory keeps working |

## Reliability and the daily report

The factory's dashboard job publishes `factory-stats.json` to the
`factory-status-live` branch every 15 minutes. It holds counts of finished
worker runs per provider and model (delivered, finished, idle, failed, and
failure reasons) from the trusted outcome ledger. `stats` and `models` show
those counts. `report` combines them with what merged, the most common recent
failure reasons, whether the scheduler is still running, and main's checks.
It also links the public explorer (`https://OWNER.github.io/`) and states the
age of its published `factory-health/data.json`. Data older than one hour, or
without an observation time, is reported as stale; missing or unreadable data
is reported as unavailable. Only the text daily report reads that snapshot;
`--json` loads, including web overview panels, never do.

## Settings

Every pacing number lives in one registry,
`factory/.github/scripts/factory_settings.py`. `settings NAME VALUE` validates
the value and stores it as a repository Actions variable. Every factory
workflow receives the variables as `FACTORY_REPO_VARS`, so a change applies to
the next run without a commit. `settings NAME --reset` restores the default.
Priority order (`FACTORY_PRIORITY_ORDER`) decides which kind of work is
picked first. `prioritize issue:N` raises one item within its kind.

### Entry concurrency

`FACTORY_ENTRY_CAP` (default 12) is a safety ceiling, not a target, on how
many Entry sessions the dispatcher and assignment may run at once. It is
the vendor-neutral capacity setting: every provider except an explicitly
enabled OmniRoute source shares it. Roster dispatch is filter-then-cap: a
generous bounded offer window (200 candidates) passes the credential,
quota, health and budget filters and ranking first, then per-source caps
derived from factory database provider budgets and the checked-in daily source
budgets (hard caps such as cloudflare-workers-ai at 1/day kept verbatim)
pace each source, and only then does the global ceiling truncate the
remainder. The atomic claim batch re-validates the per-source budgets at
admission, so the offer-phase caps are pacing, never authorization. With
OmniRoute off, the dispatch log reports the effective value as
`Entry capacity: {"enabled": 0, "in_flight": ..., "cap": ..., "remaining":
...}` and truncates the eligible worker list to `remaining`.

OmniRoute keeps its own smaller free-pool ceiling,
`FACTORY_OMNIROUTE_FREE_ENTRY_CAP` (default 3), and only takes effect while
`FACTORY_OMNIROUTE_ENABLED` is on. While it is off, `omniroute-free` is not
offered or rotated, so it does not consume capacity from the other sources.
The OmniRoute route selection, worker, status probes and observability code
remain source-specific and are not load-bearing for any other provider.

## Turning providers and models off

```sh
baste providers disable local-ollama --reason "fans too loud"
baste providers enable local-ollama
baste models disable opencode-go opencode-go/hy4-flash-free --reason "loops"
baste models enable opencode-go opencode-go/hy4-flash-free
baste providers          # the Switch column shows what is off and why
```

The switch writes two repository variables. Every factory workflow receives
them in `FACTORY_REPO_VARS`, so the next dispatcher tick obeys a change without
a deploy.

- `FACTORY_DISABLED_PROVIDERS`: a comma list of provider names, for example
  `local-ollama,kilo-auto`. `opencode-go` is stored as `opencode-free`.
- `FACTORY_DISABLED_MODELS`: a comma list of `PROVIDER=MODEL` pairs. MODEL is
  the ID that `models PROVIDER` shows.
- `FACTORY_DISABLED_REASONS`: JSON with each reason and time. Only the console
  reads it. Workflows never receive it.

Names and model IDs are checked on write. A double quote in a value would
break the `FACTORY_REPO_VARS` JSON, and then every setting and switch falls
back to its default. Edit these variables with the console, not by hand.

Every place that picks a provider or a model obeys the switch:

- roster offers (`factory_dispatch_credential_filter.py`);
- worker assignment, including forced runs and automatic targets
  (`worker_skip_reason` in `factory-work-controller.py`);
- automatic model choice and same-run failover, through the trusted model
  exclusion snapshot (`export-model-exclusions`);
- cross-provider failover, through `export-fleet-failover-sources`;
- `unstick`, which never plans a turned-off provider or model;
- the local Ollama review offer in the dispatcher, and the Local Ollama Review
  workflow itself on every trigger (`local-ollama`);
- PR-Agent advisory review (`routeway`, `requesty`, `orcarouter`).

A run that names the provider (`run PROVIDER ...`) or the exact model may still
use it. A disable never cancels work that is already running. To stop it, run
`baste cancel issue:N` (or `pr:N`).

Dispatch by worker ID (`fixed-model-factory-dispatch` with `worker=`) obeys
the switch: a worker ID does not name the provider. OmniRoute chooses its
upstream providers itself, so only `omniroute-free` as a whole can be turned
off. The provider health probes and the DeepSeek auth comparison check
providers but never pick one for work, so they ignore the switch.

The local overnight scripts (`factory/scripts/opencode-factory.sh` and
`opencode-model-scout.sh`) run on your own machine with their own
`FACTORY_ALLOWED_PROVIDERS` list. They do not read repository variables.

### Redlining an exact free offer

Use a boost when a particular model is free for a limited window and you want
the factory to keep it busy. Name the exact provider and model, not just the
provider or a family of models:

```sh
baste models boost opencode-go opencode-go/subq-savant-1.4-free \
  --until 72h --reason "free promo"
baste models opencode-go
baste models unboost opencode-go opencode-go/subq-savant-1.4-free
```

While the boost is active, ordinary Rotisserie provider/model automatic pauses and a
poor delivery record do not bench the designated pair. A boost never re-enables
an operator-disabled provider or model. It is not a way to override denied
access, exhausted free quota, provider-imposed retry limits, or the configured
number of simultaneous reservations. Other eligible workers can do ordinary
work; a redline attempt must not quietly become an ordinary fallback attempt.

The command records an instruction, not proof that a model is available or
free. At selection time the factory must establish that the **exact** route is
currently free. A similarly named model at another provider, an unknown price,
or a route that can consume paid credits is not a substitute. If the requested
offer cannot be used, that redline attempt does not run a different model.
The supported routes are fully qualified OpenCode Go/Zen models verified
against the authenticated catalog and named OpenRouter `:free` variants,
not OpenRouter's automatic free router or generic free-tier allowances.
A redline also declines an attempt if project OpenCode settings could
override the pinned route. That restriction does not apply to normal work.

Redlining requires a finite `--until` in the future. Set it to the end of
the free window (for example `72h`, `3d`, `30m`, an ISO date, or a Unix
timestamp). After expiry or `unboost`, new assignments use normal rotation
and automatic pauses again; this does not cancel a running worker. A stored entry
without an expiry does **not** redline. Set a future expiry on the same pair
to opt in. `baste models PROVIDER` shows the configured boost from
`FACTORY_BOOSTED_MODELS`. To verify use, look for the exact pair in the
worker's execution evidence: a boost entry or a reservation is not evidence
that the model ran or delivered a PR.

### Asking when a free model is usable again

Free-tier allowances are not published upstream. When a provider refuses with a
429, the authoritative answer is the response's `Retry-After` (seconds or an
HTTP date) or `X-RateLimit-Reset`; a refusal without either is genuinely
unknown. The factory records a timed refusal on the model's existing health
automatic pause and does not guess.

```sh
baste models availability opencode-go/subq-savant-1.4-free
baste models availability opencode/hy4-flash-free --via github
```

With no model names, the command probes the configured free-promo boosts.
`--via github` runs the repository using Rotisserie's **Factory Model Availability** workflow with
its masked Actions secrets; the direct path reads a local key such as
`~/.config/opencode/go-key`. The table is **model | source | status |
available_after | basis**:

- `basis=retry-after` or `x-ratelimit-reset`: the exact provider time; it is
  stored and the scheduler honors it until then. Retry-After may be seconds or
  an HTTP date; X-RateLimit-Reset may be microseconds (the plugin relays it
  verbatim), milliseconds, seconds or a delta. Zero means now; negative,
  non-finite or beyond-32-days values are `unknown`, and no input raises.
- `basis=available`: a 200 proved the model runs now.
- `basis=blocked`: 401/403; access, not capacity.
- `basis=unknown`: a 429 without a duration. No wait is invented, and the
  dispatcher is not given a false boundary.

`baste models PROVIDER` publishes the same boundary in its Available column,
and `baste backoffs` prints it relative to now and in local time. A free-promo
boost is still skipped by its own capacity refusal. A paid provider's account
budget filters only its own source, so it cannot skip a promo on `opencode-free`.

### Auditing providers that never deliver

`baste providers audit` reads the published reliability snapshot and lists
providers that ran at least `--min-runs` times (default 10) and delivered no PR
in `--window` (`24h` or `7d`, default `7d`), worst waste first.

```sh
baste providers audit
baste providers audit --window 24h --min-runs 5
baste providers audit --apply --reason "0 delivered in 7d"
```

Without `--apply` it only reports. It prints each candidate and the total runs
they burned. A zero-delivery provider is still eligible for work. A free offer can turn hot at any time.
Treat the list as a probe budget, not a kill list.

`--apply` turns every candidate off through the same switch as `providers disable`, with the given `--reason`.
That is a hard stop. It counts providers already off, without a new write. The command does not cancel active work.

### Adding a provider

A new provider is a Rotisserie code change, not a switch. The former
`factory/defaults/providers.toml` overlay was removed in #83.

1. Add a `ProviderSpec` to `PROVIDERS` in
   `factory/.github/scripts/factory_provider_registry.py` (source key, OpenCode
   provider ID, secret name, OpenAI-compatible endpoint, display name).
2. Add `FACTORY_HAS_<SECRET>: ${{ secrets.<SECRET> != '' }}` to both dispatch
   steps in `.github/workflows/fixed-model-factory-dispatch.yml`, and declare
   the secret in its `workflow_call` secrets.
3. Declare and pass the secret in `free-model-factory-entry.yml` and
   `free-model-factory-run.yml`, and in the callers
   `factory/install/callers/fixed-model-factory-dispatch.yml` and
   `free-model-factory-entry.yml`.
4. Set the secret in the repository using Rotisserie.

Worker identities derive from the registry, so the new provider gets worker
numbers on the next tick after the repository using Rotisserie runs the new Rotisserie ref.

## Incidents: send free workers to one issue

```sh
baste incident start issue:239 --reason "checkout is down"
baste incident                      # list incidents and their state
baste incident stop issue:239
```

An incident is an issue that must be fixed before anything else. The console
writes two repository variables and labels the issue `factory:incident`:

- `FACTORY_INCIDENTS`: a comma list of `ISSUE:ATTEMPTS` entries, for example
  `239:3`. Every factory workflow receives it in `FACTORY_REPO_VARS`, so the
  next dispatcher tick obeys a change without a deploy. A malformed entry is
  ignored, so a bad value cannot pause the factory.
- `FACTORY_INCIDENT_NOTES`: JSON with each reason and start time. Only the
  console reads it.

An incident is active while its issue is open and still carries the
`factory:incident` label. Removing the label ends it, so a reopened issue does
not restart an ended incident. While it is active:

- the issue and every PR linked to it rank ahead of all other work, owner picks
  (`factory:override`) and main-breakage included, for every worker;
- the issue skips the WIP, review backlog and Rotisserie limits on admitting new issues;
- admission of other new issues pauses. Work that is already running continues,
  and other PRs still get review, CI repair and conflict work after the
  incident's work;
- an operator-forced run (`run --force`) and an explicit owner claim still
  work as usual. The fleet switch and the independent-review rule still apply.

When the issue closes (normally because its PR merged), admitting new issues resumes on the
next tick. The dispatcher then closes the incident's leftover attempt PRs
(`factory/<worker>-<N>-...` branches) as superseded and removes the label. It
never closes a PR under an owner claim (`factory:claimed`, `factory:override`)
or a PR a worker holds; while one exists the label stays, and a later tick
closes the PR once it is free. `incident stop` closes the free attempt PRs at
once, removes the label and clears the variable. On an issue that is still
open, `stop` ends the incident but keeps its PR. Until `stop` clears the
variable, the dispatcher reads an ended incident's issue once per tick.

`--attempts K` (1 to 6, default 3) is stored for racing: several providers
building separate fix attempts at once. Racing needs per-attempt claims and is
not live yet. Until it is, an incident gets one attempt.

The web UI has `incident_start` and `incident_stop` writes and an `incident`
read.
