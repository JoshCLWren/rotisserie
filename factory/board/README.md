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
