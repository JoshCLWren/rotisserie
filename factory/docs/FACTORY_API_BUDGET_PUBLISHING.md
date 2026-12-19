# Factory API budget publication

This is a trusted workflow in a repository using Rotisserie, not a Rotisserie background controller.
Rotisserie supplies tested, portable aggregation and sanitization code.

## Data flow

1. That repository's `factory-api-quota-observation.yml` queries `GET /rate_limit` using **that job's** `GITHUB_TOKEN` at minute 17 each hour and writes a private two-day Actions artifact named `factory-api-quota`. It does not measure operator `gh` credentials, PAT activity, or each worker App independently.
2. That repository's `publish-factory-api-budgets.yml` runs **when a successful `Factory API Quota Observation` workflow completes on `main`**, or by manual dispatch after explicitly enabled. It does not run on a separate clock, so the publisher sees the finalized observation artifact rather than racing the observer. It checks out a pinned Rotisserie commit with the existing private `ROTISSERIE_DEPLOY_KEY`.
3. The publisher uses a **source-only** short-lived App installation token to read that repository's Actions artifacts, and a distinct **destination-only** token to update `JoshCLWren.github.io/factory-health/data.json`. <!-- docs-path-check: ignore -->
4. The script downloads at most 26 recent observations, calculates 24-hour minimum remaining REST/GraphQL/search budgets, counts observed transitions to REST exhaustion, and refuses to publish when data is missing, invalid, or over two hours old.
5. The static GitHub Pages frontend and the 5:30 AM daily report read only the sanitized public JSON. Neither polls the installation API.

## Provider allowance (OpenCode Go and Zen)

The same hourly artifact carries `provider_go_usage`: the account meters
(`rolling`, `weekly`, `monthly`, each with `status`, `percent` and `resets_at`),
an overall `status` of `ok`, `rate-limited`, `missing`, `expired` or `error`, the
reason in `detail`, and a note that zero-price models without a published paid
allowance (for example muse-ember-1.1-free, subq-savant-1.4-free) sit outside
the paid allowance. A missing, expired or unreachable
key is recorded, never fatal, so the GitHub quota part still publishes. The
provider section stays private: the publisher's allowlist covers the GitHub
buckets only.

`factory_provider_budget.py` is the one implementation and the scheduler's query
tool:

```bash
factory_provider_budget.py --model opencode-go/deepseek-v4.1-flash --json
factory_provider_budget.py --all
```

Exit codes: `0` at least one selected model is usable (or nothing was selected),
`2` every selected model is blocked by the account meters, `3` the credential is
missing or expired, `4` an endpoint or parse error prevented an answer. The JSON
payload is `schema_version`, `generated_at`, `plan`, `meters`, `models[]`,
`notes`.

Dispatch consults the same short-TTL cache (`--max-age`, default 60 seconds)
before offering a model. The class comes from the lane's catalog data, never
the model name:

| Provider | Published price | `go.monthly_usage` | Class | Skipped when a meter is rate-limited? |
| --- | --- | --- | --- | --- |
| `opencode` (Zen) | any | — | `zen` | never |
| other providers | any | — | `other` | never |
| `opencode-go` | non-zero | any | `paid-go` | yes |
| `opencode-go` | zero | absent or null | `free` | never |
| `opencode-go` | zero | positive | `paid-go` | yes |
| `opencode-go` | missing/non-numeric | — | `unknown` | never (fails open) |

A caller without catalog data classifies nothing and therefore skips nothing.
Unavailable budget data (missing or expired key, transport or parse failure, an
unexpected error) also fails open instead of stalling dispatch.
`FACTORY_PROVIDER_BUDGET=off` disables the consult. The OpenCode factory lane
currently offers only zero-price models, so no candidate is paid today; the
filter applies as soon as a paid Go model enters the lane catalog.

Authoritative: the account meters, the published per-model `go.monthly_usage`,
and the `class` derived from the published price plus that allowance. Unknown,
and reported instead of guessed: per-model consumption (no endpoint), the
subscription plan (assumed from `--plan`), Zen consumption (pay-as-you-go, no
documented meter), and free-model caps.

## Provisioning (must be done by a GitHub account administrator)

Create a dedicated GitHub App that is installed on **both** `OWNER/REPO` and the Pages repository (`OWNER/OWNER.github.io`). Grant repository **Actions: Read** and **Contents: Read and write** at the App level. The workflow requests only Actions read on the repository using Rotisserie and Contents write on the public site in **separate, repository-scoped tokens**. Do not reuse a factory worker App key or a personal access token.

In **that repository's Actions secrets** configure:
- `FACTORY_OBSERVABILITY_APP_ID`: the dedicated App's numeric ID.
- `FACTORY_OBSERVABILITY_APP_PRIVATE_KEY`: that App's private key. Never paste the key in an issue, a job log, or the Pages repository.
- `OPENCODE_API_KEY` (optional): a Go or Zen key. Without it the provider section reports `missing` and the observation still succeeds.

Confirm the existing `ROTISSERIE_DEPLOY_KEY` can read private Rotisserie. In **that repository's Actions variables**, set `FACTORY_OBSERVABILITY_ENABLED=true` only after the App is installed and the required secrets exist.

Before enabling, verify that a successful `Factory API Quota Observation` workflow has produced a private `factory-api-quota` artifact. After enabling, wait for the next successful observation (or trigger one manually) and inspect the resulting `Publish Factory API Budgets` run and confirm the public JSON has `schema_version: 1`, fresh `published_at`, accurate `installations[].observed_at`, and no secrets/private repository metadata.

## Failure and rollback

- Missing App credentials: publisher job does not run until enabled; if enabled while unconfigured it fails rather than falling back to a personal token.
- Missing/stale source observations or malformed archives: publication fails closed, leaving the old public JSON unchanged.
- HTTP 403/429: do not retry aggressively or substitute user credentials; examine installation quota reset and worker attribution separately.
- To stop publishing immediately, set `FACTORY_OBSERVABILITY_ENABLED=false` in that repository's Actions variables. No secret needs to be placed in the public Pages repo.

**Limitations:** the API's `/rate_limit` response gives remaining budget, not endpoint-level top consumers. Only observed exhaustion transitions are counted. GitHub Actions billing usage remains unavailable. OpenCode Go account meters are observed hourly; per-model consumption, Zen consumption and free-promo caps are still unknown. Treat absent measurements as unavailable, not healthy.
