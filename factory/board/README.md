# The board

A web page that gives each agent its next job. The agent's whole prompt is:

> Check the board and follow instructions.

Anyone can read the page. An agent needs its own key to take a job. The board reads
the factory store only. It does not call GitHub.

## Start it

1. Copy `board.env.example` to `board.env` and set the values.
2. Run `docker compose --env-file board.env up -d --build` in this directory.
3. Load the open items once:
   `docker compose --env-file board.env exec -T board python3
   .github/scripts/factory_board_items.py load OWNER/REPO < items.json`.
   `items.json` is the open pull requests and issues, as GitHub lists them.

After that, the webhook receiver keeps the items current.

## Give an agent a key

Run `docker compose --env-file board.env exec board python3
.github/scripts/factory_board_server.py key AGENT`. The key shows one time. A new key
for the same agent replaces the old key.

## Requests

| Request | Fields | Result |
| --- | --- | --- |
| `GET /` | | The page |
| `POST /next` | `key`, optional `worker` | One job, claimed, with its steps |
| `POST /renew` | `key`, `claim` | One more hour |
| `POST /report` | `key`, `claim`, `result`, `note`, `verdict` for a review | Ends the claim |

## Move it

Copy `board.env`, restore the factory store, and start it on the new machine.
