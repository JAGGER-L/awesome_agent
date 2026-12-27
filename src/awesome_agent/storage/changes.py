from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path

from awesome_agent.core.changes.errors import ChangeBlobCorrupt
from awesome_agent.core.changes.models import ChangeLifecycle, ChangeSet, FileNodeType
from awesome_agent.core.changes.ports import PendingMutation
from awesome_agent.storage.application_sqlite import ApplicationSQLite

_PENDING_NODE_TYPES_VERSION = 1


def _encode_pending_node_types(pending: PendingMutation) -> str:
    if pending.before_node_type is None and pending.intended_after_node_type is None:
        return pending.node_type.value
    return json.dumps(
        {
            "after": (
                pending.intended_after_node_type.value
                if pending.intended_after_node_type is not None
                else None
            ),
            "before": (
                pending.before_node_type.value
                if pending.before_node_type is not None
                else None
            ),
            "legacy": pending.node_type.value,
            "version": _PENDING_NODE_TYPES_VERSION,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _decode_pending_node_types(
    encoded: str,
) -> tuple[FileNodeType, FileNodeType | None, FileNodeType | None]:
    try:
        legacy = FileNodeType(encoded)
    except ValueError:
        payload = json.loads(encoded)
        if not isinstance(payload, dict) or payload.get("version") != 1:
            raise ValueError("Unsupported pending mutation node-type record.") from None
        legacy = FileNodeType(payload["legacy"])
        before_value = payload.get("before")
        after_value = payload.get("after")
        return (
            legacy,
            FileNodeType(before_value) if before_value is not None else None,
            FileNodeType(after_value) if after_value is not None else None,
        )
    return legacy, None, None


class FileChangeBlobStore:
    def __init__(self, root: Path) -> None:
        self._root = root.expanduser().resolve()

    def _path(self, digest: str) -> Path:
        if len(digest) != 64 or any(
            character not in "0123456789abcdef" for character in digest
        ):
            raise ChangeBlobCorrupt("Invalid change blob digest.")
        return self._root / "blobs" / digest[:2] / digest

    def put(self, content: bytes) -> str:
        digest = hashlib.sha256(content).hexdigest()
        target = self._path(digest)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            self.get(digest)
            return digest

        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=target.parent,
                prefix=f".{digest}.",
                delete=False,
            ) as temporary:
                temporary.write(content)
                temporary.flush()
                os.fsync(temporary.fileno())
                temporary_path = Path(temporary.name)
            os.replace(temporary_path, target)
        finally:
            if temporary_path is not None and temporary_path.exists():
                temporary_path.unlink()
        return digest

    def get(self, digest: str) -> bytes:
        path = self._path(digest)
        try:
            content = path.read_bytes()
        except OSError as error:
            raise ChangeBlobCorrupt(f"Change blob {digest} is unavailable.") from error
        if hashlib.sha256(content).hexdigest() != digest:
            raise ChangeBlobCorrupt(
                f"Change blob {digest} failed integrity validation."
            )
        return content


class SQLiteChangeSetStore:
    def __init__(self, database: ApplicationSQLite) -> None:
        self._database = database

    async def save(self, change_set: ChangeSet) -> None:
        def write(connection: sqlite3.Connection) -> None:
            connection.execute(
                "INSERT INTO change_sets ("
                "change_set_id, workspace_key, session_id, turn_id, lifecycle, "
                "reversibility, payload_json, created_at, sealed_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(change_set_id) DO UPDATE SET "
                "workspace_key = excluded.workspace_key, "
                "session_id = excluded.session_id, turn_id = excluded.turn_id, "
                "lifecycle = excluded.lifecycle, "
                "reversibility = excluded.reversibility, "
                "payload_json = excluded.payload_json, "
                "created_at = excluded.created_at, sealed_at = excluded.sealed_at",
                (
                    change_set.id,
                    change_set.workspace_key,
                    change_set.session_id,
                    change_set.turn_id,
                    change_set.lifecycle.value,
                    change_set.reversibility.value,
                    change_set.model_dump_json(),
                    change_set.created_at.isoformat(),
                    change_set.sealed_at.isoformat() if change_set.sealed_at else None,
                ),
            )

        await self._database.write(write)

    async def get(self, change_set_id: str) -> ChangeSet | None:
        def read(connection: sqlite3.Connection) -> ChangeSet | None:
            row = connection.execute(
                "SELECT payload_json FROM change_sets WHERE change_set_id = ?",
                (change_set_id,),
            ).fetchone()
            if row is None:
                return None
            return ChangeSet.model_validate_json(row["payload_json"])

        return await self._database.read(read)

    async def latest(self, workspace_key: str) -> ChangeSet | None:
        def read(connection: sqlite3.Connection) -> ChangeSet | None:
            row = connection.execute(
                "SELECT payload_json FROM change_sets WHERE workspace_key = ? "
                "ORDER BY created_at DESC, change_set_id DESC LIMIT 1",
                (workspace_key,),
            ).fetchone()
            if row is None:
                return None
            return ChangeSet.model_validate_json(row["payload_json"])

        return await self._database.read(read)

    async def for_turns(
        self, workspace_key: str, thread_id: str, turn_ids: tuple[str, ...]
    ) -> list[tuple[ChangeSet, str | None]]:
        """Read page records even when activity finalization was interrupted."""
        if not turn_ids:
            return []

        def read(connection: sqlite3.Connection) -> list[tuple[ChangeSet, str | None]]:
            placeholders = ",".join("?" for _ in turn_ids)
            rows = connection.execute(
                "SELECT c.change_set_id,c.turn_id,c.payload_json, "
                "(SELECT a.operation_id FROM tool_activities a "
                " WHERE a.thread_id = t.thread_id AND a.turn_id = c.turn_id "
                " AND a.change_set_id = c.change_set_id "
                "ORDER BY a.sequence, a.activity_id LIMIT 1) AS operation_id "
                "FROM change_sets c JOIN turns t ON t.turn_id = c.turn_id "
                "WHERE c.workspace_key = ? AND t.thread_id = ? "
                f"AND c.turn_id IN ({placeholders}) "
                "ORDER BY c.created_at, c.change_set_id",
                (workspace_key, thread_id, *turn_ids),
            )
            return [
                (record, row["operation_id"])
                for row in rows
                if (
                    record := ChangeSet.model_validate_json(row["payload_json"])
                ).workspace_key
                == workspace_key
                and record.turn_id == row["turn_id"]
                and record.id == row["change_set_id"]
            ]

        return await self._database.read(read)

    async def latest_sealed_for_thread(
        self, workspace_key: str, thread_id: str
    ) -> ChangeSet | None:
        def read(connection: sqlite3.Connection) -> ChangeSet | None:
            row = connection.execute(
                "SELECT c.change_set_id,c.turn_id,c.payload_json FROM change_sets c "
                "JOIN turns t ON t.turn_id = c.turn_id "
                "WHERE c.workspace_key = ? AND t.thread_id = ? AND c.lifecycle != ? "
                "ORDER BY c.created_at DESC, c.change_set_id DESC LIMIT 1",
                (workspace_key, thread_id, ChangeLifecycle.OPEN.value),
            ).fetchone()
            if row is None:
                return None
            record = ChangeSet.model_validate_json(row["payload_json"])
            if (
                record.workspace_key != workspace_key
                or record.turn_id != row["turn_id"]
                or record.id != row["change_set_id"]
            ):
                return None
            return record

        return await self._database.read(read)

    async def previous_identifier(
        self, workspace_key: str, change_set_id: str
    ) -> str | None:
        def read(connection: sqlite3.Connection) -> str | None:
            row = connection.execute(
                "SELECT change_set_id FROM change_sets WHERE workspace_key = ? "
                "AND (created_at, change_set_id) < (SELECT created_at, change_set_id "
                "FROM change_sets WHERE workspace_key = ? AND change_set_id = ?) "
                "ORDER BY created_at DESC, change_set_id DESC LIMIT 1",
                (workspace_key, workspace_key, change_set_id),
            ).fetchone()
            return str(row["change_set_id"]) if row is not None else None

        return await self._database.read(read)

    async def list_open(self, workspace_key: str) -> list[ChangeSet]:
        def read(connection: sqlite3.Connection) -> list[ChangeSet]:
            rows = connection.execute(
                "SELECT payload_json FROM change_sets WHERE workspace_key = ? "
                "AND lifecycle = ? ORDER BY created_at, change_set_id",
                (workspace_key, ChangeLifecycle.OPEN.value),
            ).fetchall()
            return [ChangeSet.model_validate_json(row["payload_json"]) for row in rows]

        return await self._database.read(read)

    async def delete_empty_open(self, change_set_id: str) -> bool:
        def write(connection: sqlite3.Connection) -> bool:
            row = connection.execute(
                "SELECT lifecycle, payload_json FROM change_sets "
                "WHERE change_set_id = ?",
                (change_set_id,),
            ).fetchone()
            if row is None:
                return False
            change_set = ChangeSet.model_validate_json(row["payload_json"])
            if (
                row["lifecycle"] != ChangeLifecycle.OPEN.value
                or change_set.lifecycle is not ChangeLifecycle.OPEN
                or change_set.files
                or change_set.execute
            ):
                return False
            pending = connection.execute(
                "SELECT 1 FROM pending_mutations WHERE change_set_id = ? LIMIT 1",
                (change_set_id,),
            ).fetchone()
            if pending is not None:
                return False
            referenced = connection.execute(
                "SELECT 1 FROM tool_activities WHERE change_set_id = ? LIMIT 1",
                (change_set_id,),
            ).fetchone()
            if referenced is not None:
                return False
            cursor = connection.execute(
                "DELETE FROM change_sets WHERE change_set_id = ? AND lifecycle = ?",
                (change_set_id, ChangeLifecycle.OPEN.value),
            )
            return cursor.rowcount == 1

        return await self._database.write(write)

    async def save_pending(self, pending: PendingMutation) -> None:
        def write(connection: sqlite3.Connection) -> None:
            connection.execute(
                "INSERT INTO pending_mutations ("
                "pending_id, change_set_id, relative_path, kind, node_type, "
                "before_hash, before_blob, before_mode, intended_after_hash, "
                "intended_after_blob, intended_after_mode, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(pending_id) DO UPDATE SET "
                "change_set_id = excluded.change_set_id, "
                "relative_path = excluded.relative_path, kind = excluded.kind, "
                "node_type = excluded.node_type, before_hash = excluded.before_hash, "
                "before_blob = excluded.before_blob, "
                "before_mode = excluded.before_mode, "
                "intended_after_hash = excluded.intended_after_hash, "
                "intended_after_blob = excluded.intended_after_blob, "
                "intended_after_mode = excluded.intended_after_mode, "
                "created_at = excluded.created_at",
                (
                    pending.id,
                    pending.change_set_id,
                    pending.relative_path,
                    pending.kind.value,
                    _encode_pending_node_types(pending),
                    pending.before_hash,
                    pending.before_blob,
                    pending.before_mode,
                    pending.intended_after_hash,
                    pending.intended_after_blob,
                    pending.intended_after_mode,
                    pending.created_at.isoformat(),
                ),
            )

        await self._database.write(write)

    async def list_pending(self) -> list[PendingMutation]:
        def read(connection: sqlite3.Connection) -> list[PendingMutation]:
            rows = connection.execute(
                "SELECT p.*, c.workspace_key FROM pending_mutations AS p "
                "JOIN change_sets AS c ON c.change_set_id = p.change_set_id "
                "ORDER BY p.created_at, p.pending_id"
            ).fetchall()
            pending_items: list[PendingMutation] = []
            for row in rows:
                node_type, before_node_type, intended_after_node_type = (
                    _decode_pending_node_types(row["node_type"])
                )
                pending_items.append(
                    PendingMutation(
                        id=row["pending_id"],
                        change_set_id=row["change_set_id"],
                        workspace_key=row["workspace_key"],
                        relative_path=row["relative_path"],
                        kind=row["kind"],
                        node_type=node_type,
                        before_node_type=before_node_type,
                        intended_after_node_type=intended_after_node_type,
                        before_hash=row["before_hash"],
                        before_blob=row["before_blob"],
                        before_mode=row["before_mode"],
                        intended_after_hash=row["intended_after_hash"],
                        intended_after_blob=row["intended_after_blob"],
                        intended_after_mode=row["intended_after_mode"],
                        created_at=row["created_at"],
                    )
                )
            return pending_items

        return await self._database.read(read)

    async def delete_pending(self, pending_id: str) -> None:
        def write(connection: sqlite3.Connection) -> None:
            connection.execute(
                "DELETE FROM pending_mutations WHERE pending_id = ?",
                (pending_id,),
            )

        await self._database.write(write)
