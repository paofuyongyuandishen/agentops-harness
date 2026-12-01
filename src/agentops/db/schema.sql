-- Simulated IT service desk. Every operation touches only this database.
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS apps (
    app_id               TEXT PRIMARY KEY,
    name                 TEXT NOT NULL,
    requires_approval    TEXT NOT NULL,   -- none | manager | director
    provisioning_minutes INTEGER NOT NULL DEFAULT 30
);

CREATE TABLE IF NOT EXISTS employees (
    employee_id TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    title       TEXT NOT NULL,
    department  TEXT NOT NULL,
    role        TEXT NOT NULL             -- employee | manager | director | it_admin
);

CREATE TABLE IF NOT EXISTS tickets (
    ticket_id      TEXT PRIMARY KEY,
    app_id         TEXT NOT NULL REFERENCES apps(app_id),
    requester_id   TEXT NOT NULL REFERENCES employees(employee_id),
    status         TEXT NOT NULL,         -- draft|awaiting_approval|approved|provisioning|active|rejected|cancelled
    approval_state TEXT NOT NULL,         -- none|pending|approved|rejected
    version        INTEGER NOT NULL,
    justification  TEXT NOT NULL DEFAULT '',
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ticket_changes (
    change_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id    TEXT NOT NULL,
    operation_id TEXT NOT NULL UNIQUE,    -- one business operation produces at most one change
    from_status  TEXT NOT NULL,
    to_status    TEXT NOT NULL,
    actor_id     TEXT NOT NULL,
    rule_ids     TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS operations (
    operation_id     TEXT PRIMARY KEY,
    run_id           TEXT NOT NULL DEFAULT '',
    ticket_id        TEXT NOT NULL,
    target_status    TEXT NOT NULL,
    expected_version INTEGER NOT NULL,
    actor_id         TEXT NOT NULL,
    status           TEXT NOT NULL,       -- in_progress | committed | failed
    result_json      TEXT,
    error_json       TEXT,
    created_at       TEXT NOT NULL,
    finished_at      TEXT
);

CREATE TABLE IF NOT EXISTS policies (
    rule_id    TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    body       TEXT NOT NULL,
    applies_to TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    grp           TEXT NOT NULL,
    task_id       TEXT NOT NULL,
    status        TEXT NOT NULL,
    model         TEXT,
    config_json   TEXT NOT NULL DEFAULT '{}',
    messages_json TEXT NOT NULL DEFAULT '[]',
    steps_json    TEXT NOT NULL DEFAULT '[]',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS steps (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     TEXT NOT NULL,
    step_index INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    name       TEXT,
    payload    TEXT NOT NULL DEFAULT '{}',
    error_class TEXT,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    tokens_in  INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS checkpoints (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     TEXT NOT NULL,
    label      TEXT NOT NULL,
    state_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_steps_run ON steps(run_id, step_index);
CREATE INDEX IF NOT EXISTS idx_changes_ticket ON ticket_changes(ticket_id);
