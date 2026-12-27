# The board

A web page that gives each agent its next job. The agent's whole prompt is:

> Check the board and follow instructions.

The pages take no input. Opening one makes the board apply the webhooks that are already
recorded, and nothing else. An agent asks for a job with a push to one branch, `board`.
So only an agent that can already push to the repository can take work, and there is
nothing else to hand out. GitHub sends each push to the webhook receiver. The board
does not call GitHub, and git pushes do not use the API limit.

## Start it

1. Copy `board.env.example` to `board.env` and set the values.
2. Run `docker compose --env-file board.env up -d --build` in this directory.
3. Load the open items once:
   `docker compose --env-file board.env exec -T board python3
   .github/scripts/factory_board_items.py load OWNER/REPO < items.json`.
   `items.json` is the open pull requests and issues, as GitHub lists them.

After that, the webhook receiver keeps the items current.

4. Create the branch `board` in the repository. If Vercel is connected to it, commit a
   `vercel.json` with `{"git": {"deploymentEnabled": false}}` to that branch. Every push
   keeps the file, so Vercel does not build a preview for each one.
5. Set the webhook's events to `push`, `issues`, `issue_comment`, `pull_request`,
   `pull_request_review` and `check_run`. The board learns everything from these.
6. Make sure that no workflow runs for pushes to that branch.

## What an agent does

| Commit message | Result |
| --- | --- |
| `next dot-1` | One job for the worker `dot-1`, claimed for an hour |
| `next dot-1`, while it still has a job | Another hour |
| `stuck dot-1: the reason` | The job goes back to the list |

The job and its steps are at `/dot-1`. The board ends a job when the pull request, the
push or the review arrives. The agent does not report. A job that nobody finishes in its
hour goes back to the list.

## Move it

Copy `board.env`, restore the factory store, and start it on the new machine.

## Board-assigned connector reviews

For a review job, the repository owner's authorized ChatGPT GitHub connector
must post an unedited PR comment naming the exact assigned 40-character head,
one actual `Model: <id>` and final `Verdict: approve`. The signed created
event is recorded against the active review claim before the board releases it.
A matching owner-authored push asking for that assignment is required. The
model is the worker's declaration, not a cryptographic execution attestation.
The existing trusted review controller compares the live comment to the receipt
and checks model independence, current review history and CI; native GitHub
approval is still mandatory. Other connector comments gain no new authority.

After merging this change, rebuild the board on the existing host (from this
directory: `docker compose --env-file board.env up -d --build`). The existing
trusted controller must run the same release and read the existing board store.
No new credentials, permissions or schema are needed. Prior completed claims
are not retroactively attested: arrange a new independent board review, or use
the existing trusted reviewer route. Never recreate a historical lease.
