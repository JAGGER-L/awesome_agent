from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Protocol

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from awesome_agent.agent import AgentState, validate_agent_state

_AGENT_STATE_KEYS = (
    "thread_id",
    "turn_id",
    "workspace_key",
    "provider",
    "model",
    "thinking_enabled",
    "context_manifest",
    "context_estimated_tokens",
    "context_effective_limit",
    "compression_requested",
    "compression_reason",
    "messages",
    "continuation",
    "pending_tool_calls",
    "next_tool_index",
    "tool_results",
    "citations",
    "model_calls",
    "tool_calls",
    "web_requests",
    "provider_retries",
    "compressions",
    "active_execution_seconds",
    "usage",
    "recovery_issue",
    "final_answer",
    "termination_reason",
)
_AGENT_STATE_KEY_SET = frozenset(_AGENT_STATE_KEYS)
_LEGACY_AGENT_STATE_KEYS = _AGENT_STATE_KEY_SET - {"citations", "web_requests"}


class CheckpointCorrupt(RuntimeError):
    pass


class CheckpointUnreadable(CheckpointCorrupt):
    """The saver could not decode a specific row. Keep the original bytes."""


class CheckpointUnavailable(RuntimeError):
    """The store cannot be accessed reliably. Do not infer any Turn status."""


class CheckpointCleanupPending(RuntimeError):
    """Terminal state is durable, but the checkpoint has not been removed."""


_INVENTORY_PAGE_SIZE = 9
_INVENTORY_MAX_PAGES = 16


class _SkipCheckpointPayloads:
    """Read keys without restoring graph data from other workspaces."""

    def loads_typed(self, data: tuple[str, bytes]) -> None:
        return None

    def dumps_typed(self, obj: object) -> tuple[str, bytes]:
        raise RuntimeError("The checkpoint inventory is read-only.")


async def _checkpoint_inventory(index: AsyncSqliteSaver) -> frozenset[str] | None:
    turn_ids: set[str] = set()
    before: RunnableConfig | None = None
    for _ in range(_INVENTORY_MAX_PAGES):
        page = [
            item.config
            async for item in index.alist(
                None, before=before, limit=_INVENTORY_PAGE_SIZE
            )
        ]
        for config in page:
            turn_id = config["configurable"]["thread_id"]
            checkpoint_id = config["configurable"]["checkpoint_id"]
            if not isinstance(turn_id, str) or not turn_id:
                return None
            if not isinstance(checkpoint_id, str) or not checkpoint_id:
                return None
            turn_ids.add(turn_id)
        if len(page) < _INVENTORY_PAGE_SIZE:
            return frozenset(turn_ids)
        # The saver orders by checkpoint ID descending, with a strict 'before'
        # cursor. Re-read the entire trailing group because other Turns can
        # share its last ID. If no group is complete, fall back to exact checks.
        last = page[-1]["configurable"]["checkpoint_id"]
        before = next(
            (
                row
                for row in reversed(page)
                if row["configurable"]["checkpoint_id"] > last
            ),
            None,
        )
        if before is None:
            return None
    return None


class TurnCheckpointStore(Protocol):
    async def checkpoint_turn_ids(self) -> frozenset[str] | None: ...
    async def exists(self, turn_id: str) -> bool: ...
    async def latest_state(self, turn_id: str) -> AgentState | None: ...
    async def delete(self, turn_id: str) -> None: ...


class LangGraphCheckpointStore:
    def __init__(self, saver: BaseCheckpointSaver[str]) -> None:
        self._saver = saver
        self._unreadable: set[str] = set()

    async def checkpoint_turn_ids(self) -> frozenset[str] | None:
        """Return a complete small inventory, or None to request per-Turn checks."""
        saver = self._saver
        if not isinstance(saver, AsyncSqliteSaver):
            return None
        try:
            # alist normally deserializes graph channels and pending writes. Use
            # a dedicated serializer without changing the live saver's settings.
            # Serialize access to its connection and drain the bounded iterator.
            async with saver.lock:
                index = AsyncSqliteSaver(saver.conn, serde=_SkipCheckpointPayloads())
                return await _checkpoint_inventory(index)
        except (ValueError, TypeError, KeyError, EOFError, NotImplementedError):
            if not await self.health():
                raise CheckpointUnavailable from None
            return None
        except Exception:
            raise CheckpointUnavailable from None

    async def _read(self, turn_id: str) -> CheckpointTuple | None:
        try:
            checkpoint = await self._saver.aget_tuple(_config(turn_id))
        except (ValueError, TypeError, KeyError, EOFError, NotImplementedError):
            # A disconnected SQLite driver can also raise ValueError. Only
            # isolate decoding errors when a separate read still works.
            if not await self.health():
                raise CheckpointUnavailable from None
            self._unreadable.add(turn_id)
            raise CheckpointUnreadable(turn_id) from None
        except Exception:
            raise CheckpointUnavailable from None
        self._unreadable.discard(turn_id)
        return checkpoint

    async def exists(self, turn_id: str) -> bool:
        return await self._read(turn_id) is not None

    async def latest_state(self, turn_id: str) -> AgentState | None:
        checkpoint = await self._read(turn_id)
        if checkpoint is None:
            return None
        try:
            values = checkpoint.checkpoint["channel_values"]
            if not isinstance(values, dict):
                raise TypeError("checkpoint channel values must be a mapping")
            keys = frozenset(values)
            if not _LEGACY_AGENT_STATE_KEYS.issubset(keys):
                raise ValueError("checkpoint is missing AgentState channels")
            unexpected = keys - _AGENT_STATE_KEY_SET
            if any(
                not isinstance(key, str) or not key.startswith("branch:to:")
                for key in unexpected
            ):
                raise ValueError("checkpoint contains an unknown public channel")
            projected = {key: values[key] for key in _AGENT_STATE_KEYS if key in values}
            projected.setdefault("citations", [])
            projected.setdefault("web_requests", 0)
            return validate_agent_state(projected)
        except (KeyError, TypeError, ValueError) as error:
            raise CheckpointCorrupt(turn_id) from error

    async def delete(self, turn_id: str) -> None:
        if turn_id in self._unreadable:
            raise CheckpointCleanupPending(turn_id)
        try:
            await self._saver.adelete_thread(turn_id)
        except Exception:
            if not await self.health():
                raise CheckpointUnavailable from None
            raise CheckpointCleanupPending(turn_id) from None

    async def health(self) -> bool:
        try:
            await self._saver.aget_tuple(_config("__awesome_health__"))
        except Exception:
            return False
        return True


def _config(turn_id: str) -> RunnableConfig:
    return {"configurable": {"thread_id": turn_id, "checkpoint_ns": ""}}


@asynccontextmanager
async def sqlite_checkpoint_saver(
    path: Path,
) -> AsyncIterator[AsyncSqliteSaver]:
    database_path = path.expanduser().resolve()
    database_path.parent.mkdir(parents=True, exist_ok=True)
    async with AsyncSqliteSaver.from_conn_string(str(database_path)) as saver:
        yield saver
