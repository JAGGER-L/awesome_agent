from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import uuid4

from pydantic import JsonValue

from awesome_agent.config import BudgetConfig
from awesome_agent.conversation.materialization import (
    RetryPreparation,
    ThreadMaterializationPlan,
    materialization_source_fingerprint,
)
from awesome_agent.conversation.models import (
    RecoveryCandidate,
    Thread,
    ThreadEntry,
    ThreadEntryKind,
    ThreadLineage,
    ThreadListPage,
    ThreadPage,
    ThreadSummary,
    ThreadTitleSource,
    ThreadView,
    ToolActivity,
    ToolActivityOrigin,
    ToolActivityOutcome,
    Turn,
    TurnStatus,
    UsageSummary,
)
from awesome_agent.conversation.repository import (
    ConversationConflict,
    InvalidTurnTransition,
    ThreadNotFound,
    ThreadSearchLimitExceeded,
    TurnBusy,
    TurnNotFound,
    require_turn_transition,
)
from awesome_agent.core.tools import ToolActivityDraft
from awesome_agent.storage.application_sqlite import ApplicationSQLite

# SQLite invokes the handler in bounded batches, avoiding per-opcode Python calls in
# normal operation while still making the worst-case substring scan deterministic.
_THREAD_SEARCH_OPCODE_BUDGET = 5_000_000
_THREAD_SEARCH_PROGRESS_GRANULARITY = 1_000


@contextmanager
def _bounded_thread_search(connection: sqlite3.Connection) -> Iterator[None]:
    budget = max(1, _THREAD_SEARCH_OPCODE_BUDGET)
    interval = min(_THREAD_SEARCH_PROGRESS_GRANULARITY, budget)
    remaining = budget
    exhausted = False

    def progress() -> int:
        nonlocal exhausted, remaining
        remaining -= interval
        if remaining <= 0:
            exhausted = True
            return 1
        return 0

    connection.set_progress_handler(progress, interval)
    try:
        yield
    except sqlite3.OperationalError as error:
        if exhausted:
            raise ThreadSearchLimitExceeded(
                "Thread search exceeded its SQLite opcode budget."
            ) from error
        raise
    finally:
        connection.set_progress_handler(None, 0)


class SQLiteConversationRepositories:
    """Async Application-facing repositories backed by one SQLite owner."""

    def __init__(self, database: ApplicationSQLite) -> None:
        self._database = database
        self._threads = SQLiteThreadRepository()
        self._entries = SQLiteThreadEntryRepository()
        self._turns = SQLiteTurnRepository()
        self._summaries = SQLiteThreadSummaryRepository()
        self._tool_activities = SQLiteToolActivityRepository()

    async def create_thread(self, thread: Thread) -> Thread:
        return await self._database.write(
            lambda connection: self._threads.create(thread, connection=connection)
        )

    async def set_thread_model(
        self,
        thread_id: str,
        model: str | None,
        *,
        updated_at: datetime,
    ) -> Thread:
        return await self._database.write(
            lambda connection: self._patch_thread(
                connection,
                thread_id,
                {"current_model": model, "updated_at": updated_at},
            )
        )

    async def rename_thread(
        self,
        thread_id: str,
        title: str,
        *,
        updated_at: datetime,
    ) -> Thread:
        return await self._database.write(
            lambda connection: self._patch_thread(
                connection,
                thread_id,
                {
                    "title": title,
                    "title_source": ThreadTitleSource.MANUAL,
                    "updated_at": updated_at,
                },
            )
        )

    async def set_thread_thinking(
        self,
        thread_id: str,
        enabled: bool,
        *,
        updated_at: datetime,
    ) -> Thread:
        return await self._database.write(
            lambda connection: self._patch_thread(
                connection,
                thread_id,
                {"thinking_enabled": enabled, "updated_at": updated_at},
            )
        )

    async def set_thread_skill_mode(
        self,
        thread_id: str,
        skill_mode: str,
        *,
        updated_at: datetime,
    ) -> Thread:
        return await self._database.write(
            lambda connection: self._patch_thread(
                connection,
                thread_id,
                {"skill_mode": skill_mode, "updated_at": updated_at},
            )
        )

    async def list_threads(self, workspace_key: str) -> Sequence[Thread]:
        return await self._database.read(
            lambda connection: self._threads.list(workspace_key, connection=connection)
        )

    async def recovery_candidates(
        self, workspace_key: str, *, checkpoint_ids: frozenset[str] | None
    ) -> Sequence[RecoveryCandidate]:
        def select(connection: sqlite3.Connection) -> tuple[RecoveryCandidate, ...]:
            # An empty inventory can use idx_turns_one_in_progress. A partial
            # inventory must never exclude an older terminal checkpoint.
            condition = ""
            params = [workspace_key]
            if checkpoint_ids is not None:
                condition = "AND (turns.status = 'in_progress'"
                if checkpoint_ids:
                    placeholders = ",".join("?" for _ in checkpoint_ids)
                    condition += f" OR turns.turn_id IN ({placeholders})"
                    params.extend(checkpoint_ids)
                condition += ")"
            rows = connection.execute(
                f"""
                SELECT turns.thread_id, turns.turn_id, turns.status
                FROM turns
                JOIN threads ON threads.thread_id = turns.thread_id
                LEFT JOIN thread_entries AS question
                  ON question.thread_id = turns.thread_id
                 AND question.entry_id = turns.user_entry_id
                WHERE threads.workspace_key = ? {condition}
                ORDER BY threads.updated_at DESC, threads.thread_id,
                         question.sequence, turns.turn_id
                """,
                params,
            )
            return tuple(
                RecoveryCandidate(thread_id, turn_id, TurnStatus(status))
                for thread_id, turn_id, status in rows
            )

        return await self._database.read(select)

    async def match_threads(
        self,
        workspace_key: str,
        *,
        prefix: str,
        limit: int,
    ) -> Sequence[Thread]:
        return await self._database.read(
            lambda connection: self._threads.match_prefix(
                workspace_key,
                prefix=prefix,
                limit=limit,
                connection=connection,
            )
        )

    async def list_threads_page(
        self,
        workspace_key: str,
        *,
        cursor: tuple[datetime, str] | None,
        limit: int,
    ) -> ThreadListPage:
        return await self._database.read(
            lambda connection: self._list_threads_page(
                connection,
                workspace_key,
                cursor=cursor,
                limit=limit,
            )
        )

    async def search_threads_page(
        self,
        workspace_key: str,
        *,
        query: str,
        cursor: tuple[datetime, str] | None,
        limit: int,
    ) -> ThreadListPage:
        return await self._database.read(
            lambda connection: self._search_threads_page(
                connection,
                workspace_key,
                query=query,
                cursor=cursor,
                limit=limit,
            )
        )

    async def thread_matches_search(
        self,
        workspace_key: str,
        *,
        query: str,
        thread_id: str,
    ) -> bool:
        return await self._database.read(
            lambda connection: self._threads.matches_search(
                workspace_key,
                query=query,
                thread_id=thread_id,
                connection=connection,
            )
        )

    async def materialize_fork(
        self,
        plan: ThreadMaterializationPlan,
    ) -> ThreadView:
        if plan.kind != "fork":
            raise ConversationConflict("Fork materialization kind is invalid.")
        return await self._database.write(
            lambda connection: self._materialize_fork(connection, plan)
        )

    async def materialize_retry(
        self,
        plan: ThreadMaterializationPlan,
        preparation: RetryPreparation,
    ) -> RetryPreparation:
        if plan.kind != "retry" or preparation.view != plan.view:
            raise ConversationConflict("Retry materialization plan is inconsistent.")
        return await self._database.write(
            lambda connection: self._materialize_retry(
                connection,
                plan,
                preparation,
            )
        )

    async def read_thread(self, thread_id: str) -> ThreadView:
        return await self._database.read(
            lambda connection: self._read_thread(connection, thread_id)
        )

    async def read_thread_page(
        self,
        thread_id: str,
        *,
        before_sequence: int | None,
        limit: int,
    ) -> ThreadPage:
        return await self._database.read(
            lambda connection: self._read_thread_page(
                connection,
                thread_id,
                before_sequence=before_sequence,
                limit=limit,
            )
        )

    async def thread_id_for_turn(self, turn_id: str) -> str | None:
        return await self._database.read(
            lambda connection: (
                None
                if (turn := self._turns.get(turn_id, connection=connection)) is None
                else turn.thread_id
            )
        )

    async def begin_turn(
        self,
        user_entry: ThreadEntry,
        turn: Turn,
        *,
        automatic_title: str | None,
        updated_at: datetime,
    ) -> Turn:
        return await self._database.write(
            lambda connection: self._begin_turn(
                connection,
                user_entry,
                turn,
                automatic_title=automatic_title,
                updated_at=updated_at,
            )
        )

    async def complete_turn(self, assistant_entry: ThreadEntry, turn: Turn) -> Turn:
        return await self._database.write(
            lambda connection: self._complete_turn(connection, assistant_entry, turn)
        )

    async def reserve_web_request(
        self,
        turn_id: str,
        *,
        thread_id: str,
        workspace_key: str,
        count: int,
        updated_at: datetime,
    ) -> bool:
        """Claim a new cumulative count in the Turn transaction before Web I/O."""

        def reserve(connection: sqlite3.Connection) -> bool:
            current = self._turns.get(turn_id, connection=connection)
            thread = self._threads.get(thread_id, connection=connection)
            if (
                not current
                or current.thread_id != thread_id
                or not thread
                or thread.workspace_key != workspace_key
                or current.status is not TurnStatus.IN_PROGRESS
                or type(count) is not int
                or not current.usage.web_requests
                < count
                <= current.budgets.web_requests
            ):
                return False
            # A checkpoint written by an older runtime may have a higher count.
            updated = current.model_copy(
                update={
                    "usage": current.usage.with_web_reservations(count),
                    "updated_at": max(updated_at, current.updated_at),
                }
            )
            self._turns.update(updated, connection=connection)
            return True

        return await self._database.write(reserve)

    async def update_in_progress_turn(
        self,
        turn: Turn,
        *,
        expected_context_manifest: tuple[dict[str, JsonValue], ...],
    ) -> Turn:
        return await self._database.write(
            lambda connection: self._update_in_progress_turn(
                connection,
                turn,
                expected_context_manifest=expected_context_manifest,
            )
        )

    async def update_terminal_turn(self, turn: Turn) -> Turn:
        return await self._database.write(
            lambda connection: self._update_terminal_turn(connection, turn)
        )

    async def append_direct_command(self, entry: ThreadEntry) -> ThreadEntry:
        return await self._database.write(
            lambda connection: self._append_direct_command(connection, entry)
        )

    async def compare_and_swap_summary(
        self,
        summary: ThreadSummary,
        *,
        expected: ThreadSummary | None,
    ) -> ThreadSummary:
        return await self._database.write(
            lambda connection: self._summaries.compare_and_swap(
                summary,
                expected=expected,
                connection=connection,
            )
        )

    async def finalize(self, draft: ToolActivityDraft) -> None:
        await self._database.write(
            lambda connection: self._tool_activities.finalize(
                draft, connection=connection
            )
        )

    async def run_write_transaction[T](
        self,
        operation: Callable[[SQLiteConversationTransaction], T],
    ) -> T:
        return await self._database.write(
            lambda connection: operation(
                SQLiteConversationTransaction(self, connection)
            )
        )

    def _list_threads_page(
        self,
        connection: sqlite3.Connection,
        workspace_key: str,
        *,
        cursor: tuple[datetime, str] | None,
        limit: int,
    ) -> ThreadListPage:
        threads, has_more = self._threads.list_page(
            workspace_key,
            cursor=cursor,
            limit=limit,
            connection=connection,
        )
        return ThreadListPage(threads=threads, has_more=has_more)

    def _search_threads_page(
        self,
        connection: sqlite3.Connection,
        workspace_key: str,
        *,
        query: str,
        cursor: tuple[datetime, str] | None,
        limit: int,
    ) -> ThreadListPage:
        threads, has_more = self._threads.search_page(
            workspace_key,
            query=query,
            cursor=cursor,
            limit=limit,
            connection=connection,
        )
        return ThreadListPage(threads=threads, has_more=has_more)

    def _read_thread(
        self, connection: sqlite3.Connection, thread_id: str
    ) -> ThreadView:
        thread = self._threads.get(thread_id, connection=connection)
        if thread is None:
            raise ThreadNotFound(thread_id)
        return ThreadView(
            thread=thread,
            entries=tuple(self._entries.list(thread_id, connection=connection)),
            turns=tuple(self._turns.list(thread_id, connection=connection)),
            summary=self._summaries.get(thread_id, connection=connection),
            tool_activities=tuple(
                self._tool_activities.list(thread_id, connection=connection)
            ),
        )

    def _materialize_fork(
        self,
        connection: sqlite3.Connection,
        plan: ThreadMaterializationPlan,
    ) -> ThreadView:
        source = self._validated_materialization_source(connection, plan)
        self._validate_new_materialization_ids(source, plan.view)
        self._insert_materialized_view(connection, plan.view)
        return self._read_thread(connection, plan.view.thread.id)

    def _materialize_retry(
        self,
        connection: sqlite3.Connection,
        plan: ThreadMaterializationPlan,
        preparation: RetryPreparation,
    ) -> RetryPreparation:
        source = self._validated_materialization_source(connection, plan)
        self._validate_new_materialization_ids(source, plan.view)
        self._insert_materialized_view(connection, plan.view)
        persisted = self._read_thread(connection, plan.view.thread.id)
        turn = next(
            (turn for turn in persisted.turns if turn.id == preparation.turn.id),
            None,
        )
        if turn is None:
            raise ConversationConflict("Materialized retry Turn is unavailable.")
        return RetryPreparation(
            view=persisted,
            turn=turn,
            content=preparation.content,
            client_message_id=preparation.client_message_id,
        )

    def _validated_materialization_source(
        self,
        connection: sqlite3.Connection,
        plan: ThreadMaterializationPlan,
    ) -> ThreadView:
        source = self._read_thread(connection, plan.source_thread_id)
        if source.thread.workspace_key != plan.source_workspace_key:
            raise ThreadNotFound(plan.source_thread_id)
        target = next(
            (turn for turn in source.turns if turn.id == plan.source_turn_id),
            None,
        )
        if target is None:
            raise TurnNotFound(plan.source_turn_id)
        if target.status is TurnStatus.IN_PROGRESS:
            raise InvalidTurnTransition("Fork and retry require a terminal Turn.")
        if materialization_source_fingerprint(source) != plan.source_fingerprint:
            raise ConversationConflict(
                "Source Thread changed before materialization was committed."
            )
        return source

    @staticmethod
    def _validate_new_materialization_ids(
        source: ThreadView,
        materialized: ThreadView,
    ) -> None:
        source_entry_ids = {entry.id for entry in source.entries}
        source_turn_ids = {turn.id for turn in source.turns}
        source_client_ids = {
            entry.client_message_id
            for entry in source.entries
            if entry.client_message_id is not None
        }
        if source_entry_ids & {entry.id for entry in materialized.entries}:
            raise ConversationConflict("Materialized Entry identity was reused.")
        if source_turn_ids & {turn.id for turn in materialized.turns}:
            raise ConversationConflict("Materialized Turn identity was reused.")
        if source_client_ids & {
            entry.client_message_id
            for entry in materialized.entries
            if entry.client_message_id is not None
        }:
            raise ConversationConflict("Materialized client identity was reused.")

    def _insert_materialized_view(
        self,
        connection: sqlite3.Connection,
        view: ThreadView,
    ) -> None:
        self._threads.create(view.thread, connection=connection)
        for entry in view.entries:
            self._entries.append(entry, connection=connection)
        for turn in view.turns:
            self._turns.create(turn, connection=connection)

    def _read_thread_page(
        self,
        connection: sqlite3.Connection,
        thread_id: str,
        *,
        before_sequence: int | None,
        limit: int,
    ) -> ThreadPage:
        thread = self._threads.get(thread_id, connection=connection)
        if thread is None:
            raise ThreadNotFound(thread_id)
        entries, has_more = self._entries.list_page(
            thread_id,
            before_sequence=before_sequence,
            limit=limit,
            connection=connection,
        )
        entry_ids = tuple(entry.id for entry in entries)
        turns = self._turns.list_for_entries(
            thread_id,
            entry_ids=entry_ids,
            connection=connection,
        )
        operation_ids = tuple(
            operation_id
            for entry in entries
            if entry.kind is ThreadEntryKind.DIRECT_COMMAND
            and isinstance(operation_id := entry.metadata.get("operation_id"), str)
        )
        activities = self._tool_activities.list_associated(
            thread_id,
            turn_ids=tuple(turn.id for turn in turns),
            operation_ids=operation_ids,
            connection=connection,
        )
        return ThreadPage(
            view=ThreadView(
                thread=thread,
                entries=entries,
                turns=turns,
                summary=self._summaries.get(thread_id, connection=connection),
                tool_activities=activities,
            ),
            has_more=has_more,
            next_before_sequence=(
                entries[0].sequence if has_more and entries else None
            ),
        )

    def _begin_turn(
        self,
        connection: sqlite3.Connection,
        user_entry: ThreadEntry,
        turn: Turn,
        *,
        automatic_title: str | None,
        updated_at: datetime,
    ) -> Turn:
        thread = self._threads.get(turn.thread_id, connection=connection)
        if thread is None:
            raise ThreadNotFound(turn.thread_id)
        if self._turns.in_progress(turn.thread_id, connection=connection):
            raise TurnBusy(turn.thread_id)
        next_sequence = self._require_next_sequence(user_entry, connection)
        self._entries.append(user_entry, connection=connection)
        self._turns.create(turn, connection=connection)
        update: dict[str, object] = {"updated_at": updated_at}
        if (
            automatic_title is not None
            and thread.title_source is ThreadTitleSource.AUTOMATIC
            and next_sequence == 1
        ):
            update["title"] = automatic_title
        self._threads.update(
            _monotonic_thread_update(thread, update), connection=connection
        )
        return turn

    def _complete_turn(
        self,
        connection: sqlite3.Connection,
        assistant_entry: ThreadEntry,
        turn: Turn,
    ) -> Turn:
        current = self._turns.get(turn.id, connection=connection)
        if current is None:
            raise TurnNotFound(turn.id)
        require_turn_transition(current.status, TurnStatus.COMPLETED)
        if turn.usage.web_requests < current.usage.web_requests:
            raise ConversationConflict("Turn finalization lost a Web reservation.")
        if (
            current.context_manifest
            and current.context_manifest != turn.context_manifest
        ):
            raise ConversationConflict(
                "Turn context changed before completion was committed."
            )
        if current.thread_id != assistant_entry.thread_id:
            raise ConversationConflict("Assistant Entry belongs to another Thread.")
        self._require_next_sequence(assistant_entry, connection)
        self._entries.append(assistant_entry, connection=connection)
        self._turns.update(turn, connection=connection)
        self._touch_thread(connection, turn.thread_id, turn.updated_at)
        return turn

    def _update_in_progress_turn(
        self,
        connection: sqlite3.Connection,
        turn: Turn,
        *,
        expected_context_manifest: tuple[dict[str, JsonValue], ...],
    ) -> Turn:
        current = self._turns.get(turn.id, connection=connection)
        if current is None:
            raise TurnNotFound(turn.id)
        if (
            current.status is not TurnStatus.IN_PROGRESS
            or turn.status is not TurnStatus.IN_PROGRESS
            or current.context_manifest != expected_context_manifest
            or turn
            != current.model_copy(
                update={
                    "context_manifest": turn.context_manifest,
                    "updated_at": turn.updated_at,
                }
            )
        ):
            raise ConversationConflict(
                "In-progress Turn context update conflicts with stored state."
            )
        self._turns.update(turn, connection=connection)
        return turn

    def _update_terminal_turn(self, connection: sqlite3.Connection, turn: Turn) -> Turn:
        current = self._turns.get(turn.id, connection=connection)
        if current is None:
            raise TurnNotFound(turn.id)
        require_turn_transition(current.status, turn.status)
        if turn.usage.web_requests < current.usage.web_requests:
            raise ConversationConflict("Turn finalization lost a Web reservation.")
        if (
            current.context_manifest
            and current.context_manifest != turn.context_manifest
        ):
            raise ConversationConflict(
                "Turn context changed before terminal state was committed."
            )
        self._turns.update(turn, connection=connection)
        self._touch_thread(connection, turn.thread_id, turn.updated_at)
        return turn

    def _append_direct_command(
        self, connection: sqlite3.Connection, entry: ThreadEntry
    ) -> ThreadEntry:
        thread = self._threads.get(entry.thread_id, connection=connection)
        if thread is None:
            raise ThreadNotFound(entry.thread_id)
        self._require_next_sequence(entry, connection)
        self._entries.append(entry, connection=connection)
        self._threads.update(
            _monotonic_thread_update(thread, {"updated_at": entry.created_at}),
            connection=connection,
        )
        return entry

    def _touch_thread(
        self, connection: sqlite3.Connection, thread_id: str, updated_at: datetime
    ) -> None:
        thread = self._threads.get(thread_id, connection=connection)
        if thread is None:
            raise ThreadNotFound(thread_id)
        self._threads.update(
            _monotonic_thread_update(thread, {"updated_at": updated_at}),
            connection=connection,
        )

    def _patch_thread(
        self,
        connection: sqlite3.Connection,
        thread_id: str,
        update: dict[str, object],
    ) -> Thread:
        """Apply one field-level Thread mutation from transaction-current state."""

        current = self._threads.get(thread_id, connection=connection)
        if current is None:
            raise ThreadNotFound(thread_id)
        updated = _monotonic_thread_update(current, update)
        self._threads.update(updated, connection=connection)
        return updated

    def _require_next_sequence(
        self,
        entry: ThreadEntry,
        connection: sqlite3.Connection,
    ) -> int:
        row = connection.execute(
            """
            SELECT COALESCE(MAX(sequence), 0) + 1
            FROM thread_entries WHERE thread_id = ?
            """,
            (entry.thread_id,),
        ).fetchone()
        expected = int(row[0])
        if entry.sequence != expected:
            raise ConversationConflict("Thread Entry sequence changed concurrently.")
        return expected


class SQLiteConversationTransaction:
    """Narrow synchronous view for a cross-file provider-model saga."""

    def __init__(
        self,
        repositories: SQLiteConversationRepositories,
        connection: sqlite3.Connection,
    ) -> None:
        self._repositories = repositories
        self._connection = connection

    def read_thread(self, thread_id: str) -> ThreadView:
        return self._repositories._read_thread(self._connection, thread_id)

    def set_model(
        self,
        thread_id: str,
        model: str | None,
        *,
        updated_at: datetime,
    ) -> Thread:
        return self._repositories._patch_thread(
            self._connection,
            thread_id,
            {"current_model": model, "updated_at": updated_at},
        )


class _SQLiteRepository:
    @contextmanager
    def _connection(
        self,
        connection: sqlite3.Connection | None,
    ) -> Iterator[sqlite3.Connection]:
        if connection is None:
            raise RuntimeError("SQLite repository requires its owner connection.")
        yield connection


class SQLiteThreadRepository(_SQLiteRepository):
    def create(
        self,
        thread: Thread,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> Thread:
        try:
            with self._connection(connection) as active:
                active.execute(
                    """
                    INSERT INTO threads (
                        thread_id, workspace_key, title, title_source, current_model,
                        thinking_enabled, skill_mode, lineage_json, created_at,
                        updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        thread.id,
                        thread.workspace_key,
                        thread.title,
                        thread.title_source.value,
                        thread.current_model,
                        int(thread.thinking_enabled),
                        thread.skill_mode,
                        (
                            None
                            if thread.lineage is None
                            else _json(thread.lineage.model_dump(mode="json"))
                        ),
                        _time(thread.created_at),
                        _time(thread.updated_at),
                    ),
                )
        except sqlite3.IntegrityError:
            raise ConversationConflict("Thread already exists or is invalid.") from None
        return thread

    def get(
        self,
        thread_id: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> Thread | None:
        with self._connection(connection) as active:
            row = active.execute(
                "SELECT * FROM threads WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
        return None if row is None else _thread_from_row(row)

    def list(
        self,
        workspace_key: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> Sequence[Thread]:
        with self._connection(connection) as active:
            rows = active.execute(
                """
                SELECT * FROM threads
                WHERE workspace_key = ?
                ORDER BY updated_at DESC, thread_id
                """,
                (workspace_key,),
            ).fetchall()
        return tuple(_thread_from_row(row) for row in rows)

    def list_page(
        self,
        workspace_key: str,
        *,
        cursor: tuple[datetime, str] | None,
        limit: int,
        connection: sqlite3.Connection | None = None,
    ) -> tuple[tuple[Thread, ...], bool]:
        with self._connection(connection) as active:
            if cursor is None:
                rows = active.execute(
                    """
                    SELECT * FROM threads
                    WHERE workspace_key = ?
                    ORDER BY updated_at DESC, thread_id
                    LIMIT ?
                    """,
                    (workspace_key, limit + 1),
                ).fetchall()
            else:
                updated_at, thread_id = cursor
                encoded_time = _time(updated_at)
                rows = active.execute(
                    """
                    SELECT * FROM threads
                    WHERE workspace_key = ?
                      AND (updated_at < ? OR (updated_at = ? AND thread_id > ?))
                    ORDER BY updated_at DESC, thread_id
                    LIMIT ?
                    """,
                    (
                        workspace_key,
                        encoded_time,
                        encoded_time,
                        thread_id,
                        limit + 1,
                    ),
                ).fetchall()
        return (
            tuple(_thread_from_row(row) for row in rows[:limit]),
            len(rows) > limit,
        )

    def match_prefix(
        self,
        workspace_key: str,
        *,
        prefix: str,
        limit: int,
        connection: sqlite3.Connection | None = None,
    ) -> tuple[Thread, ...]:
        with self._connection(connection) as active:
            rows = active.execute(
                """
                SELECT * FROM threads
                WHERE workspace_key = ? AND thread_id LIKE ?
                ORDER BY updated_at DESC, thread_id
                LIMIT ?
                """,
                (workspace_key, f"{prefix}%", limit),
            ).fetchall()
        return tuple(_thread_from_row(row) for row in rows)

    def search_page(
        self,
        workspace_key: str,
        *,
        query: str,
        cursor: tuple[datetime, str] | None,
        limit: int,
        connection: sqlite3.Connection | None = None,
    ) -> tuple[tuple[Thread, ...], bool]:
        with (
            self._connection(connection) as active,
            _bounded_thread_search(active),
        ):
            parameters: list[object] = [workspace_key, query, query]
            cursor_clause = ""
            if cursor is not None:
                updated_at, thread_id = cursor
                encoded_time = _time(updated_at)
                cursor_clause = """
                  AND (
                    threads.updated_at < ?
                    OR (threads.updated_at = ? AND threads.thread_id < ?)
                  )
                """
                parameters.extend((encoded_time, encoded_time, thread_id))
            parameters.append(limit + 1)
            rows = active.execute(
                f"""
                SELECT threads.* FROM threads
                WHERE threads.workspace_key = ?
                  AND (
                    instr(lower(threads.title), lower(?)) > 0
                    OR EXISTS (
                      SELECT 1 FROM thread_entries
                      WHERE thread_entries.thread_id = threads.thread_id
                        AND instr(lower(thread_entries.content), lower(?)) > 0
                    )
                  )
                  {cursor_clause}
                ORDER BY threads.updated_at DESC, threads.thread_id DESC
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        return (
            tuple(_thread_from_row(row) for row in rows[:limit]),
            len(rows) > limit,
        )

    def matches_search(
        self,
        workspace_key: str,
        *,
        query: str,
        thread_id: str,
        connection: sqlite3.Connection | None = None,
    ) -> bool:
        with (
            self._connection(connection) as active,
            _bounded_thread_search(active),
        ):
            row = active.execute(
                """
                SELECT 1 FROM threads
                WHERE threads.thread_id = ?
                  AND threads.workspace_key = ?
                  AND (
                    instr(lower(threads.title), lower(?)) > 0
                    OR EXISTS (
                      SELECT 1 FROM thread_entries
                      WHERE thread_entries.thread_id = threads.thread_id
                        AND instr(lower(thread_entries.content), lower(?)) > 0
                    )
                  )
                LIMIT 1
                """,
                (thread_id, workspace_key, query, query),
            ).fetchone()
        return row is not None

    def update(
        self,
        thread: Thread,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> Thread:
        with self._connection(connection) as active:
            cursor = active.execute(
                """
                UPDATE threads SET
                    workspace_key = ?, title = ?, title_source = ?, current_model = ?,
                    thinking_enabled = ?, skill_mode = ?, lineage_json = ?,
                    updated_at = ?
                WHERE thread_id = ?
                """,
                (
                    thread.workspace_key,
                    thread.title,
                    thread.title_source.value,
                    thread.current_model,
                    int(thread.thinking_enabled),
                    thread.skill_mode,
                    (
                        None
                        if thread.lineage is None
                        else _json(thread.lineage.model_dump(mode="json"))
                    ),
                    _time(thread.updated_at),
                    thread.id,
                ),
            )
            if cursor.rowcount != 1:
                raise ThreadNotFound(thread.id)
        return thread


class SQLiteThreadEntryRepository(_SQLiteRepository):
    def append(
        self,
        entry: ThreadEntry,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> ThreadEntry:
        try:
            with self._connection(connection) as active:
                active.execute(
                    """
                    INSERT INTO thread_entries (
                        entry_id, thread_id, sequence, kind, content,
                        client_message_id, metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry.id,
                        entry.thread_id,
                        entry.sequence,
                        entry.kind.value,
                        entry.content,
                        entry.client_message_id,
                        _json(entry.metadata),
                        _time(entry.created_at),
                    ),
                )
        except sqlite3.IntegrityError:
            raise ConversationConflict(
                "Thread Entry conflicts with stored state."
            ) from None
        return entry

    def list(
        self,
        thread_id: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> Sequence[ThreadEntry]:
        with self._connection(connection) as active:
            rows = active.execute(
                """
                SELECT * FROM thread_entries
                WHERE thread_id = ? ORDER BY sequence
                """,
                (thread_id,),
            ).fetchall()
        return tuple(_entry_from_row(row) for row in rows)

    def list_page(
        self,
        thread_id: str,
        *,
        before_sequence: int | None,
        limit: int,
        connection: sqlite3.Connection | None = None,
    ) -> tuple[tuple[ThreadEntry, ...], bool]:
        with self._connection(connection) as active:
            if before_sequence is None:
                rows = active.execute(
                    """
                    SELECT * FROM thread_entries
                    WHERE thread_id = ?
                    ORDER BY sequence DESC
                    LIMIT ?
                    """,
                    (thread_id, limit + 1),
                ).fetchall()
            else:
                rows = active.execute(
                    """
                    SELECT * FROM thread_entries
                    WHERE thread_id = ? AND sequence < ?
                    ORDER BY sequence DESC
                    LIMIT ?
                    """,
                    (thread_id, before_sequence, limit + 1),
                ).fetchall()
        selected = tuple(_entry_from_row(row) for row in rows[:limit])
        return tuple(reversed(selected)), len(rows) > limit


class SQLiteTurnRepository(_SQLiteRepository):
    def create(
        self,
        turn: Turn,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> Turn:
        try:
            with self._connection(connection) as active:
                active.execute(
                    """
                    INSERT INTO turns (
                        turn_id, thread_id, checkpoint_key, status, provider,
                        model, thinking_enabled, skill_mode, budgets_json,
                        user_entry_id, assistant_entry_id, usage_json,
                        termination_reason,
                        error_code, context_manifest_json, created_at,
                        updated_at, completed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    _turn_values(turn),
                )
        except sqlite3.IntegrityError:
            if self.in_progress(turn.thread_id, connection=connection) is not None:
                raise TurnBusy(turn.thread_id) from None
            raise ConversationConflict("Turn conflicts with stored state.") from None
        return turn

    def get(
        self,
        turn_id: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> Turn | None:
        with self._connection(connection) as active:
            row = active.execute(
                "SELECT * FROM turns WHERE turn_id = ?",
                (turn_id,),
            ).fetchone()
        return None if row is None else _turn_from_row(row)

    def list(
        self,
        thread_id: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> Sequence[Turn]:
        with self._connection(connection) as active:
            rows = active.execute(
                """
                SELECT turns.* FROM turns
                JOIN thread_entries AS user_entries
                  ON user_entries.thread_id = turns.thread_id
                 AND user_entries.entry_id = turns.user_entry_id
                WHERE turns.thread_id = ?
                ORDER BY user_entries.sequence, turns.turn_id
                """,
                (thread_id,),
            ).fetchall()
        return tuple(_turn_from_row(row) for row in rows)

    def list_for_entries(
        self,
        thread_id: str,
        *,
        entry_ids: tuple[str, ...],
        connection: sqlite3.Connection | None = None,
    ) -> tuple[Turn, ...]:
        if not entry_ids:
            return ()
        placeholders = ",".join("?" for _ in entry_ids)
        with self._connection(connection) as active:
            rows = active.execute(
                f"""
                SELECT turns.* FROM turns
                JOIN thread_entries AS user_entries
                  ON user_entries.thread_id = turns.thread_id
                 AND user_entries.entry_id = turns.user_entry_id
                WHERE turns.thread_id = ?
                  AND (turns.user_entry_id IN ({placeholders})
                       OR turns.assistant_entry_id IN ({placeholders}))
                ORDER BY user_entries.sequence, turns.turn_id
                """,
                (thread_id, *entry_ids, *entry_ids),
            ).fetchall()
        return tuple(_turn_from_row(row) for row in rows)

    def update(
        self,
        turn: Turn,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> Turn:
        with self._connection(connection) as active:
            cursor = active.execute(
                """
                UPDATE turns SET
                    status = ?, assistant_entry_id = ?, usage_json = ?,
                    termination_reason = ?, error_code = ?,
                    context_manifest_json = ?, updated_at = ?, completed_at = ?
                WHERE turn_id = ?
                """,
                (
                    turn.status.value,
                    turn.assistant_entry_id,
                    _json(turn.usage.model_dump(mode="json")),
                    turn.termination_reason,
                    turn.error_code,
                    _json(turn.context_manifest),
                    _time(turn.updated_at),
                    _optional_time(turn.completed_at),
                    turn.id,
                ),
            )
            if cursor.rowcount != 1:
                raise TurnNotFound(turn.id)
        return turn

    def in_progress(
        self,
        thread_id: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> Turn | None:
        with self._connection(connection) as active:
            row = active.execute(
                """
                SELECT * FROM turns
                WHERE thread_id = ? AND status = 'in_progress'
                """,
                (thread_id,),
            ).fetchone()
        return None if row is None else _turn_from_row(row)


class SQLiteThreadSummaryRepository(_SQLiteRepository):
    def compare_and_swap(
        self,
        summary: ThreadSummary,
        *,
        expected: ThreadSummary | None,
        connection: sqlite3.Connection | None = None,
    ) -> ThreadSummary:
        with self._connection(connection) as active:
            current = self.get(summary.thread_id, connection=active)
            if current != expected:
                raise ConversationConflict("Thread Summary changed concurrently.")
            return self.upsert(summary, connection=active)

    def get(
        self,
        thread_id: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> ThreadSummary | None:
        with self._connection(connection) as active:
            row = active.execute(
                "SELECT * FROM thread_summaries WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
        return None if row is None else _summary_from_row(row)

    def upsert(
        self,
        summary: ThreadSummary,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> ThreadSummary:
        try:
            with self._connection(connection) as active:
                active.execute(
                    """
                    INSERT INTO thread_summaries (
                        thread_id, content, content_hash,
                        covered_entry_sequence, covered_turn_count,
                        estimated_tokens, provider, model, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(thread_id) DO UPDATE SET
                        content = excluded.content,
                        content_hash = excluded.content_hash,
                        covered_entry_sequence = excluded.covered_entry_sequence,
                        covered_turn_count = excluded.covered_turn_count,
                        estimated_tokens = excluded.estimated_tokens,
                        provider = excluded.provider,
                        model = excluded.model,
                        updated_at = excluded.updated_at
                    """,
                    (
                        summary.thread_id,
                        summary.content,
                        summary.content_hash,
                        summary.covered_entry_sequence,
                        summary.covered_turn_count,
                        summary.estimated_tokens,
                        summary.provider,
                        summary.model,
                        _time(summary.updated_at),
                    ),
                )
        except sqlite3.IntegrityError:
            raise ConversationConflict("Thread Summary is invalid.") from None
        return summary


class SQLiteToolActivityRepository(_SQLiteRepository):
    def finalize(
        self,
        draft: ToolActivityDraft,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> None:
        with self._connection(connection) as active:
            existing = self._by_operation_call(
                draft.operation_id,
                draft.call_id,
                connection=active,
            )
            if existing is not None:
                return
            row = active.execute(
                """
                SELECT COALESCE(MAX(sequence), 0) + 1
                FROM tool_activities WHERE thread_id = ?
                """,
                (draft.thread_id,),
            ).fetchone()
            self.append(
                ToolActivity(
                    id=f"activity_{uuid4().hex}",
                    thread_id=draft.thread_id,
                    turn_id=draft.turn_id,
                    operation_id=draft.operation_id,
                    call_id=draft.call_id,
                    sequence=int(row[0]),
                    origin=ToolActivityOrigin(draft.origin.value),
                    tool_name=draft.tool_name,
                    outcome=ToolActivityOutcome(draft.outcome),
                    input_summary=draft.input_summary,
                    result_summary=draft.result_summary,
                    error_code=draft.error_code,
                    duration_ms=draft.duration_ms,
                    change_set_id=draft.change_set_id,
                    created_at=datetime.now(UTC),
                ),
                connection=active,
            )

    def append(
        self,
        activity: ToolActivity,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> ToolActivity:
        try:
            with self._connection(connection) as active:
                active.execute(
                    """
                    INSERT INTO tool_activities (
                        activity_id, thread_id, turn_id, operation_id,
                        call_id, sequence, origin, tool_name, outcome,
                        input_summary, result_summary, error_code,
                        duration_ms, change_set_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        activity.id,
                        activity.thread_id,
                        activity.turn_id,
                        activity.operation_id,
                        activity.call_id,
                        activity.sequence,
                        activity.origin.value,
                        activity.tool_name,
                        activity.outcome.value,
                        activity.input_summary,
                        activity.result_summary,
                        activity.error_code,
                        activity.duration_ms,
                        activity.change_set_id,
                        _time(activity.created_at),
                    ),
                )
        except sqlite3.IntegrityError:
            existing = self._by_operation_call(
                activity.operation_id,
                activity.call_id,
                connection=connection,
            )
            if existing == activity:
                return existing
            raise ConversationConflict(
                "Tool Activity conflicts with stored state."
            ) from None
        return activity

    def list(
        self,
        thread_id: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> Sequence[ToolActivity]:
        with self._connection(connection) as active:
            rows = active.execute(
                """
                SELECT * FROM tool_activities
                WHERE thread_id = ? ORDER BY created_at, sequence, activity_id
                """,
                (thread_id,),
            ).fetchall()
        return tuple(_activity_from_row(row) for row in rows)

    def list_associated(
        self,
        thread_id: str,
        *,
        turn_ids: tuple[str, ...],
        operation_ids: tuple[str, ...],
        connection: sqlite3.Connection | None = None,
    ) -> tuple[ToolActivity, ...]:
        clauses: list[str] = []
        parameters: list[object] = [thread_id]
        if turn_ids:
            placeholders = ",".join("?" for _ in turn_ids)
            clauses.append(f"turn_id IN ({placeholders})")
            parameters.extend(turn_ids)
        if operation_ids:
            placeholders = ",".join("?" for _ in operation_ids)
            clauses.append(f"operation_id IN ({placeholders})")
            parameters.extend(operation_ids)
        if not clauses:
            return ()
        predicate = " OR ".join(clauses)
        with self._connection(connection) as active:
            rows = active.execute(
                f"""
                SELECT * FROM tool_activities
                WHERE thread_id = ? AND ({predicate})
                ORDER BY created_at, sequence, activity_id
                """,
                parameters,
            ).fetchall()
        return tuple(_activity_from_row(row) for row in rows)

    def _by_operation_call(
        self,
        operation_id: str,
        call_id: str,
        *,
        connection: sqlite3.Connection | None,
    ) -> ToolActivity | None:
        with self._connection(connection) as active:
            row = active.execute(
                """
                SELECT * FROM tool_activities
                WHERE operation_id = ? AND call_id = ?
                """,
                (operation_id, call_id),
            ).fetchone()
        return None if row is None else _activity_from_row(row)


def _monotonic_thread_update(
    current: Thread,
    update: dict[str, object],
) -> Thread:
    candidate = update.get("updated_at")
    if not isinstance(candidate, datetime):
        raise TypeError("Thread update requires an updated_at timestamp")
    bounded_update = dict(update)
    bounded_update["updated_at"] = max(current.updated_at, candidate)
    return Thread.model_validate(current.model_copy(update=bounded_update).model_dump())


def _thread_from_row(row: sqlite3.Row) -> Thread:
    lineage_json = row["lineage_json"]
    return Thread(
        id=row["thread_id"],
        workspace_key=row["workspace_key"],
        title=row["title"],
        title_source=ThreadTitleSource(row["title_source"]),
        current_model=row["current_model"],
        thinking_enabled=bool(row["thinking_enabled"]),
        skill_mode=row["skill_mode"],
        lineage=(
            None
            if lineage_json is None
            else ThreadLineage.model_validate(json.loads(lineage_json))
        ),
        created_at=_parse_time(row["created_at"]),
        updated_at=_parse_time(row["updated_at"]),
    )


def _entry_from_row(row: sqlite3.Row) -> ThreadEntry:
    return ThreadEntry(
        id=row["entry_id"],
        thread_id=row["thread_id"],
        sequence=row["sequence"],
        kind=row["kind"],
        content=row["content"],
        client_message_id=row["client_message_id"],
        metadata=json.loads(row["metadata_json"]),
        created_at=_parse_time(row["created_at"]),
    )


def _turn_values(turn: Turn) -> tuple[object, ...]:
    return (
        turn.id,
        turn.thread_id,
        turn.checkpoint_key,
        turn.status.value,
        turn.provider,
        turn.model,
        int(turn.thinking_enabled),
        turn.skill_mode,
        _json(turn.budgets.model_dump(mode="json")),
        turn.user_entry_id,
        turn.assistant_entry_id,
        _json(turn.usage.model_dump(mode="json")),
        turn.termination_reason,
        turn.error_code,
        _json(turn.context_manifest),
        _time(turn.created_at),
        _time(turn.updated_at),
        _optional_time(turn.completed_at),
    )


def _turn_from_row(row: sqlite3.Row) -> Turn:
    budgets = json.loads(row["budgets_json"])
    if not isinstance(budgets, dict):
        raise ValueError("Stored Turn budgets must be an object.")
    budgets.setdefault("web_requests", 0)
    return Turn(
        id=row["turn_id"],
        thread_id=row["thread_id"],
        checkpoint_key=row["checkpoint_key"],
        status=TurnStatus(row["status"]),
        provider=row["provider"],
        model=row["model"],
        thinking_enabled=bool(row["thinking_enabled"]),
        skill_mode=row["skill_mode"],
        budgets=BudgetConfig.model_validate(budgets),
        user_entry_id=row["user_entry_id"],
        assistant_entry_id=row["assistant_entry_id"],
        usage=UsageSummary.model_validate(json.loads(row["usage_json"])),
        termination_reason=row["termination_reason"],
        error_code=row["error_code"],
        context_manifest=tuple(json.loads(row["context_manifest_json"])),
        created_at=_parse_time(row["created_at"]),
        updated_at=_parse_time(row["updated_at"]),
        completed_at=_parse_optional_time(row["completed_at"]),
    )


def _summary_from_row(row: sqlite3.Row) -> ThreadSummary:
    return ThreadSummary(
        thread_id=row["thread_id"],
        content=row["content"],
        content_hash=row["content_hash"],
        covered_entry_sequence=row["covered_entry_sequence"],
        covered_turn_count=row["covered_turn_count"],
        estimated_tokens=row["estimated_tokens"],
        provider=row["provider"],
        model=row["model"],
        updated_at=_parse_time(row["updated_at"]),
    )


def _activity_from_row(row: sqlite3.Row) -> ToolActivity:
    return ToolActivity(
        id=row["activity_id"],
        thread_id=row["thread_id"],
        turn_id=row["turn_id"],
        operation_id=row["operation_id"],
        call_id=row["call_id"],
        sequence=row["sequence"],
        origin=row["origin"],
        tool_name=row["tool_name"],
        outcome=row["outcome"],
        input_summary=row["input_summary"],
        result_summary=row["result_summary"],
        error_code=row["error_code"],
        duration_ms=row["duration_ms"],
        change_set_id=row["change_set_id"],
        created_at=_parse_time(row["created_at"]),
    )


def _json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _optional_time(value: datetime | None) -> str | None:
    return None if value is None else _time(value)


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _parse_optional_time(value: str | None) -> datetime | None:
    return None if value is None else _parse_time(value)
