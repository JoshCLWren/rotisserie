# ADR 0002: The hosted operator dispatch boundary belongs to Rotisserie

Status: proposed; no production route or credential has moved.

## Decision

The hosted dashboard is a consumer of a factory API, not a client of a comic
catalog. Rotisserie owns the portable command vocabulary, mapping to operator
workflows, execution, and response contract. An adopter owns its repository,
deployments, trusted origins, GitHub App/OAuth registration, choice of operators,
and which writes it grants. Product accounts, sessions, and databases must not
become inputs to factory policy.

The first deployable component is `rotisserie.hosted_dispatch:application`,
a WSGI adapter for **one** configured repository. It is not an OAuth issuer, a
general GitHub proxy, or a second command executor. Do not expose the local
`baste web` listener as a replacement: its trust boundary is loopback.

| Hosted path, relative to the configured API prefix | Authority at this stage |
| --- | --- |
| `GET /start`, `GET /callback` | Existing scoped OAuth broker. Keep its registered callback, PKCE, nonce cookie and server-side code exchange. |
| `GET /session` | Existing broker authenticates the short-lived bearer and authorizes the immutable administrator ID. Remains the sole identity authority for this slice. |
| `POST /dispatch`, `OPTIONS /dispatch` | Rotisserie adapter can serve this path. It checks the exact Pages origin and calls the pinned session verifier for **every POST**, then validates the request with `control_contract`. |
| `GET /runs/{run_id}` | Existing broker until a replacement enforces repository, operator-workflow, and artifact bounds and the same error contract. An unrestricted GitHub run or artifact proxy is not equivalent. |
| Public dashboard reads | Existing sanitized Pages snapshots. Not authentication evidence, and not live write authorization. |

For dispatch, the adapter selects only the installed `rotisserie-operator-read.yml`
or `rotisserie-operator.yml` on `main`. GitHub receives the original JSON
command as the single `request` input. The trusted workflow still checks the
dispatch actor, validates the command, and enforces factory policy. A 202 means
**accepted**, not successful execution. An absent GitHub run ID stays absent;
never retry an accepted write to obtain a run ID. A reported run still uses the
existing status route and browser request-ID correlation.

## Configuration and controlled switch

Mount the WSGI application at the existing HTTPS API **prefix**, so its
`PATH_INFO` is `/dispatch`. Select that one route at the HTTPS ingress; all
other paths continue to the existing broker. The static page needs neither a
new credential nor a new origin. Use a production server with bounded request,
header and response times; do not trust client-supplied forwarding headers to
establish HTTPS. This package does not start or deploy a server.

Server-owned settings (never inject these into the page):

- `ROTISSERIE_DISPATCH_REPO`: fixed `owner/repo`, not read from request data.
- `ROTISSERIE_DASHBOARD_ORIGIN`: exact HTTPS Pages origin, not a wildcard.
- `ROTISSERIE_ADMIN_SESSION_URL`: fixed HTTPS `/session` endpoint for **this
  adopter**, behind the existing immutable-ID allowlist. Do not share an
  unrelated adopter's verifier. The session bearer is sent only here;
  redirects, malformed profiles, expired authorization and outages cannot dispatch.
- `ROTISSERIE_DISPATCH_TOKEN`: server-only Actions dispatch credential limited
  to this repository; its actor must already satisfy the operator workflow.
  Not a product JWT signing key, end-user OAuth token, or factory-store key.
- `ROTISSERIE_DISPATCH_WRITES`: comma-separated subset of canonical operation
  names, empty by default. For a cutover, mirror the adopter's **effective
  existing** write policy; never enable every operation merely because it
  exists in the Rotisserie release. Unknown entries fail closed.

Before changing traffic, pass the HTTP contract tests in CI, then verify a
signed-in disposable adopter against both paths: a live read with its matching
result, refusal for an unauthorized identity/origin, denial of a write not
enabled by the adopter, and one explicitly approved operator write with its
real result. Verify loss of the verifier or GitHub produces an error and does
not fall back to a second writer. Select one dispatcher at a time; do not
shadow a real mutation. Roll back the ingress route to the existing handler
without resubmitting in-flight work. Never remove a production route based on
source or fixture parity alone.
