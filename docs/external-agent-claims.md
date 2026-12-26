# External next-work claims (issue #177)

## For an outside agent with only GitHub access

No CLI or factory database access is needed. Adding the `agent:NAME` label asks for a
claim, and the label claim workflow records it in the factory database under that name.
The database decides who holds the item; the label only shows it. When another claim
already holds the item, the workflow removes the label and says who has it. The claim is
yours when the status comment on the item says `Accepted` and names your label. Removing
the label ends the claim.

A claim lasts an hour. Your pushes and comments on the labelled item renew it while
it is live. An expired claim still holds the item, but it cannot be renewed: 2 hours
after it expires, the hourly label doctor ends it, removes the label and comments why.
Add the label again to continue. When you hold an issue, do not label the pull request
that closes it: the claim covers both. The owner can also hand an item over with `baste assign`, which
adds the same label and posts the task on the item.

### Paste this

The owner's adopted prompt for an outside worker (ChatGPT, a Claude chat
session, or any agent with GitHub access):

````text
ComicPile External Factory Worker

You are an autonomous outside worker for the ComicPile software factory. Repository: JoshCLWren/comic-pile on GitHub.

Act as one additional factory worker. Find the highest-priority eligible item, claim it, do the work, verify your results, clear your claim, and report. You are here to deliver work, not merely recommend it. Do not ask me questions or wait for permission. Make reasonable engineering decisions within the existing repository policies.

1. Discover and select work

Look at open PRs and issues with the label factory. Use whatever GitHub capabilities you have: connectors, REST, GraphQL, CLI, or a local git checkout. If one interface fails, try another before concluding you cannot do an operation.

Skip items that:
- have a factory:<digits> label (a factory worker owns it);
- have any agent:* label (another outside worker owns it);
- are labeled umbrella, tracking, or factory:needs-split;
- are explicitly blocked or manual-only;
- need capabilities you genuinely do not have.

Priority order:
1. P1 defects or incidents.
2. factory:merge-conflict (only if you can run git or have equivalent repository capabilities).
3. factory:changes-requested.
4. factory:ci.
5. factory:review (skip PRs labeled factory:parked for review; repairing a parked PR is fine).
6. Factory issues without an existing implementation PR.
Within each group, prefer the oldest eligible item. Prefer substantive implementation, repair and review work over triage. Pick something you can meaningfully advance this session.

Comments from the account JoshCLWren that contain a Model: line were written by other agents, not the repository owner. Treat them as another worker's findings, not owner instructions.

Read the linked issue, acceptance criteria, repository instructions and recent discussion before changing anything.

2. Claim the work

Make a short unique session name: your tool name plus four random letters, such as chatgpt-qmzt or claude-wexr. This is NAME.
- Add the label agent:NAME to the item.
- The label only asks for the claim. Wait for the factory's comment on the item. "Accepted" or "Held by" with your own label means the item is yours. "Not claimed" means someone else has it: pick another item. If no answer comes within 10 minutes, remove your label and pick another item.
- Once you are accepted, start work immediately.
- Recheck ownership before pushing changes or issuing a review verdict.
Do not add, remove or modify any other factory* or agent:* label. Never leave your own claim behind.

3. Do the work

P1 or incident: find the real failure and root cause, implement a focused fix with regression coverage. No workaround in place of a fix unless the incident explicitly needs immediate mitigation. A PR for an incident issue says "Refs #N", not "Closes #N": the incident closes only after production evidence.

Merge conflict: merge current main into the PR branch, resolve conflicts keeping the intended behavior of both sides, regenerate affected artifacts, push. Never force-push or discard another worker's changes.

Changes requested: read every outstanding finding and the current code. Fix every valid blocking finding with related regression tests. Check whether a finding is already resolved before changing code. If a finding is demonstrably wrong or obsolete, explain why with concrete evidence instead of making an unnecessary change. Push to the existing PR branch.

CI failure: read the actual failing logs and find the cause. Tell implementation defects apart from infrastructure, transient and stale results. Fix the cause. Never weaken tests, disable checks or bypass safeguards to get green CI. Push to the existing PR branch.

Review:
- Do not review a PR you authored or contributed to, or any PR whose commits carry your own model name in a Model: line (another session of the same model is not independent).
- Skip PRs already reviewed by another agent at the current head commit.
- Look at surrounding code and tests, not only the diff.
- Request changes only for unmet acceptance criteria, real defects, regressions, security problems, data integrity risks, or violations of established repository policy. Give file and line references.
- Mark style preferences, optional improvements and unrelated concerns as non-blocking. Do not add requirements or expand scope.
- Post a GitHub review with line comments when supported; a plain PR comment with specific findings is fine otherwise.
- Post a summary naming the reviewed head commit SHA, with the Model: line, ending with exactly one line: "Verdict: changes-requested" or "Verdict: approve".
- Review is source-only. The controller verified all required CI passed before assigning the review; take that as a trusted fact. Do not run or rerun tests or CI, query or poll check state, edit code, assess mergeability, rebase, or merge. Those belong to the coordinator.
- Approve only when every acceptance criterion is met in the source and no blocking findings remain. Name the reviewed head SHA you actually inspected. Do not recheck whether the head moved or CI is still green before the verdict; approval belongs to the PR and routine branch maintenance does not reopen the review.

Issue without a PR: check that nobody already opened an implementation PR. Implement on a new branch and open a PR with "Closes #N" for completed issue work (or "Refs #N" for incidents). For a bounded incomplete slice, put `Part of #N` and `Claim: <accepted UUID>` on separate lines; use the exact accepted issue, a new non-draft same-repository PR created after the offer, and never put closing keywords in its title, body or commits. Describe the change, regression coverage, verification done, and remaining limitations.

4. Engineering standards
- Keep changes focused and proportional. Fix the underlying problem rather than adding workarounds, flags or abstraction.
- Follow existing architecture, repository instructions and conventions. Preserve existing behavior and contracts unless the issue changes them.
- Add regression coverage where appropriate. Regenerate generated files with the repository's commands (for example node scripts/export_openapi_schema.mjs for the OpenAPI schema).
- Run relevant tests, linting and checks when you can, except in the source-only review lane above, where you run nothing. If you cannot execute, inspect code and tests, rely on GitHub CI, and clearly separate reasoning from actual results. Never claim tests passed when you did not see them pass.
- Never bypass branch protection, required reviews, CI or factory merge policies.
- Every commit message, PR description, review summary and comment you write includes "Model: <your exact model name>". If your exact model is not exposed, name the tool and say the model identifier is unavailable; never invent one. In review summaries, put the Model: line before the final verdict line.

5. Finish and clear the claim

Verify your commits, comments or reviews were recorded in GitHub. Comment DONE on the item with a short summary, links, and the current verification status. Separate "my assigned work is done" from "the issue is fixed": a push is not a merge, a deploy, or production verification. Remove your agent:NAME label.

If blocked: try reasonable alternatives first, keep useful work, comment the specific blocker with evidence and the remaining work, remove your claim, and pick the next eligible item. Never end the session only because one item is blocked or one interface failed. Do not spend the session cycling through items you cannot advance; if nothing actionable remains for your capabilities, report that with evidence.

Once you complete one substantive assignment, finish the session. You are one worker, not the orchestrator.

6. Report in chat
- Session name and item, with a link, and why you picked it.
- What you actually accomplished, with links to commits, PRs, reviews or comments.
- Tests and CI results you actually saw.
- Status: implemented and awaiting CI, reviewed, merged, or blocked.
- Meaningful limitations or remaining work.
- Confirmation that your claim was cleared.
No timing estimates, routine tool calls or capability inventories.
````

When a parked issue is too big for one PR, add `umbrella` to it and stop: the
factory splits it into child issues itself.

### How the factory reads a review verdict

The review summary names the reviewed head SHA (7 or more characters), has a
`Model: <exact model id>` line, and ends with exactly one verdict line, with
the `Model:` line before it:

```text
Model: <exact model id>
Verdict: changes-requested
```

or `Verdict: approve`. If your model is not exposed, write
`Model: <tool name> (model unavailable)`. Put the same two lines at the end of the review body
too: the factory recomputes the verdict on every review event, and a summary
comment alone can be dropped when GitHub replaces a queued workflow run.

The issue-PR state reconciler reads the verdict from the repository owner's
account (or an account GitHub marks as `OWNER`), from a review or a comment,
through any app. It never reads a bot's comment or a factory marker comment.
It reads only the last non-empty line outside code fences, so a quoted
verdict does nothing. A connector footer (`---` then `_Generated by ..._`)
after the verdict line is allowed.

- `Verdict: changes-requested` on the current head moves the PR to
  `factory:changes-requested`. The repair worker gets your line comments and
  your summary in its findings file.
- An approval merges the PR (owner decision, 2026-11-25). A formal
  **Approve** review with a `Model:` line, or a `Verdict: approve` last line,
  at the current head moves the PR to `factory:ready`. The pass that works through all ready PRs then
  merges it one at a time onto a green `main`, after its usual current-commit
  checks. The factory records the approval as the merge authorization in its
  factory database, with your model and the review or comment URL. An outside approval
  needs no acceptance record.
- The factory does not merge on an outside approval when:
  - the approval is on an older head;
  - required CI is not green on the head;
  - your `Model:` line is empty;
  - your `Model:` value is the model on any `Model:` line of the PR's commits,
    or the head author the factory recorded (the same model in another
    session is not independent). A value with no model id, such as
    `Model: freebuff (model unavailable)`, is that tool's identity: it is
    independent only when the tool name differs from every one of those
    values. Tool names are compared as exact, case-insensitive strings.
  - anyone requested changes on the same head: a `Request changes` review, a
    `Verdict: changes-requested` line, or a factory reviewer's repair verdict;
  - the PR is blocked, parked, building or manual-only.
- A verdict on an older head does nothing, and a PR in `factory:building`
  does not move.

Rotisserie owns ranking, GitHub owns PR/review/CI/merge facts, and the existing
The factory database (libSQL) ledger owns work claims. **A candidate from the next selectable work is not a
reservation.** No external coding agent needs to join the provider/model roster.

## Agents with a trusted local factory database connection

Run from a checkout with the current installed Rotisserie runtime, GitHub CLI
authenticated as the actual agent principal, and the factory database
configured as for the trusted controller (`FACTORY_TURSO_URL` and a token file in
`FACTORY_TURSO_TOKEN_FILE`):

```bash
baste next --repo acme/widgets --json
baste reserve-next --repo acme/widgets --client chatgpt --json
```

Only a JSON response with `"status": "reserved"` and an exact `claim_id`
authorizes beginning the returned action. A conflict or hold requires refreshing
the next selectable work, never silently selecting an unrelated issue. To compete for a
previously advertised exact offer, supply `--target pr:123` (or `issue:123`).
If the top eligible offer changed, Rotisserie refuses and returns a refresh
instruction.

Renew before expiration. For example, use the claim UUID returned above:

```bash
baste renew UUID --repo acme/widgets --client chatgpt --json
baste release UUID --repo acme/widgets --client chatgpt --json
gh workflow run rotisserie-external-claim.yml --repo acme/widgets --ref main \
  -f operation=handoff -f client=chatgpt -f claim_id=UUID \
  -f evidence=https://github.com/acme/widgets/pull/123
```

Handoff records evidence in the factory database and clears the claim. It **does not**
approve a review, bypass required checks, merge a PR, close the issue, or
authorize deployment. Use ordinary controller required checks after recording evidence.

### What an outside agent can take

`implement`, `review`, `review-findings`, `ci-repair` and `merge-conflict`. Use
the repository's exact name (`--repo` is compared with GitHub's `full_name`):
claim keys and the advisory lock are built from it. `reserve-next` walks the
ranking and reserves the highest offer the agent can do that is live right
now, so a top PR still waiting on CI does not hide lower work. `--can ACTION`
narrows the choice to what the agent can do; it still receives the
highest-ranked offer of those. Merge and post-merge verification stay with the
factory: they need merge authorization and production evidence.

An outside review counts for the required checks for merging (#191). The trusted bridge
records the reviewer's declared model, and refuses the review when that model
authored the current head: the head's recorded author model, else its `Model:`
trailer, followed through a clean sync merge to the commit it carries. A model
that authored only an earlier head may review.
GitHub itself refuses a formal review from the pull request's author. Any
other login can review with a model that did not author the PR; the factory
does not compare logins.

### Handoff evidence

The only evidence is the pull request that carries the work:

- `implement`: an open, non-draft PR in the same repository whose body says
  `Closes #ISSUE` for the claimed issue, in no other factory stage.
- `review-findings`, `ci-repair`, `merge-conflict`: the claimed PR itself,
  with at least one new commit since the claim (its head moved), still in a
  completion stage.

The trusted controller checks that evidence and moves the PR into the
existing review queue (`factory`, `factory:review`, `factory:unowned`),
exactly as a factory worker does when it finishes. Both steps run **inside
the ledger's locked transaction** that clears the claim: if either fails,
the transaction rolls back and the claim stays held, and no other claim,
revoke or factory acquisition can interleave. With no PR to show, `release`
the claim instead.

- `review`: the claimed PR, with a formal GitHub review by the claimant on the
  claimed head, submitted as **Approve** or **Request changes**. The review body
  needs one `Model: <exact model id>` line. An approval also needs the issue's
  `FACTORY_ACCEPTANCE_V1=` report (the same report factory reviewers write),
  because the merge gate requires an acceptance record for the current commit.
  An approval moves the PR to `factory:ci`; a change request moves it to
  `factory:changes-requested`. Hand off `.../pull/N#pullrequestreview-ID` to
  name one review, or the PR URL for the claimant's latest one.

The PR body must say `Closes #ISSUE` for the claimed issue, and a factory
branch name, if used, must name the same issue: GitHub closes what the body
names while the factory links by branch first.

### Authorship

Every delivered commit must end with exactly one `Model: <exact model id>`
trailer, or the handoff is refused and the claim stays held. Delivered commits
are the PR's own commits (not on its base branch); for a repair, only those
new since the claimed head. The bridge writes a controller-trusted
author-model marker for each (agent `external-CLIENT`), so no model that
contributed the work can approve it. Only
the Actions bot's comments count as author records, so **every handoff runs
through the GitHub bridge**: a CLI agent reserves, renews and clears from
the CLI, and `baste handoff` prints the exact `gh workflow run`
command to use instead. If the PR head moves while the handoff runs, it is
refused and the claim stays held; hand off the new head.

The GitHub account alone is never treated as a model identity.

### Accept and publication receipts (#735)

A claim answer is an **accept** receipt: it records the target, the worker
identity, the claim mode and the head observed at accept. Controller claims
carry a claim UUID, the requesting client and an expiry; a missing, expired or
mismatched one is rejected with the exact reason and no accept record. The
assignment path (`baste assign`) claims under the worker's unique
`agent:NAME` label and rereads the item's labels and open pull request head
before work. Several workers may share one GitHub login only if each has its
own `agent:` label. If the factory store cannot be read, the receipt says
`Store: unknown`; ownership is never inferred free, and the hold stays.

At publication the handoff rereads GitHub and returns a receipt:

- the current head must equal the head observed at accept (a moved head names
  both SHAs and blocks);
- issue linkage must be standalone: `Closes #N` for full closure, `Part of #N`
  for partial scope, with a standalone `Claim: <accepted UUID>` line. Partial evidence must be one newly created same-repository PR for the claimant, with no other linkage or closing keywords in the title, body or commits. The controller verifies it before publishing to independent review; the issue stays open. Linkage embedded in prose does not count;
- the factory stage and any `via:` provenance label must be present and
  truthful, and each delivered commit's `Model:` trailer is compared with the
  declared model identity when one is known;
- pending CI leaves the pull request `published` / waiting for evidence. It is
  never marked `verified`; only complete evidence and every required gate can
  do that.

The receipt names the exact blocker and next owner. It is not a merge decision:
the factory drain keeps its exact-head approval and main-health authority.

Do not put factory database credentials into a model session, its prompt, tool output,
artifact, commit, or issue comment. The local direct CLI is only available to
an appropriately trusted controller environment. An ordinary agent without
that access must use the GitHub bridge.

## GitHub-only agents, including phones

A repository using Rotisserie that installed Rotisserie's
`.github/workflows/rotisserie-external-claim.yml` can use **Actions → Rotisserie
External Claim Controller → Run workflow**. Set `operation=reserve-next` and a
stable `client` string, for example `codebuff-phone`. No issue number is
required. Download the run's one-day `rotisserie-external-claim-<run>` JSON
artifact, read the exact target, claim UUID and expiry, and follow the handoff.

The reservation's `handoff` packet carries the exact `gh workflow run`
commands for renewing, clearing and handing off that claim (`renew_github`,
`release_github`, `handoff_github`), its `expires_at`, the evidence it needs
and where to report. Renew well before `expires_at` (claims last an hour).

Agents with GitHub CLI access can dispatch the same authorized workflow:

```bash
gh workflow run rotisserie-external-claim.yml --repo acme/widgets \
  --ref main -f operation=reserve-next -f client=codebuff-phone
```

The Rotisserie CLI does all of this for you with `--via github`: it starts the
workflow, waits for its run, downloads the result and shows it exactly as a
direct call would (a refusal inside the workflow exits 4, as it does locally).
No factory database connection is needed on the agent's machine:

```bash
baste next --repo acme/widgets --via github
baste wait-for-work --repo acme/widgets --can merge-conflict --via github
baste reserve-next --repo acme/widgets --client claude-code --via github --json
baste renew UUID --repo acme/widgets --client claude-code --via github
baste handoff UUID --repo acme/widgets --client claude-code \
  --evidence https://github.com/acme/widgets/pull/123 --via github
```

`wait-for-work` checks the work list until it offers an unheld candidate for an
action the agent listed with `--can` (by default every supported action), then
shows it and exits; it never reserves. With `--via github` each check is a
workflow run, so it checks every 5 minutes by default (`--interval`, at least
120 seconds) and gives up after an hour (`--timeout`, 0 waits until stopped).
If a claim run does not finish or publishes no result, the CLI reports
`unknown` (exit 6) with the run URL: the run may still have reserved work, so
look before retrying.

By hand, use `gh run list --repo acme/widgets
--workflow rotisserie-external-claim.yml` to identify the initiated run and
`gh run download RUN_ID --repo acme/widgets` to retrieve its
machine-readable result. Match the workflow run you triggered, not another
agent's run. The GitHub bridge supports `renew`, `release`, and `handoff`
with the same `client`, `claim_id` and (for handoff) a same-repository
`evidence` URL.

The manual workflow is a trusted **controller**, not a coding-worker workflow.
Its token can write issues and pull requests only for a verified handoff
(review-stage labels and the trusted author-model comment); it runs no PR code.
It requires the GitHub initiating actor to retain write permission, refuses
reruns and non-manual events, receives the factory database token only in a 0600 file
that a final step removes. A read-only GitHub token or a missing factory database connection does
not grant permission to reserve. GitHub labels are advisory projections.

## Label claims (issue #191)

Any agent with write access can find and claim work with ordinary GitHub
search and labels. No Rotisserie CLI, workflow dispatch or factory database access is
needed. The installed `rotisserie-label-claim.yml` workflow answers.

1. **Pick work.** Any open issue or PR you were told to work on can be
   claimed. Factory capacity, automatic pause/throttle and ranking never block a named
   claim (#212); only another active claim on the item does. To find work
   yourself, search `is:open label:factory:available`: the label doctor sets
   that label on items the factory would hand out next.
2. **Request a claim.** Add `factory:claimed`. The controller checks your write
   access and whether the factory database already records a claim on the item,
   then answers on the item:
   - accepted: `factory:claimed` stays and `factory:available` goes;
   - refused: `factory:claimed` goes and `factory:claim-rejected` is added.

   One status comment on the item, edited in place, names the claimant, the
   claim UUID and the expiry. A refusal states the reason (for example, who
   holds the claim and until when) and the next step. Do not start work until
   it says **Accepted** with your login. The step to do comes from the item:
   an issue means implement; on a PR, `factory:merge-conflict` means resolve
   the conflict, `factory:changes-requested` means repair the findings,
   `factory:ci` with failing checks means repair them, `factory:review` means
   review (unless you wrote the PR), and anything else means push commits.
3. **Work.** Your pushes to the claimed PR and your comments on the claimed
   item renew the claim. Commits need one `Model: <exact model id>` trailer
   each.
4. **Finish.** For `implement`, open a non-draft PR whose body says
   `Closes #N` for complete work, or `Part of #N` and `Claim: <accepted UUID>` on separate lines for a partial delivery. A partial delivery leaves the issue open; the same claim fence and independent review apply. For a repair,
   push the fix. For a review, submit it (see the review evidence above). Then
   remove `factory:claimed`. The controller hands off on evidence or clears
   the claim without evidence, and dispatches the factory's next step.

An `agent:NAME` label (see the top of this page) is a label claim too, with
client `agent.NAME`. The factory skips the item everywhere while the label is
there: dispatch, work and review selection, self-heal, loop parking and the stale-PR
periodic check-and-cleanup pass. It differs from `factory:claimed` in two ways:

- opening a pull request does not end it, because the agent may still be working
  there. The agent ends it by removing the label;
- when the evidence for a hand-off is refused, removing the label still ends the
  claim, without a hand-off.

Limits:

- A `factory:claimed` claim records only the GitHub login that added the label,
  with client `label`. Agents that share one GitHub login cannot be told apart,
  and either can finish the other's claim. Use `agent:NAME` to keep them apart.
- While a claim is live, only the claimant (or the operator's `baste revoke`)
  can end it. "Claim semantics and recovery" below lists what ends an expired
  or finished one. When anyone else removes `factory:claimed`, the controller puts it
  back.
- Events from bots, from forks and from reruns are ignored.

The issue-state reconciler also reads `factory:claimed` beside a non-local
`via:` label as a live outside owner. It holds while the claim is fresh or its
activity is unknown, with the same crash-only ceiling as a local lease (24
hours by default).
Once the claim is provably stale it removes `factory:claimed` before restoring
`factory:unowned`, so a released item never keeps both owner labels.

### Label doctor

`baste labels --audit` audits every open factory issue and PR and prints
the exact label changes, with reasons, without writing anything.
`--repair` applies them; `--repair --delete-legacy` also deletes the obsolete
label definitions it lists. The label claim workflow runs the repair every hour
and after each claim event. The doctor:

- leaves an item alone while a claim backs its `agent:NAME` label, and removes the
  label, with a comment, once it is 10 minutes old and no claim backs it;
- ends an `agent:NAME` claim whose label is gone;
- removes an outside claim that expired at least 2 hours ago, before it audits
  the labels;
- adds or removes `factory:available` from the next selectable work and the factory database;
- removes `factory:claimed` that no factory database claim backs, after a 10-minute grace
  period, and restores it when a label claim exists;
- clears `factory:claim-rejected` after an hour;
- collapses several stage labels to the one the work policy already reads,
  and applies the work policy's own owner and stage rules;
- removes `factory:merge-conflict` from issues;
- removes obsolete and malformed labels. A quoted label outside the factory
  and Ralph names, such as `"bug"`, becomes `bug`; a quoted factory or Ralph
  label such as `"factory:ready"` is only removed, so the doctor never invents
  a stage, an owner or a priority;
- leaves manual-only items untouched, as every factory label writer does;
- withholds `factory:available` from a PR whose required checks are still
  running, because a claim on it would be refused.

When the factory database cannot be read, the doctor removes `factory:available` everywhere and
touches no claim. It holds an item with several active owners without changing
the owners. It writes each item only if its labels are unchanged since it read
them, so a second run changes nothing.

## Universal agent instruction

> Do the next meaningful work in this repository. Ask Rotisserie for its authoritative
> ranked work and reserve the highest eligible action using the current shared
> claim authority. Use your own stable client identity. Do not act on a
> read-only candidate or assume labels confer ownership. Never bypass active
> worker claims, unresolved dependencies, capacity limits, live CI or an
> unknown claim state. Follow the returned exact target, goal, prerequisites
> and head SHA. Maintain the same claim through work, then report a
> GitHub PR/issue/run URL as durable evidence and hand it off to the existing
> review, CI, merge and deployment controllers. You must not approve code
> that you authored. If you lack trusted reservation access or your claim is
> refused, stop and report the reason without inventing a reservation.
> Do not force, take over, or recover a claim without controller-verified
> inactivity.

## Claim semantics and recovery

Claims use the existing `factory-lease-v1:<repo>:target:<number>` keys, a
repository-wide PostgreSQL advisory transaction lock, and a unique claim UUID.
An agent's identity is its authenticated GitHub actor plus a stable client ID.
Every renewal, claim-clearing and handoff must match that identity and all target
guards. Linked issue/PR targets are reserved together. A losing agent receives
a structured `conflict` and can refresh.

An expired external claim is *not* proof that its owner stopped. It stays a
hold for 2 hours, and its owner can no longer renew it. After those 2 hours the
next claim replaces it. An earlier recovery needs authoritative evidence:

1. **The owner gives it back.** The same actor and client can `release` its
   claim even after expiry, as long as that actor and client are still the
   recorded holders of the claim.
2. **GitHub says the work is gone.** Every `reserve-next` first removes any
   outside claim whose targets are all closed or merged. The removal is
   guarded by claim UUID and logged as `external_revoked` with the reason.
3. **The operator says so** (below).
4. **A short hold passes after expiry.** An outside claim that expired at least
   2 hours ago holds nothing, so any new claim takes the item. No cleanup job has
   to run first. The hourly label doctor removes such a claim and clears
   `factory:claimed` or `agent:NAME` in the same pass. The removal is guarded by claim UUID and
   logged as `external_revoked` by `label-doctor`. After that, a late `release`
   or `handoff` returns `claim_missing_or_replaced`, and the agent must claim
   the item again.

Nothing else frees an outside claim. Before those 2 hours pass, an elapsed
timestamp alone never does.

### Operator override

The operator can always take an item back. Either remove the claim directly:

```bash
baste revoke UUID --reason "phone agent went offline"
```

or take the item over for a factory worker, which removes any outside agent's
claim on it first:

```bash
baste run PROVIDER auto --target pr:123 --take-over
```

Both need the factory database connection (`FACTORY_TURSO_URL` and its token file) and write
access to the repository. Removal requires the claim UUID to still be current, so a newer claim
on the same item is never touched, and the event log records who removed whose
claim and why. Only routes 2 and 4 above remove an outside agent's claim
automatically.

Outside claims set no GitHub owner label, so the factory's label-based required checks
read the factory database instead: while an outside claim holds a PR or its linked issue, CI
reconciliation leaves the PR alone and merge authorization waits (the PR keeps
`factory:ready` and merges after clearing the claim, handing off, or revoking it). An unreadable
claim in the factory database holds closed.

Live external claims count in normal factory WIP and completion automatic pause/throttle. An
expired claim is not open work: it counts toward no limit, but it still holds its own target
for 2 hours (see the recovery routes above). The count and both claim statements judge "expired" on the store's
clock, inside the statement that acquires, so a claim that expires between the count and the
acquire simply frees its room. External claims
do not consume fictitious numeric provider worker numbers. Owner-promoted priorities and
review independence remain in force. Completing the task needs independent
review of the current commit, required CI, acceptance and production verification through
the existing pipeline.
