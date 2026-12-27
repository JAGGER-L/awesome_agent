from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from awesome_agent.storage.compatibility import (
    APPLICATION_SCHEMA_VERSION as CURRENT_APPLICATION_SCHEMA_VERSION,
)
from awesome_agent.storage.compatibility import (
    StateCompatibility,
    inspect_application_state,
)

APPLICATION_SCHEMA_VERSION = CURRENT_APPLICATION_SCHEMA_VERSION

_APPLICATION_SCHEMA = """
CREATE TABLE trusted_workspaces (
    workspace_key TEXT PRIMARY KEY,
    canonical_path TEXT NOT NULL,
    trusted_at TEXT NOT NULL
);

CREATE TABLE change_sets (
    change_set_id TEXT PRIMARY KEY,
    workspace_key TEXT NOT NULL,
    session_id TEXT NOT NULL,
    turn_id TEXT,
    lifecycle TEXT NOT NULL,
    reversibility TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    sealed_at TEXT
);
CREATE INDEX idx_change_sets_workspace_created
ON change_sets (workspace_key, created_at DESC);

CREATE TABLE pending_mutations (
    pending_id TEXT PRIMARY KEY,
    change_set_id TEXT NOT NULL REFERENCES change_sets(change_set_id),
    relative_path TEXT NOT NULL,
    kind TEXT NOT NULL,
    node_type TEXT NOT NULL,
    before_hash TEXT,
    before_blob TEXT,
    before_mode INTEGER,
    intended_after_hash TEXT,
    intended_after_blob TEXT,
    intended_after_mode INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE threads (
    thread_id TEXT PRIMARY KEY,
    workspace_key TEXT NOT NULL,
    title TEXT NOT NULL,
    title_source TEXT NOT NULL CHECK (title_source IN ('automatic', 'manual')),
    current_model TEXT,
    thinking_enabled INTEGER NOT NULL CHECK (thinking_enabled IN (0, 1)),
    skill_mode TEXT NOT NULL,
    lineage_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_threads_workspace_updated
ON threads (workspace_key, updated_at DESC, thread_id);

CREATE TABLE thread_entries (
    entry_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE,
    sequence INTEGER NOT NULL CHECK (sequence >= 1),
    kind TEXT NOT NULL CHECK (
        kind IN ('user_message', 'assistant_message', 'direct_command')
    ),
    content TEXT NOT NULL,
    client_message_id TEXT,
    metadata_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    CHECK (
        (kind = 'user_message' AND client_message_id IS NOT NULL)
        OR (kind <> 'user_message' AND client_message_id IS NULL)
    ),
    UNIQUE (thread_id, entry_id),
    UNIQUE (thread_id, client_message_id)
);
CREATE UNIQUE INDEX idx_thread_entries_sequence
ON thread_entries (thread_id, sequence);

CREATE TABLE turns (
    turn_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE,
    checkpoint_key TEXT NOT NULL UNIQUE CHECK (checkpoint_key = turn_id),
    status TEXT NOT NULL CHECK (
        status IN ('in_progress', 'completed', 'failed', 'cancelled')
    ),
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    thinking_enabled INTEGER NOT NULL CHECK (thinking_enabled IN (0, 1)),
    skill_mode TEXT NOT NULL,
    budgets_json TEXT NOT NULL,
    user_entry_id TEXT NOT NULL,
    assistant_entry_id TEXT,
    usage_json TEXT NOT NULL,
    termination_reason TEXT,
    error_code TEXT,
    context_manifest_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    UNIQUE (thread_id, turn_id),
    FOREIGN KEY (thread_id, user_entry_id)
        REFERENCES thread_entries(thread_id, entry_id),
    FOREIGN KEY (thread_id, assistant_entry_id)
        REFERENCES thread_entries(thread_id, entry_id)
);
CREATE UNIQUE INDEX idx_turns_one_in_progress
ON turns (thread_id) WHERE status = 'in_progress';
CREATE INDEX idx_turns_thread_created
ON turns (thread_id, created_at);

CREATE TABLE thread_summaries (
    thread_id TEXT PRIMARY KEY REFERENCES threads(thread_id) ON DELETE CASCADE,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    covered_entry_sequence INTEGER NOT NULL CHECK (covered_entry_sequence >= 0),
    covered_turn_count INTEGER NOT NULL CHECK (covered_turn_count >= 0),
    estimated_tokens INTEGER NOT NULL CHECK (estimated_tokens >= 0),
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE tool_activities (
    activity_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE,
    turn_id TEXT,
    operation_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence >= 1),
    origin TEXT NOT NULL CHECK (origin IN ('agent', 'direct')),
    tool_name TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('success', 'error', 'cancelled')),
    input_summary TEXT NOT NULL,
    result_summary TEXT NOT NULL,
    error_code TEXT,
    duration_ms INTEGER NOT NULL CHECK (duration_ms >= 0),
    change_set_id TEXT REFERENCES change_sets(change_set_id),
    created_at TEXT NOT NULL,
    CHECK (
        (origin = 'agent' AND turn_id IS NOT NULL)
        OR (origin = 'direct' AND turn_id IS NULL)
    ),
    FOREIGN KEY (thread_id, turn_id) REFERENCES turns(thread_id, turn_id)
);
CREATE UNIQUE INDEX idx_tool_activities_operation_call
ON tool_activities (operation_id, call_id);
CREATE INDEX idx_tool_activities_thread_created
ON tool_activities (thread_id, created_at);
CREATE INDEX idx_tool_activities_thread_turn
ON tool_activities (thread_id, turn_id);
CREATE INDEX idx_tool_activities_thread_operation
ON tool_activities (thread_id, operation_id);

CREATE TABLE mcp_enablements (
    workspace_key TEXT NOT NULL,
    server_id TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    enabled_at TEXT NOT NULL,
    PRIMARY KEY (workspace_key, server_id)
);
"""


class ApplicationSchemaMismatch(RuntimeError):
    def __init__(
        self,
        *,
        found: int,
        expected: int,
        direction: StateCompatibility,
    ) -> None:
        super().__init__(
            f"Application state schema {found} is {direction.value}; "
            f"expected {expected}."
        )
        self.found = found
        self.expected = expected
        self.direction = direction


class ApplicationStateUnknown(RuntimeError):
    def __init__(self, path: Path) -> None:
        resolved = path.expanduser().resolve()
        super().__init__(f"Application state format is unknown: {resolved}")
        self.path = resolved


def _connect(path: Path) -> sqlite3.Connection:
    database_path = path.expanduser().resolve()
    database_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(
        database_path,
        timeout=5.0,
        check_same_thread=True,
    )
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = NORMAL")
    except BaseException:
        connection.close()
        raise
    return connection


def initialize_application_database(path: Path) -> None:
    preflight = inspect_application_state(path)
    if preflight.compatibility is StateCompatibility.CURRENT:
        return
    if preflight.compatibility in {
        StateCompatibility.MIGRATION_REQUIRED,
        StateCompatibility.MIGRATION_UNAVAILABLE,
        StateCompatibility.NEWER,
    }:
        assert preflight.found_schema is not None
        raise ApplicationSchemaMismatch(
            found=preflight.found_schema,
            expected=preflight.expected_schema,
            direction=preflight.compatibility,
        )
    if preflight.compatibility is StateCompatibility.UNKNOWN:
        raise ApplicationStateUnknown(path)
    connection = _connect(path)
    try:
        connection.executescript(
            "BEGIN IMMEDIATE;\n"
            f"{_APPLICATION_SCHEMA.rstrip().rstrip(';')};\n"
            f"PRAGMA user_version = {APPLICATION_SCHEMA_VERSION};\n"
            "COMMIT;"
        )
    finally:
        connection.close()


def is_fresh_application_database(path: Path) -> bool:
    """Validate a reset candidate before discarding the retired directory.

    Only a fresh database must match the exact bootstrap DDL and be empty.
    Existing and migrated databases continue to use the compatibility preflight.
    """
    if path.is_symlink() or not path.is_file():
        return False
    catalog = "SELECT type, name, sql FROM sqlite_schema ORDER BY type, name"
    with (
        closing(sqlite3.connect(":memory:")) as reference,
        closing(
            sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        ) as candidate,
    ):
        reference.executescript(_APPLICATION_SCHEMA)
        expected = reference.execute(catalog).fetchall()
        candidate.execute("BEGIN")
        if candidate.execute("PRAGMA user_version").fetchone() != (
            APPLICATION_SCHEMA_VERSION,
        ):
            return False
        if candidate.execute(catalog).fetchmany(len(expected) + 1) != expected:
            return False
        # Names come only from the in-memory schema built from our own DDL.
        for kind, name, _ in expected:
            if (
                kind == "table"
                and candidate.execute(f'SELECT 1 FROM "{name}" LIMIT 1').fetchone()
            ):
                return False
        check: tuple[object, ...] | None = candidate.execute(
            "PRAGMA quick_check(1)"
        ).fetchone()
        return check == ("ok",)


@contextmanager
def application_connection(path: Path) -> Iterator[sqlite3.Connection]:
    initialize_application_database(path)
    connection = _connect(path)
    try:
        yield connection
    finally:
        connection.close()
