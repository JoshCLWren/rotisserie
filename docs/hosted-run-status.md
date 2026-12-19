# Hosted control room: single-run status

Rotisserie owns the contract for the result of its operator workflows. The
consumer owns product API routes, and the current OAuth broker remains the
authority for administrator sessions. This extraction does not move OAuth,
browser routing, dispatch, or any storage.

## Replacement contract

Mount `rotisserie.hosted_runs.create_run_app` at the configured control API
prefix in staging. Within that prefix, it serves `GET /runs/{run_id}` and its
CORS preflight, using one fixed GitHub repository and dashboard Origin. The
host must supply a trusted `VerifySession(repository, bearer)` adapter; it
must validate signed-in identity, expiry, and current administrator
authorization for that repository, not trust incoming identity headers.
Wire that adapter to the existing trusted session authority until a separate
OAuth/session replacement is proven. Missing, denied, or unavailable
authority does not authorize a GitHub read. Use a separate repository-scoped
Actions **read-only** credential, never an operator session or dispatch token.

| Existing behavior | Rotisserie run handler |
| --- | --- |
| Hosted page requests `/runs/{run_id}` with dashboard bearer and Origin | Same relative path, exact Origin and a verified administrator decision; responses are not cacheable |
| Only the read/write Rotisserie operator workflows are visible | Match exact operator workflow path, requested ID and configured GitHub repository; mismatch or absent run is 404 |
| Browser consumes `run_id`, `run_url`, `status`, `conclusion`, and `result` | Same field names and null behavior for unfinished runs or absent/expired artifacts; run URL is constructed from the configured repo |
| Result is the workflow's JSON envelope | Load the exact run-named artifact only after completion; keep the envelope unchanged for the browser's request-ID check |
| GitHub auth/rate/upstream failures must not sign out the browser | Those failures return 503; only the dashboard origin/session check issues 401 or 403 |

GitHub REST control bodies are capped at 256 KiB; artifacts are capped at
1 MiB before parsing and for the inflated single file. The artifact redirect
is checked against the GitHub storage host allowlist, never receives either
credential, and cannot redirect again. Ambiguous/malformed replies and
non-JSON results fail closed. No GitHub write method is available.

## Evidence and cutover

The served source at Comic Pile
[`b3d312147002ee5d1e29e95973cace1527766768`](https://github.com/JoshCLWren/comic-pile/tree/b3d312147002ee5d1e29e95973cace1527766768)
is `native/roll-service/src/factory_github_runs.rs`; origin and session
authority are in `factory_github_oauth.rs`. Rotisserie's
`factory/scripts/hosted/session.js` owns the browser call and `live.js` checks
the returned request ID. The two reusable operator workflows publish
`rotisserie-operator-${{ github.run_id }}` from `hosted_operator.py`.

This staged handler does not require the independent hosted-dispatch PR
[#647](https://github.com/JoshCLWren/rotisserie/pull/647) to merge or deploy.
Unit regression cases mount this WSGI handler with a simulated session verifier
and transport; they are not signed-in deployment evidence. Before switching
only the run-status path, prove accepted-session, expired-session and
non-admin behavior with the real authority, compare pending/completed/expired
results and request IDs against the existing route, confirm the read-only
credential and egress limits, and demonstrate rollback to the existing
handler. Leave the consumer callback, session, dispatch and old run status
mounted until their respective replacement/rollback evidence exists.
