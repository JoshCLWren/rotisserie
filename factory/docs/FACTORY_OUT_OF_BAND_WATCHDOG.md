# Factory out-of-band timer

The factory has one actuator family: GitHub Actions. Worker sessions start from
`fixed-model-factory-dispatch.yml`, and the roster chain triggers itself with
`gh workflow run`. When GitHub's dispatch API or scheduler degrades, both paths
stop together and the factory goes dark even though the repository using Rotisserie is
healthy.

A zero-work tick does not kill the fast chain: a trustworthy empty-backlog tick
still queues a bounded successor so newly-arriving work is picked up before the
hourly watchdog. On updated adopters, a pass that queues a successor starts a
budget of twelve timer wakes. Each wake consumes one tick regardless of work
found. Quota deferrals and rescue retries carry the same remaining budget. At
zero, the hourly watchdog and independent completion wakes remain available.
Reinstall both dispatcher and successor callers together to enable the budget;
old callers retain their prior empty-tick behavior.

The out-of-band timer is a workstation timer that does not depend on GitHub's scheduler:

- `factory/scripts/factory_watchdog.py` reads the factory heartbeat from the
  repository using Rotisserie's Actions API.
- With `--local-health`, it first checks every local factory systemd user unit
  and the store schema status (`factory_local_health.py`), so a broken local
  interpreter, failed timer unit, or drifted schema is reported as
  `LOCAL_UNHEALTHY` instead of failing silently. `run-factory-watchdog.sh` is
  the shell launcher installed by the timer; it verifies the tool Python and
  failed units even if Python cannot start.
- If `baste pause` recorded a pause in the factory store, it exits without
  starting anything, here or on GitHub.
- If a factory run is already being worked on, or one succeeded within the staleness window
  (35 minutes by default), it exits without changing anything.
- If the heartbeat is stale, it retries a roster dispatch with exponential
  automatic pause for a bounded budget.
- After a dispatch is accepted, it waits for a `Fixed Model Factory Dispatcher`
  run to appear and treats `startup_failure` as a failed recovery, because an
  accepted dispatch is not proof that the run started.
- If dispatch keeps failing and local-lane mode is enabled, it starts exactly
  one bounded local OpenCode session that follows
  `factory/docs/factory-local-lane.md`.

A `flock` guard makes overlapping timer runs harmless, and the local lane stops
after one issue.

## Install

Run the installer from a Rotisserie checkout, passing the checkout of the repository using Rotisserie:

```bash
# heartbeat detection + dispatch retries only
factory/scripts/install-factory-watchdog.sh /path/to/adopter

# also start one local OpenCode session when GitHub dispatch stays unavailable
factory/scripts/install-factory-watchdog.sh --enable-local-lane /path/to/adopter

# remove the timer
factory/scripts/install-factory-watchdog.sh --disable
```

The installer writes `rotisserie-factory-watchdog.service` and
`rotisserie-factory-watchdog.timer` into
`${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user`, runs `daemon-reload`, and
enables the timer. The timer fires five minutes after boot and then every ten
minutes. The service uses the uv-tool Python (`ROTISSERIE_PYTHON`) through
`factory/scripts/run-factory-watchdog.sh`, runs with the checkout of the
repository using Rotisserie as its working directory, and derives `owner/repo`
from that checkout's `origin` remote.

## Manual use

```bash
# classify the heartbeat only (run from the adopter checkout)
python3 factory/scripts/factory_watchdog.py

# show what recovery would do without changing anything
python3 factory/scripts/factory_watchdog.py --dry-run

# one recovery pass that may start a local session
python3 factory/scripts/factory_watchdog.py --local-lane
```

Useful flags: `--repo`, `--stale-minutes`, `--retry-seconds`, `--local-model`,
`--local-timeout-seconds`, `--local-health`, and `--workdir`.

## Safety boundaries

- The timer never claims work itself. The local lane follows the normal
  local factory protocol: atomic label claim with `factory:local` and
  `via:local/<model>`, a private worktree, targeted gates, review of the current commit,
  and a merge that waits for the required checks. Remote workers ignore `factory:local` work.
- The local lane runs in an archived OpenCode session with `--auto`; it is
  bounded by `--local-timeout-seconds` and stops after one issue.
- The timer is idle in normal operation: any factory run already being worked on counts as a
  healthy heartbeat.
- Exit codes: `0` healthy or recovered, `2` heartbeat/repository undetectable,
  `3` dispatch failed without local lane, `4` local lane returned non-zero.

## Triggering-run dispatch retries

Every factory triggering run treats `gh workflow run` as an advisory dispatch:

- A transient failure (HTTP 5xx, timeout, network error) retries with bounded
  exponential automatic pause. The shared helper is
  `factory/.github/scripts/factory-wake-dispatch.sh`; the credential-minimal
  signal jobs that cannot install the runtime keep the same classifier inline.
- HTTP 422/404 (unknown workflow or missing `workflow_dispatch`) and bad
  credentials are reported once and never retried.
- A transient failure that exhausts the budget leaves an otherwise successful
  worker/entry session green but records a warning and a step-summary handoff
  for the roster successor or hourly timer, so the heartbeat never looks
  successful.
- `fixed-model-factory-dispatch.yml` retries without sleeping while it holds a
  per-lane dispatch concurrency group.

## What this does not replace

This is a recovery net, not a second factory. The durable fixes stay in the
triggering steps themselves: retry transient dispatch failures and record a triggering-run
handoff instead of failing the whole entry. The timer exists so a platform
outage does not strand a repository using Rotisserie until the next scheduled tick.
