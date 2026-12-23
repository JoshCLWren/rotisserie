# Hosted control room: single-run status

Rotisserie owns the contract for the result of its operator workflows. The
consumer owns product API routes, and the current OAuth broker remains the
authority for administrator sessions. This extraction does not move OAuth,
browser routing, dispatch, or any storage.

## Replacement contract

Mount `rotisserie.hosted_runs.create_run_app` at the configured control API
prefix in staging. Within that prefix, it serves `GET /runs/{run_id}` and its
CORS preflight. It uses one fixed GitHub repository and dashboard Origin.

The host must supply a trusted `VerifySession(repository, bearer)` adapter.
It must validate the signed-in identity, expiry, and current administrator
authorization for that repository. Do not trust identity headers from the
request.

Connect that adapter to the existing trusted session authority until
a separate OAuth and session replacement has proof. Deny GitHub reads if the
authority is absent, denies access, or is unavailable. Use a separate
repository-scoped Actions **read-only** credential. Never use an operator
session or dispatch token for this read.

| Existing behavior | Rotisserie run handler |
| --- | --- |
| Hosted page requests `/runs/{run_id}` with dashboard bearer and Origin | Same relative path, exact Origin and a verified administrator decision. Responses are not cacheable. |
| Only Rotisserie operator workflows for read and write operations are visible | Match the exact operator workflow path, requested ID and configured GitHub repository. A mismatch or absent run returns 404. |
| Browser consumes `run_id`, `run_url`, `status`, `conclusion`, and `result` | Keep the same field names and null behavior for unfinished runs or absent or expired artifacts. Construct the run URL from the configured repo. |
| Result is the workflow's JSON envelope | Load the exact run-named artifact only after completion. Keep the envelope unchanged for the browser's request-ID check. |
| GitHub auth, rate limit or upstream failures must not sign out the browser | Those failures return 503. Only the Origin and session check for the dashboard returns 401 or 403. |

The body of a REST control response from GitHub must not exceed 256 KiB.
The artifact must not exceed 1 MiB before the handler parses it. The inflated
single file also must not exceed 1 MiB.

Check the artifact redirect against
the allowlist of GitHub storage hosts. Send neither credential to that host.
Do not follow a second redirect. Ambiguous or malformed replies and non-JSON
results fail closed. No GitHub write method is available.

## Evidence and cutover

The served source at Comic Pile
[`b3d312147002ee5d1e29e95973cace1527766768`](https://github.com/JoshCLWren/comic-pile/tree/b3d312147002ee5d1e29e95973cace1527766768)
is `native/roll-service/src/factory_github_runs.rs`. The Origin and session
authority are in `factory_github_oauth.rs`. Rotisserie's
`factory/scripts/hosted/session.js` owns the browser call.
`live.js` checks the returned request ID. The two reusable operator workflows
publish `rotisserie-operator-${{ github.run_id }}` from `hosted_operator.py`.

This staged handler does not require the independent hosted-dispatch PR
[#647](https://github.com/JoshCLWren/rotisserie/pull/647) to merge or deploy.
Unit regression cases mount this WSGI handler with a simulated session verifier
and transport. They do not prove a signed-in deployment.

Before you switch only the run-status path:

1. Prove accepted-session, expired-session and non-admin behavior with the real authority.
2. Compare results and request IDs against the existing route for runs in the `pending`, `completed` and expired cases.
3. Confirm the read-only credential and egress limits.
4. Demonstrate a rollback to the existing handler.

Keep the consumer callback, session, dispatch and old run status mounted
until each replacement has its respective proof of replacement and rollback.
