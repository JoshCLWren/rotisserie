-- Rotisserie factory coordination state for SQLite and libSQL (Turso).
-- Standard SQLite 3.43 SQL only: STRICT tables, UPSERT, RETURNING, ->>.
-- Every time is INTEGER epoch seconds. Expiry compares against the database
-- clock, unixepoch(), never a runner clock. Every table has a typed repo
-- column, so one repository's rows (a test namespace) delete with one WHERE.
-- Hot properties are typed, indexed columns; detail holds cold JSON only.
-- GitHub remains authoritative for labels, reviews, checks and merges.

CREATE TABLE IF NOT EXISTS _schema_version (
    version INTEGER PRIMARY KEY,
    applied_at INTEGER NOT NULL
) STRICT;

-- The last schema upgrade attempt, so `baste schema` and doctor show it
-- without a search through run logs. One database-wide row, like
-- _schema_version; created is a JSON list, or NULL when it was not read.
CREATE TABLE IF NOT EXISTS _schema_upgrade (
    name TEXT PRIMARY KEY CHECK (name = 'last'),
    version INTEGER NOT NULL,
    result TEXT NOT NULL CHECK (result IN ('ok', 'failed')),
    error TEXT,
    created TEXT CHECK (created IS NULL OR json_valid(created)),
    source TEXT NOT NULL,
    workflow TEXT,
    run_id TEXT,
    at INTEGER NOT NULL
) STRICT;

-- Worker, target, slot and external claims. One row per held key; every row
-- of one claim shares claim_id, so release and renewal are fenced by it.
-- An expired external row still holds its target until an identity-fenced
-- release or an operator revoke.
CREATE TABLE IF NOT EXISTS factory_lease (
    lease_key TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('worker', 'target', 'slot', 'external')),
    number INTEGER,
    claim_id TEXT NOT NULL,
    worker TEXT,
    operation TEXT,
    external INTEGER NOT NULL DEFAULT 0 CHECK (external IN (0, 1)),
    wip INTEGER NOT NULL DEFAULT 0 CHECK (wip IN (0, 1)),
    source TEXT,
    slot TEXT,
    acquired_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    targets TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(targets)),
    detail TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(detail))
) STRICT;
CREATE INDEX IF NOT EXISTS idx_factory_lease_claim ON factory_lease (claim_id);
CREATE INDEX IF NOT EXISTS idx_factory_lease_repo_kind
    ON factory_lease (repo, kind, number, expires_at);

-- Provider capacity held by one claim; released with the claim.
CREATE TABLE IF NOT EXISTS factory_provider_reservation (
    claim_id TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    worker TEXT NOT NULL,
    source TEXT NOT NULL,
    expires_at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS idx_factory_provider_reservation_active
    ON factory_provider_reservation (repo, source, expires_at);

-- One active provider/model pair per claim. Trusted preparation selects and
-- reserves pairs before the model job starts; the model job never writes this
-- table. ``model = '*'`` is a source-wide reservation used only when the
-- trusted job has no usable catalog for that source.
CREATE TABLE IF NOT EXISTS factory_model_reservation (
    reservation_key TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    source TEXT NOT NULL,
    model TEXT NOT NULL,
    runtime_model TEXT NOT NULL DEFAULT '',
    claim_id TEXT NOT NULL,
    worker TEXT NOT NULL,
    acquired_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS idx_factory_model_reservation_claim
    ON factory_model_reservation (claim_id);
CREATE INDEX IF NOT EXISTS idx_factory_model_reservation_active
    ON factory_model_reservation (repo, source, expires_at);

-- Operator-set provider limits. No row means no limit beyond the checked-in
-- source budget; acquisition enforces both inside its write statement.
CREATE TABLE IF NOT EXISTS factory_provider_budget (
    repo TEXT NOT NULL,
    source TEXT NOT NULL,
    concurrency_limit INTEGER CHECK (concurrency_limit IS NULL OR concurrency_limit > 0),
    daily_limit INTEGER CHECK (daily_limit IS NULL OR daily_limit >= 0),
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (repo, source)
) STRICT;

-- Fibonacci backoffs (worker, source/model) and reset-timed capacity
-- cooldowns (provider account, credit pool). One row per key.
CREATE TABLE IF NOT EXISTS factory_backoff (
    backoff_key TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('worker', 'model', 'provider', 'pool')),
    source TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    worker TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT '',
    streak INTEGER NOT NULL DEFAULT 0,
    run_id INTEGER NOT NULL DEFAULT 0,
    next_retry_at INTEGER,
    expires_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(detail))
) STRICT;
CREATE INDEX IF NOT EXISTS idx_factory_backoff_repo_kind
    ON factory_backoff (repo, kind, expires_at);

-- Per-repository markers: the last manual model-health reset.
CREATE TABLE IF NOT EXISTS factory_repo_state (
    repo TEXT PRIMARY KEY,
    health_reset_at INTEGER
) STRICT;

CREATE TABLE IF NOT EXISTS factory_model_health (
    repo TEXT NOT NULL,
    source TEXT NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'unknown'
        CHECK (status IN ('unknown', 'healthy', 'cooling', 'unavailable', 'retired')),
    last_outcome TEXT,
    cooldown_until INTEGER,
    last_verified_at INTEGER,
    last_run_id INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (repo, source, model)
) STRICT;
-- Only blocking rows are indexed: dispatch reads them, never the healthy majority.
CREATE INDEX IF NOT EXISTS idx_factory_model_health_blocking
    ON factory_model_health (repo, cooldown_until)
    WHERE status IN ('retired', 'unavailable', 'cooling');

-- Exact-head PR stage retry not-before; a new head SHA is a new row.
CREATE TABLE IF NOT EXISTS factory_pr_stage_retry (
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    stage TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL,
    retry_after INTEGER,
    last_run_id INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (repo, pr_number, head_sha, stage)
) STRICT;

CREATE TABLE IF NOT EXISTS factory_worker_metrics (
    repo TEXT NOT NULL,
    worker TEXT NOT NULL,
    source TEXT NOT NULL,
    model TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    productive INTEGER NOT NULL DEFAULT 0,
    completed INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    last_run_id INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (repo, worker, source, model)
) STRICT;

-- One terminal projection per run, across independent collectors.
CREATE TABLE IF NOT EXISTS factory_runtime_event_keys (
    repo TEXT NOT NULL,
    run_id INTEGER NOT NULL,
    PRIMARY KEY (repo, run_id)
) STRICT;

-- Append-only history. origin is the writer (github-actions,
-- rotisserie-external); source and model are the provider and model.
-- event_id is unique, so duplicate ingestion is one INSERT OR IGNORE.
CREATE TABLE IF NOT EXISTS factory_state_events (
    id INTEGER PRIMARY KEY,
    repo TEXT NOT NULL,
    origin TEXT NOT NULL,
    event_type TEXT NOT NULL,
    subject_type TEXT,
    subject_number INTEGER,
    event_id TEXT UNIQUE,
    run_id TEXT,
    worker TEXT,
    claim_id TEXT,
    source TEXT,
    model TEXT,
    outcome_class TEXT,
    created_at INTEGER NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(detail))
) STRICT;
CREATE INDEX IF NOT EXISTS idx_factory_events_type_time
    ON factory_state_events (repo, event_type, created_at);
-- Partial indexes keep model attempts (most rows) out of lookups that never read them.
CREATE INDEX IF NOT EXISTS idx_factory_events_run
    ON factory_state_events (repo, run_id) WHERE event_type <> 'model_attempt';
CREATE INDEX IF NOT EXISTS idx_factory_events_model
    ON factory_state_events (source, model, created_at)
    WHERE event_type IN ('worker_failed', 'worker_completed');
CREATE INDEX IF NOT EXISTS idx_factory_events_worker
    ON factory_state_events (repo, worker, created_at)
    WHERE event_type IN ('worker_failed', 'worker_completed');
-- The runtime view reads only the newest events per worker, terminal and heartbeat apart.
CREATE INDEX IF NOT EXISTS idx_factory_events_worker_terminal
    ON factory_state_events (repo, worker, created_at)
    WHERE event_type IN ('worker_completed', 'worker_idle', 'worker_failed');
CREATE INDEX IF NOT EXISTS idx_factory_events_worker_heartbeat
    ON factory_state_events (repo, worker, created_at)
    WHERE event_type IN ('worker_started', 'worker_heartbeat', 'worker_outcome_signal');
-- The provider daily cap counts today's assignments inside every acquisition.
CREATE INDEX IF NOT EXISTS idx_factory_events_assigned
    ON factory_state_events (repo, source, created_at)
    WHERE event_type = 'worker_assigned';

-- Bound loop park reconstruction to the requested event subtypes and time range.
CREATE INDEX IF NOT EXISTS idx_factory_events_loop_parks
    ON factory_state_events (repo, (detail ->> 'kind'), created_at)
    WHERE event_type = 'factory_self_heal';

-- Raw model attempts older than the retention window, counted per UTC day.
CREATE TABLE IF NOT EXISTS factory_model_attempt_daily (
    repo TEXT NOT NULL,
    day TEXT NOT NULL,
    source TEXT NOT NULL,
    model TEXT NOT NULL,
    outcome_class TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    timed_attempts INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (repo, day, source, model, outcome_class)
) STRICT;

-- Small resumable cursors: a read watermark and the compact state that goes
-- with it, such as trusted retry markers or the last outcome reconcile time.
CREATE TABLE IF NOT EXISTS factory_cursor (
    repo TEXT NOT NULL,
    name TEXT NOT NULL,
    cursor_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(detail)),
    PRIMARY KEY (repo, name)
) STRICT;

-- One row per uncaught factory exception (fatal = 1) or isolated item failure
-- (fatal = 0). The fingerprint groups occurrences; tracebacks are scrubbed and capped.
CREATE TABLE IF NOT EXISTS factory_crash (
    id INTEGER PRIMARY KEY,
    repo TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('python', 'shell', 'item')),
    fatal INTEGER NOT NULL DEFAULT 1,
    script TEXT NOT NULL,
    function TEXT NOT NULL,
    line INTEGER NOT NULL,
    exception_type TEXT NOT NULL,
    message TEXT NOT NULL,
    traceback TEXT NOT NULL,
    workflow TEXT NOT NULL DEFAULT '',
    job TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '',
    run_url TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS idx_factory_crash_recent ON factory_crash (repo, created_at);
CREATE INDEX IF NOT EXISTS idx_factory_crash_group
    ON factory_crash (repo, fingerprint, created_at);

-- Dependency links between items (factory_deps.py). src blocks dst, or src is
-- the parent of dst; related, duplicates and supersedes never hold work.
-- origin body rows mirror issue bodies each dispatcher pass; factory rows
-- stay unless reconcile releases a superseded blocks link (audited);
-- operator rows are explicit operator decisions reconcile never releases.
CREATE TABLE IF NOT EXISTS factory_dep (
    repo TEXT NOT NULL,
    src INTEGER NOT NULL CHECK (src > 0),
    dst INTEGER NOT NULL CHECK (dst > 0 AND dst <> src),
    kind TEXT NOT NULL
        CHECK (kind IN ('blocks', 'parent-child', 'related', 'duplicates', 'supersedes')),
    origin TEXT NOT NULL CHECK (origin IN ('body', 'factory', 'operator')),
    created_at INTEGER NOT NULL,
    PRIMARY KEY (repo, src, dst, kind)
) STRICT;
CREATE INDEX IF NOT EXISTS idx_factory_dep_dst ON factory_dep (repo, dst);
-- Schema v10: widen the origin CHECK on stores created at v9 or earlier.
-- CREATE TABLE without IF NOT EXISTS is invisible to expected_objects();
-- the version gate runs these statements once, then records v10.
CREATE TABLE factory_dep_v10 (
    repo TEXT NOT NULL,
    src INTEGER NOT NULL CHECK (src > 0),
    dst INTEGER NOT NULL CHECK (dst > 0 AND dst <> src),
    kind TEXT NOT NULL
        CHECK (kind IN ('blocks', 'parent-child', 'related', 'duplicates', 'supersedes')),
    origin TEXT NOT NULL CHECK (origin IN ('body', 'factory', 'operator')),
    created_at INTEGER NOT NULL,
    PRIMARY KEY (repo, src, dst, kind)
) STRICT;
INSERT OR IGNORE INTO factory_dep_v10 (repo, src, dst, kind, origin, created_at)
    SELECT repo, src, dst, kind, origin, created_at FROM factory_dep;
DROP TABLE factory_dep;
ALTER TABLE factory_dep_v10 RENAME TO factory_dep;
CREATE INDEX idx_factory_dep_dst ON factory_dep (repo, dst);

-- One short memory per closed issue (factory_memory.py): the merged PR's title,
-- body and last review, capped, and the files it changed. Rows older than 30
-- days keep one line (compacted = 1); the files stay for matching.
CREATE TABLE IF NOT EXISTS factory_memory (
    repo TEXT NOT NULL,
    issue INTEGER NOT NULL CHECK (issue > 0),
    title TEXT NOT NULL,
    summary TEXT NOT NULL CHECK (length(summary) <= 1200),
    files TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(files)),
    prs TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(prs)),
    closed_at INTEGER NOT NULL,
    compacted INTEGER NOT NULL DEFAULT 0 CHECK (compacted IN (0, 1)),
    PRIMARY KEY (repo, issue)
) STRICT;
CREATE INDEX IF NOT EXISTS idx_factory_memory_closed ON factory_memory (repo, closed_at);

-- Schema v11: the workflow stage of each item (factory_turso_stage.py), the
-- source that stage labels are projected from. recorded rows are written under
-- a live claim; inferred rows are copies of existing labels and never drive a
-- label change. A NULL stage records that the item has none.
CREATE TABLE IF NOT EXISTS factory_item_stage (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL CHECK (number > 0),
    stage TEXT CHECK (stage IN ('factory:ready', 'factory:review',
        'factory:changes-requested', 'factory:ci', 'factory:building')),
    provenance TEXT NOT NULL CHECK (provenance IN ('recorded', 'inferred')),
    claim_id TEXT,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (repo, number)
) STRICT;

-- Schema v12: GitHub webhook deliveries as received (factory_github_webhook.py).
-- Record only until the stored state is proven to match GitHub. delivery_id is
-- GitHub's own id, so a redelivery is stored once. Rows older than 7 days are
-- deleted when a new one arrives.
CREATE TABLE IF NOT EXISTS factory_github_delivery (
    delivery_id TEXT PRIMARY KEY, -- external-id
    repo TEXT NOT NULL,
    event TEXT NOT NULL,
    action TEXT NOT NULL DEFAULT '',
    number INTEGER CHECK (number IS NULL OR number > 0),
    head_sha TEXT NOT NULL DEFAULT '',
    received_at INTEGER NOT NULL,
    payload TEXT NOT NULL CHECK (json_valid(payload))
) STRICT;
CREATE INDEX IF NOT EXISTS idx_factory_github_delivery_received
    ON factory_github_delivery (received_at);


INSERT OR IGNORE INTO _schema_version (version, applied_at) VALUES (1, unixepoch());
INSERT OR IGNORE INTO _schema_version (version, applied_at) VALUES (2, unixepoch());
INSERT OR IGNORE INTO _schema_version (version, applied_at) VALUES (3, unixepoch());
INSERT OR IGNORE INTO _schema_version (version, applied_at) VALUES (4, unixepoch());
INSERT OR IGNORE INTO _schema_version (version, applied_at) VALUES (5, unixepoch());
INSERT OR IGNORE INTO _schema_version (version, applied_at) VALUES (6, unixepoch());
INSERT OR IGNORE INTO _schema_version (version, applied_at) VALUES (7, unixepoch());
INSERT OR IGNORE INTO _schema_version (version, applied_at) VALUES (8, unixepoch());
INSERT OR IGNORE INTO _schema_version (version, applied_at) VALUES (9, unixepoch());
INSERT OR IGNORE INTO _schema_version (version, applied_at) VALUES (10, unixepoch());
INSERT OR IGNORE INTO _schema_version (version, applied_at) VALUES (11, unixepoch());
INSERT OR IGNORE INTO _schema_version (version, applied_at) VALUES (12, unixepoch());

-- Schema v13: one complete open issue and PR inventory per repository.
-- REST observations are separate from signed webhook deliveries.
CREATE TABLE IF NOT EXISTS factory_github_snapshot (
    repo TEXT PRIMARY KEY,
    started_ns INTEGER NOT NULL,
    inventory TEXT NOT NULL CHECK (json_valid(inventory))
) STRICT;
INSERT OR IGNORE INTO _schema_version (version, applied_at) VALUES (13, unixepoch());

-- Schema v14: indexed retry-comment lookup by receipt and identity.
CREATE INDEX IF NOT EXISTS idx_comment_received
    ON factory_github_delivery (repo COLLATE NOCASE, received_at, number)
    WHERE event = 'issue_comment';
CREATE INDEX IF NOT EXISTS idx_comment_identity
    ON factory_github_delivery (repo COLLATE NOCASE, json_extract(payload, '$.comment.id'))
    WHERE event = 'issue_comment';
INSERT OR IGNORE INTO _schema_version (version, applied_at) VALUES (14, unixepoch());

-- Schema v15: the local board. Open items come from signed webhook deliveries, so
-- the board picks work and answers claims without calling GitHub.
CREATE TABLE IF NOT EXISTS factory_board_item (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL CHECK (number > 0),
    kind TEXT NOT NULL CHECK (kind IN ('issue', 'pr')),
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    head TEXT NOT NULL DEFAULT '',
    branch TEXT NOT NULL DEFAULT '',
    draft INTEGER NOT NULL DEFAULT 0 CHECK (draft IN (0, 1)),
    conflict INTEGER NOT NULL DEFAULT 0 CHECK (conflict IN (0, 1)),
    verdict TEXT NOT NULL DEFAULT '' CHECK (verdict IN ('', 'approve', 'changes-requested')),
    verdict_head TEXT NOT NULL DEFAULT '',
    verdict_source TEXT NOT NULL DEFAULT '', -- the review or comment that gave it
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (repo, number)
) STRICT;
CREATE TABLE IF NOT EXISTS factory_board_label (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (repo, number, name),
    FOREIGN KEY (repo, number) REFERENCES factory_board_item (repo, number) ON DELETE CASCADE
) STRICT;
CREATE TABLE IF NOT EXISTS factory_board_check (
    repo TEXT NOT NULL,
    head TEXT NOT NULL,
    name TEXT NOT NULL,
    run_id INTEGER NOT NULL, -- external-id
    state TEXT NOT NULL CHECK (state IN ('running', 'passed', 'failed', 'skipped')),
    seen_at INTEGER NOT NULL,
    PRIMARY KEY (repo, head, name)
) STRICT;
CREATE INDEX IF NOT EXISTS idx_factory_board_check_seen ON factory_board_check (seen_at);
CREATE TABLE IF NOT EXISTS factory_board_outcome (
    claim_id TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    agent TEXT NOT NULL,
    worker TEXT NOT NULL DEFAULT '1',
    number INTEGER NOT NULL,
    action TEXT NOT NULL,
    head TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL CHECK (result IN ('done', 'gave-up')),
    note TEXT NOT NULL,
    at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS idx_factory_board_outcome_item
    ON factory_board_outcome (repo, number, at);
CREATE INDEX IF NOT EXISTS idx_factory_board_outcome_at ON factory_board_outcome (at);
CREATE TABLE IF NOT EXISTS factory_board_ask (
    repo TEXT NOT NULL,
    delivery INTEGER NOT NULL,
    position INTEGER NOT NULL,
    agent TEXT NOT NULL,
    worker TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('next', 'stuck')),
    note TEXT NOT NULL DEFAULT '',
    at INTEGER NOT NULL,
    answered INTEGER NOT NULL DEFAULT 0 CHECK (answered IN (0, 1)),
    found_none INTEGER NOT NULL DEFAULT 0 CHECK (found_none IN (0, 1)),
    PRIMARY KEY (repo, delivery, position)
) STRICT;
CREATE INDEX IF NOT EXISTS idx_factory_board_ask_worker
    ON factory_board_ask (repo, agent, worker, at);
CREATE INDEX IF NOT EXISTS idx_factory_board_ask_at ON factory_board_ask (at);
INSERT OR IGNORE INTO _schema_version (version, applied_at) VALUES (15, unixepoch());
