# Observed model attempt timings

The trusted reliability export adds an `attempt_timings` array to the existing
`factory-stats.json` snapshot, without changing terminal-worker reliability
counts. It is published on the existing cadence. The public projection contains
only aggregates; it does not include event IDs, run IDs, or failure logs.

Each row groups observed attempts by window (24h or 7d), provider (`source`),
model, and stage. The stage comes from the trusted terminal event for the same
run and worker in the same repository; a missing or unrecognized stage is
`null`. Counts represent individual model attempts, including provider
switches, rather than a count of worker runs or delivered changes.

`timed_attempts` counts attempts with valid non-negative elapsed milliseconds;
`unknown_duration_attempts` is the remainder. `mean_duration_ms` excludes
unknown durations and is `null` when there are no timed samples. Missing groups
do not imply measured zero. This is observed attempt duration, not delivery
time, an estimate, or a recommendation to select a model.
