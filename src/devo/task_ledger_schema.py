"""Versioned SQLite schema for automation-first work."""

VERSION = 7

SCHEMA = """
CREATE TABLE projects (
    id TEXT PRIMARY KEY NOT NULL,
    workspace TEXT NOT NULL UNIQUE,
    capacity_group TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE tasks (
    ordinal INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    project_id TEXT NOT NULL REFERENCES projects(id),
    objective TEXT NOT NULL,
    criteria TEXT NOT NULL,
    priority INTEGER NOT NULL,
    approval_ref TEXT,
    status TEXT NOT NULL CHECK (status IN (
        'pending', 'running', 'waiting_decision', 'needs_reconciliation',
        'candidate', 'validated', 'completed', 'failed', 'blocked'
    )),
    reason TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE dependencies (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    prerequisite_id TEXT NOT NULL REFERENCES tasks(id),
    PRIMARY KEY (task_id, prerequisite_id),
    CHECK (task_id <> prerequisite_id)
);

CREATE TABLE provider_sessions (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    provider TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    native_session_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE (provider, thread_id)
);

CREATE TABLE attempts (
    id TEXT PRIMARY KEY NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    phase TEXT NOT NULL CHECK (phase IN (
        'claimed', 'dispatching', 'running', 'reconciliation', 'stopped'
    )),
    session_id INTEGER REFERENCES provider_sessions(id),
    turn_id TEXT,
    provider_outcome TEXT CHECK (provider_outcome IN ('completed', 'interrupted', 'failed', 'unknown')),
    fatal_error_seen INTEGER NOT NULL DEFAULT 0 CHECK (fatal_error_seen IN (0, 1)),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (session_id, turn_id),
    CHECK (turn_id IS NULL OR session_id IS NOT NULL),
    CHECK (phase <> 'running' OR turn_id IS NOT NULL)
);

CREATE TABLE leases (
    slot INTEGER PRIMARY KEY CHECK (slot = 1),
    attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts(id),
    owner TEXT NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE decisions (
    attempt_id TEXT NOT NULL REFERENCES attempts(id),
    request_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('input_requested', 'approval_requested')),
    payload TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (attempt_id, request_id)
);

CREATE TABLE capacity (
    group_id TEXT PRIMARY KEY NOT NULL,
    ordinary_allowed INTEGER CHECK (ordinary_allowed IN (0, 1)),
    observed_at REAL NOT NULL,
    blocker TEXT
);

CREATE TABLE history (
    sequence INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    attempt_id TEXT REFERENCES attempts(id),
    kind TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE INDEX attempts_by_task ON attempts(task_id);
CREATE INDEX tasks_by_state ON tasks(status, priority DESC, ordinal);
CREATE INDEX history_by_task ON history(task_id, sequence);
"""

# Applied to the original v1 schema, including for newly created ledgers.
MIGRATION_2 = """
ALTER TABLE capacity ADD COLUMN provider TEXT;
ALTER TABLE capacity ADD COLUMN account_scope TEXT;
ALTER TABLE capacity ADD COLUMN state TEXT CHECK (state IN ('available', 'exhausted', 'unknown', 'unavailable'));
ALTER TABLE capacity ADD COLUMN snapshot TEXT;
ALTER TABLE capacity ADD COLUMN snapshot_at REAL;
ALTER TABLE capacity ADD COLUMN next_check_at REAL;
ALTER TABLE capacity ADD COLUMN required_after REAL;
ALTER TABLE capacity ADD COLUMN reset_floor REAL;
ALTER TABLE capacity ADD COLUMN rechecks INTEGER NOT NULL DEFAULT 0 CHECK (rechecks BETWEEN 0 AND 3);
CREATE UNIQUE INDEX capacity_identity ON capacity(provider, account_scope);
CREATE TABLE capacity_observations (
    id INTEGER PRIMARY KEY,
    group_id TEXT NOT NULL REFERENCES capacity(group_id),
    checked_at REAL NOT NULL,
    snapshot_at REAL,
    state TEXT NOT NULL CHECK (state IN ('available', 'exhausted', 'unknown', 'unavailable')),
    blocker TEXT,
    snapshot TEXT,
    next_check_at REAL,
    rechecks INTEGER NOT NULL CHECK (rechecks BETWEEN 0 AND 3)
);
CREATE INDEX capacity_history_by_group ON capacity_observations(group_id, id);
ALTER TABLE attempts ADD COLUMN capacity_observation_id INTEGER REFERENCES capacity_observations(id);
ALTER TABLE attempts ADD COLUMN previous_attempt_id TEXT REFERENCES attempts(id);
ALTER TABLE attempts ADD COLUMN workspace TEXT;
ALTER TABLE attempts ADD COLUMN approval_ref TEXT;
ALTER TABLE attempts ADD COLUMN scope_digest TEXT;
ALTER TABLE attempts ADD COLUMN capacity_group TEXT REFERENCES capacity(group_id);
ALTER TABLE attempts ADD COLUMN retryable_quota INTEGER NOT NULL DEFAULT 0 CHECK (retryable_quota IN (0, 1));
ALTER TABLE attempts ADD COLUMN intent_at REAL;
"""

MIGRATION_3 = """
ALTER TABLE capacity ADD COLUMN known_windows TEXT;
ALTER TABLE capacity ADD COLUMN telemetry_at REAL;
UPDATE capacity SET telemetry_at = snapshot_at;
-- v2 did not retain the identity of windows reported in partial exhaustion reads.
UPDATE capacity SET state = 'unknown', blocker = 'capacity_history_incomplete',
    ordinary_allowed = NULL, next_check_at = NULL
WHERE EXISTS (
    SELECT 1 FROM capacity_observations o
    WHERE o.group_id = capacity.group_id AND o.state = 'exhausted' AND o.snapshot IS NULL
      AND (o.next_check_at IS NULL OR o.next_check_at > o.checked_at)
);
"""

MIGRATION_4 = """
CREATE TABLE fixture_projects (
    project_id TEXT PRIMARY KEY NOT NULL REFERENCES projects(id),
    root TEXT NOT NULL,
    token TEXT NOT NULL UNIQUE,
    base TEXT NOT NULL
);
CREATE TABLE fixture_scopes (
    task_id TEXT PRIMARY KEY NOT NULL REFERENCES tasks(id),
    paths TEXT NOT NULL,
    validation_id TEXT NOT NULL
);
CREATE TABLE task_workspaces (
    task_id TEXT PRIMARY KEY NOT NULL REFERENCES tasks(id),
    token TEXT NOT NULL UNIQUE,
    path TEXT NOT NULL UNIQUE,
    branch TEXT NOT NULL UNIQUE,
    base TEXT NOT NULL,
    lifecycle TEXT NOT NULL CHECK (lifecycle IN (
        'allocating', 'ready', 'running', 'parked', 'candidate', 'blocked', 'reconciliation'
    )),
    digest TEXT,
    dirty_paths TEXT NOT NULL DEFAULT '[]',
    updated_at REAL NOT NULL
);
ALTER TABLE attempts ADD COLUMN resume_kind TEXT CHECK (resume_kind IN ('quota', 'decision'));
ALTER TABLE decisions ADD COLUMN category TEXT;
ALTER TABLE decisions ADD COLUMN workspace_token TEXT;
ALTER TABLE decisions ADD COLUMN native_session_id INTEGER REFERENCES provider_sessions(id);
ALTER TABLE decisions ADD COLUMN candidate_digest TEXT;
ALTER TABLE decisions ADD COLUMN state TEXT NOT NULL DEFAULT 'pending'
    CHECK (state IN ('pending', 'answered', 'rejected'));
ALTER TABLE decisions ADD COLUMN response TEXT;
ALTER TABLE decisions ADD COLUMN response_authority TEXT;
ALTER TABLE decisions ADD COLUMN responded_at REAL;
CREATE TABLE task_validations (
    attempt_id TEXT PRIMARY KEY NOT NULL REFERENCES attempts(id),
    digest TEXT NOT NULL,
    command TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running', 'passed', 'failed', 'timed_out', 'error', 'interrupted')),
    exit_code INTEGER,
    stdout TEXT,
    stderr TEXT,
    started_at REAL NOT NULL,
    finished_at REAL
);
"""

MIGRATION_5 = """
ALTER TABLE task_workspaces ADD COLUMN candidate_attempt_id TEXT REFERENCES attempts(id);
ALTER TABLE decisions ADD COLUMN candidate_base TEXT;
ALTER TABLE task_validations ADD COLUMN workspace_token TEXT;
ALTER TABLE task_validations ADD COLUMN native_session_id INTEGER REFERENCES provider_sessions(id);
ALTER TABLE task_validations ADD COLUMN candidate_base TEXT;
-- Earlier rows have no authoritative producer. Keep their evidence and park the candidate.
UPDATE tasks SET status = 'blocked', reason = 'candidate_ownership_unverified'
WHERE status IN ('candidate', 'validated')
  AND EXISTS (SELECT 1 FROM task_workspaces w WHERE w.task_id = tasks.id);
UPDATE task_workspaces SET lifecycle = 'blocked' WHERE lifecycle = 'candidate';
"""

MIGRATION_6 = """
ALTER TABLE fixture_scopes ADD COLUMN approved_base TEXT;
CREATE TABLE fixture_delivery_targets (
    project_id TEXT PRIMARY KEY NOT NULL REFERENCES fixture_projects(project_id),
    remote_device INTEGER NOT NULL,
    remote_inode INTEGER NOT NULL,
    config_hash TEXT NOT NULL
);
CREATE TABLE task_deliveries (
    id TEXT PRIMARY KEY NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts(id),
    project_id TEXT NOT NULL REFERENCES fixture_delivery_targets(project_id),
    repository_token TEXT NOT NULL,
    workspace_token TEXT NOT NULL,
    workspace_path TEXT NOT NULL,
    session_id INTEGER NOT NULL REFERENCES provider_sessions(id),
    turn_id TEXT NOT NULL,
    scope_digest TEXT NOT NULL,
    base TEXT NOT NULL,
    candidate_digest TEXT NOT NULL,
    approval_ref TEXT NOT NULL,
    evidence_digest TEXT NOT NULL,
    destination TEXT NOT NULL,
    authority TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('authorized','planned','committed','published','blocked')),
    tree_id TEXT,
    commit_id TEXT,
    committed_at REAL,
    published_at REAL,
    integrated_tip TEXT,
    integrated_at REAL,
    authorized_at REAL NOT NULL,
    last_error TEXT,
    UNIQUE(project_id, destination)
);
CREATE TABLE dependency_baselines (
    task_id TEXT NOT NULL,
    prerequisite_id TEXT NOT NULL,
    delivery_id TEXT NOT NULL REFERENCES task_deliveries(id),
    base TEXT NOT NULL,
    PRIMARY KEY(task_id, prerequisite_id),
    FOREIGN KEY(task_id, prerequisite_id) REFERENCES dependencies(task_id, prerequisite_id)
);
"""

# Shared by admission and the read-only task status projection.
UNMET = """
EXISTS (
    SELECT 1 FROM dependencies d JOIN tasks p ON p.id = d.prerequisite_id
    WHERE d.task_id = t.id
      AND CASE WHEN EXISTS (SELECT 1 FROM fixture_scopes scope WHERE scope.task_id = t.id)
          THEN NOT EXISTS (
              SELECT 1 FROM dependency_baselines b
              JOIN fixture_scopes scope ON scope.task_id = b.task_id
              JOIN task_deliveries publication ON publication.id = b.delivery_id
              WHERE b.task_id = t.id AND b.prerequisite_id = d.prerequisite_id
                AND b.base = scope.approved_base AND publication.task_id = d.prerequisite_id
                AND publication.project_id = t.project_id AND publication.integrated_at IS NOT NULL
                AND publication.state = 'published'
          )
          ELSE p.status <> 'completed' END
)
"""


MIGRATION_7 = """
CREATE TABLE native_enrollments (
    project_id TEXT PRIMARY KEY REFERENCES projects(id),
    fingerprint TEXT NOT NULL,
    policy TEXT NOT NULL
);
CREATE TABLE native_reviews (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id),
    producer_attempt TEXT NOT NULL UNIQUE REFERENCES attempts(id),
    docket TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    verdict TEXT,
    review_attempt TEXT UNIQUE REFERENCES attempts(id),
    findings TEXT
);
"""
