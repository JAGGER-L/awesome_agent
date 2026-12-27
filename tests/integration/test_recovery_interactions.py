from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import sqlite3
import stat
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.runtime import Runtime

from awesome_agent.agent import AgentRuntimeContext, AgentState, new_agent_state
from awesome_agent.agent.nodes import execute_one_tool
from awesome_agent.application import composition
from awesome_agent.application.change_scope import ChangeScope
from awesome_agent.application.command_results import (
    DiffCommandPayload,
    StatusCommandPayload,
)
from awesome_agent.application.commands import CommandIntent, CommandName
from awesome_agent.application.contracts import ProductErrorCode, ThreadReadQuery
from awesome_agent.application.facade import LocalApplication
from awesome_agent.config import BudgetConfig, TurnConfig, UserConfigWriter
from awesome_agent.context import calculate_context_budget, estimate_messages
from awesome_agent.conversation import ConversationService, Turn, TurnStatus
from awesome_agent.core.changes import ChangeJournal, FileChangeKind, FileNodeType
from awesome_agent.core.changes.ports import PendingMutation
from awesome_agent.core.events import (
    CollectingEventSink,
    EventType,
    InteractionRequiredPayload,
    InteractionResolvedPayload,
    WarningPayload,
)
from awesome_agent.core.tools import (
    ToolActivityDraft,
    ToolErrorCode,
    ToolExecutionOrigin,
    ToolRequest,
    ToolResult,
    ToolStatus,
)
from awesome_agent.core.tools.permissions import ToolApprovalDecision
from awesome_agent.core.workspace import WorkspaceTrustService, resolve_workspace
from awesome_agent.memory import LocalMemoryService, MemoryScope
from awesome_agent.modeling import (
    AssistantMessage,
    SystemMessage,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from awesome_agent.paths import AwesomePaths
from awesome_agent.protocol.jsonrpc import JsonRpcDispatcher
from awesome_agent.storage import ApplicationSQLite
from awesome_agent.storage.changes import FileChangeBlobStore, SQLiteChangeSetStore
from awesome_agent.storage.checkpoints import (
    LangGraphCheckpointStore,
    sqlite_checkpoint_saver,
)
from awesome_agent.storage.conversations import SQLiteConversationRepositories
from awesome_agent.storage.trust import SQLiteWorkspaceTrustStore
from awesome_agent.version import PRODUCT_VERSION
from awesome_agent.web import (
    WebFetchRequest,
    WebFetchResponse,
    WebSearchRequest,
    WebSearchResponse,
)


class CompletingRecoveryGraph:
    def __init__(self, states: dict[str, AgentState]) -> None:
        self._states = states
        self.calls: list[str] = []

    async def ainvoke(
        self,
        state: AgentState | None,
        config: dict[str, Any],
        *,
        context: object,
    ) -> AgentState:
        del context
        assert state is None
        turn_id = cast(str, config["configurable"]["thread_id"])
        self.calls.append(turn_id)
        recovered = copy.deepcopy(self._states[turn_id])
        recovered["pending_tool_calls"] = []
        recovered["next_tool_index"] = 0
        recovered["tool_results"] = []
        recovered["final_answer"] = f"recovered {turn_id}"
        recovered["termination_reason"] = "completed"
        return recovered


class BlockingRecoveryEventSink(CollectingEventSink):
    def __init__(self) -> None:
        super().__init__()
        self.recovery_emitted = asyncio.Event()
        self.release = asyncio.Event()

    async def emit(self, event: Any) -> None:
        await super().emit(event)
        if (
            isinstance(event.payload, InteractionRequiredPayload)
            and event.payload.interaction_kind == "recovery_decision"
        ):
            self.recovery_emitted.set()
            await self.release.wait()


class TurnCompletionBarrierSink(CollectingEventSink):
    def __init__(self) -> None:
        super().__init__()
        self.turn_completion_published = asyncio.Event()

    async def emit(self, event: Any) -> None:
        await super().emit(event)
        if event.event_type is EventType.TURN_COMPLETED:
            self.turn_completion_published.set()


class BlockingOperationStartedSink(CollectingEventSink):
    def __init__(self) -> None:
        super().__init__()
        self.operation_started = asyncio.Event()
        self.release = asyncio.Event()

    async def emit(self, event: Any) -> None:
        if event.event_type is EventType.OPERATION_STARTED:
            self.operation_started.set()
            await self.release.wait()
        await super().emit(event)


class FailOnceOnRecoveryResolvedSink(CollectingEventSink):
    def __init__(self) -> None:
        super().__init__()
        self.failed = False

    async def emit(self, event: Any) -> None:
        if (
            not self.failed
            and isinstance(event.payload, InteractionResolvedPayload)
            and event.payload.decision == "retry"
        ):
            self.failed = True
            raise RuntimeError("recovery resolution delivery failed")
        await super().emit(event)


class FailRecoveryResolvedSink(CollectingEventSink):
    def __init__(self, *, failures: int) -> None:
        super().__init__()
        self.failures_remaining = failures
        self.resolution_attempt_ids: list[str] = []

    async def emit(self, event: Any) -> None:
        if (
            isinstance(event.payload, InteractionResolvedPayload)
            and event.payload.decision == "retry"
        ):
            self.resolution_attempt_ids.append(event.payload.interaction_id)
            if self.failures_remaining > 0:
                self.failures_remaining -= 1
                raise RuntimeError("recovery resolution delivery failed")
        await super().emit(event)


class BlockingRecoveryResolvedSink(CollectingEventSink):
    def __init__(self) -> None:
        super().__init__()
        self.resolution_started = asyncio.Event()
        self.release = asyncio.Event()

    async def emit(self, event: Any) -> None:
        if (
            isinstance(event.payload, InteractionResolvedPayload)
            and event.payload.decision == "retry"
        ):
            self.resolution_started.set()
            await self.release.wait()
        await super().emit(event)


class FailOnceOnAbortResolvedSink(CollectingEventSink):
    def __init__(self) -> None:
        super().__init__()
        self.failed = False

    async def emit(self, event: Any) -> None:
        if (
            not self.failed
            and isinstance(event.payload, InteractionResolvedPayload)
            and event.payload.decision == "abort"
        ):
            self.failed = True
            raise RuntimeError("abort resolution delivery failed")
        await super().emit(event)


class BlockingOnceOnAbortResolvedSink(CollectingEventSink):
    def __init__(self) -> None:
        super().__init__()
        self.resolution_started = asyncio.Event()
        self.release = asyncio.Event()
        self.blocked = False

    async def emit(self, event: Any) -> None:
        if (
            not self.blocked
            and isinstance(event.payload, InteractionResolvedPayload)
            and event.payload.decision == "abort"
        ):
            self.blocked = True
            self.resolution_started.set()
            await self.release.wait()
        await super().emit(event)


class FailNextRecoveryRequiredSink(CollectingEventSink):
    def __init__(self, *, failures: int) -> None:
        super().__init__()
        self.failures_remaining = failures
        self.required_attempt_ids: list[str] = []

    async def emit(self, event: Any) -> None:
        if (
            isinstance(event.payload, InteractionRequiredPayload)
            and event.payload.interaction_kind == "recovery_decision"
        ):
            self.required_attempt_ids.append(event.payload.interaction_id)
            if len(self.required_attempt_ids) > 1 and self.failures_remaining > 0:
                self.failures_remaining -= 1
                raise RuntimeError("next recovery delivery failed")
        await super().emit(event)


class BlockingNextRecoveryRequiredSink(CollectingEventSink):
    def __init__(self) -> None:
        super().__init__()
        self.required_attempts = 0
        self.next_required_started = asyncio.Event()
        self.next_interaction_id: str | None = None

    async def emit(self, event: Any) -> None:
        if (
            isinstance(event.payload, InteractionRequiredPayload)
            and event.payload.interaction_kind == "recovery_decision"
        ):
            self.required_attempts += 1
            if self.required_attempts == 2:
                self.next_interaction_id = event.payload.interaction_id
                self.next_required_started.set()
                await asyncio.Event().wait()
        await super().emit(event)


def _success_value(frame: dict[str, Any] | None) -> dict[str, Any]:
    assert frame is not None
    result = frame["result"]
    assert result["ok"] is True
    return cast(dict[str, Any], result["value"])


async def _freeze_context(
    state: AgentState,
    turn: Turn,
    backend: composition._LocalApplicationBackend,
) -> None:
    content = "inspect"
    product = SystemMessage(
        content="[product_instructions:product]\nproduct policy",
    )
    current = UserMessage(
        content=f"[current_input:{turn.user_entry_id}]\n{content}",
    )
    state["messages"] = [
        product.model_dump(mode="json"),
        current.model_dump(mode="json"),
    ]
    state["context_manifest"] = [
        {
            "kind": "product_instructions",
            "source_id": "product",
            "order": 0,
            "estimated_tokens": estimate_messages((product,)),
            "truncated": False,
            "content_hash": hashlib.sha256(b"product policy").hexdigest(),
            "covered_sequence_start": None,
            "covered_sequence_end": None,
        },
        {
            "kind": "current_input",
            "source_id": turn.user_entry_id,
            "order": 1,
            "estimated_tokens": estimate_messages((current,)),
            "truncated": False,
            "content_hash": hashlib.sha256(content.encode()).hexdigest(),
            "covered_sequence_start": None,
            "covered_sequence_end": None,
        },
    ]
    state["context_estimated_tokens"] = estimate_messages((product, current))
    state["context_effective_limit"] = calculate_context_budget(
        turn.budgets.total_context_tokens,
        turn.budgets.total_context_tokens,
    ).effective_input_limit
    await backend._conversation.store_context_manifest(
        turn.id,
        tuple(state["context_manifest"]),
    )


async def _store_checkpoint(
    backend: composition._LocalApplicationBackend,
    *,
    name: str,
    tool_name: str | None = None,
    arguments_json: str = "{}",
) -> tuple[Turn, AgentState]:
    thread = await backend._conversation.create_thread(
        backend._workspace.key,
        name,
        current_model="deepseek/deepseek-v4-flash",
    )
    config: TurnConfig = backend._turn_config(thread)
    turn = await backend._conversation.begin_turn(
        thread.id,
        "inspect",
        config,
        client_message_id=f"client_{name}",
    )
    state = new_agent_state(
        thread_id=thread.id,
        turn_id=turn.id,
        workspace_key=backend._workspace.key,
        provider=turn.provider,
        model=turn.model,
        thinking_enabled=turn.thinking_enabled,
    )
    state["usage"] = {"input_tokens": 2, "output_tokens": 1}
    state["model_calls"] = 1
    await _freeze_context(state, turn, backend)
    if tool_name is not None:
        call = ToolCall(
            call_id=f"call_{name}",
            name=tool_name,
            arguments_json=arguments_json,
        )
        assistant = AssistantMessage(tool_calls=(call,))
        state["pending_tool_calls"] = [call.model_dump(mode="json")]
        state["messages"].append(assistant.model_dump(mode="json"))
        state["context_estimated_tokens"] += estimate_messages((assistant,))
    checkpoint = empty_checkpoint()
    checkpoint["channel_values"] = dict(state)
    saver = backend._saver
    assert saver is not None
    checkpoint_config: RunnableConfig = {
        "configurable": {"thread_id": turn.id, "checkpoint_ns": ""}
    }
    await saver.aput(checkpoint_config, checkpoint, {}, {})
    return turn, state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["empty", "residue", "pages", "overflow", "unreadable"]
)
async def test_activation_limits_checkpoint_probes_without_skipping_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    home, workspace, _, _ = await _seed_recovery_application(tmp_path, tool_names=())
    database = ApplicationSQLite(home / "state" / "application.db")
    await database.initialize()
    try:
        conversation = ConversationService(
            store=SQLiteConversationRepositories(database)
        )
        key = resolve_workspace(workspace).key
        own = await conversation.create_thread(key)
        other = await conversation.create_thread("other_workspace")
        config = TurnConfig(
            provider="deepseek",
            model="deepseek/deepseek-v4-flash",
            budgets=BudgetConfig(),
        )
        terminal = []
        for i in range(12):
            turn = await conversation.begin_turn(
                own.id, "question", config, client_message_id=f"client_q{i}"
            )
            await conversation.fail_turn(turn.id, "test_failure")
            terminal.append(turn.id)
        foreign = await conversation.begin_turn(
            other.id, "question", config, client_message_id="client_other"
        )
        await conversation.fail_turn(foreign.id, "test_failure")
    finally:
        await database.aclose()
    if mode != "empty":
        async with sqlite_checkpoint_saver(home / "state" / "checkpoints.db") as saver:
            for turn_id in [
                terminal[0],
                foreign.id,
                *([terminal[-1]] * {"pages": 24, "overflow": 140}.get(mode, 1)),
            ]:
                await saver.aput(
                    {"configurable": {"thread_id": turn_id, "checkpoint_ns": ""}},
                    empty_checkpoint(),
                    {},
                    {},
                )

    events: list[str] = []
    probed: list[str] = []
    reads: list[str] = []
    original_reconcile = ChangeScope.reconcile
    original_exists = LangGraphCheckpointStore.exists
    original_read = ConversationService.read_thread
    original_list = AsyncSqliteSaver.alist

    async def journal(scope: ChangeScope) -> None:
        await original_reconcile(scope)
        events.append("journal")

    async def scan(
        saver: AsyncSqliteSaver, *args: Any, **kw: Any
    ) -> AsyncIterator[Any]:
        events.append("inventory")
        assert 0 < kw["limit"] < 24
        if mode == "unreadable":
            raise ValueError("unreadable metadata")
        async for item in original_list(saver, *args, **kw):
            yield item

    async def exists(store: LangGraphCheckpointStore, turn_id: str) -> bool:
        probed.append(turn_id)
        return await original_exists(store, turn_id)

    async def read(service: ConversationService, thread_id: str) -> Any:
        reads.append(thread_id)
        return await original_read(service, thread_id)

    with monkeypatch.context() as scoped:
        scoped.setattr(ChangeScope, "reconcile", journal)
        scoped.setattr(AsyncSqliteSaver, "alist", scan)
        scoped.setattr(LangGraphCheckpointStore, "exists", exists)
        scoped.setattr(ConversationService, "read_thread", read)
        app, backend, _ = await _restart_with_graph(
            home, workspace, CompletingRecoveryGraph({}), CollectingEventSink(), scoped
        )
        try:
            assert events[:2] == ["journal", "inventory"]
            assert events.count("journal") == 1
            if mode in {"pages", "overflow"}:
                assert 1 < events.count("inventory") <= 16
            else:
                assert events.count("inventory") == 1
            assert not reads
            if mode == "empty":
                assert not probed
            else:
                assert foreign.id not in probed
                if mode in {"residue", "pages"}:
                    assert probed == [terminal[0], terminal[-1]]
                else:
                    assert probed == terminal
                store = backend._checkpoints
                assert store is not None
                assert not await original_exists(store, terminal[0])
                assert not await original_exists(store, terminal[-1])
                assert await original_exists(store, foreign.id)
        finally:
            await app.shutdown()


@pytest.mark.asyncio
async def test_local_checkpoint_read_failure_is_retained_and_does_not_hide_next_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workspace, [healthy, bad], states = await _seed_recovery_application(
        tmp_path, tool_names=(None, "write_file")
    )
    graph = CompletingRecoveryGraph(states)
    original = AsyncSqliteSaver.aget_tuple
    delete = AsyncSqliteSaver.adelete_thread
    attempts: list[str] = []

    async def read_one(saver: AsyncSqliteSaver, config: RunnableConfig) -> Any:
        if config.get("configurable", {}).get("thread_id") == bad.id:
            raise ValueError("private-decode-detail")
        return await original(saver, config)

    async def delete_one(saver: AsyncSqliteSaver, thread_id: str) -> None:
        attempts.append(thread_id)
        if thread_id == bad.id:
            raise RuntimeError("private-delete-detail")
        await delete(saver, thread_id)

    monkeypatch.setattr(AsyncSqliteSaver, "aget_tuple", read_one)
    monkeypatch.setattr(AsyncSqliteSaver, "adelete_thread", delete_one)
    for phase in ("unreadable", "terminal", "delete_failed", "cleaned", "settled"):
        if phase == "delete_failed":
            monkeypatch.setattr(AsyncSqliteSaver, "aget_tuple", original)
        if phase == "cleaned":
            monkeypatch.setattr(AsyncSqliteSaver, "adelete_thread", delete)
        sink = CollectingEventSink()
        application, backend, _ = await _restart_with_graph(
            home, workspace, graph, sink, monkeypatch
        )
        try:
            [required] = _recovery_events(sink)
            assert required.turn_id == healthy.id
            [record] = (await backend._conversation.read_thread(bad.thread_id)).turns
            assert record.status is TurnStatus.FAILED
            assert record.error_code == "checkpoint_corrupt"
            assert record.assistant_entry_id is None
            saver = cast(AsyncSqliteSaver, backend._saver)
            raw = await original(
                saver, {"configurable": {"thread_id": bad.id, "checkpoint_ns": ""}}
            )
            retained = phase not in {"cleaned", "settled"}
            assert (raw is not None) is retained
            warnings = [
                e.payload
                for e in sink.events
                if isinstance(e.payload, WarningPayload)
                and e.payload.code == "checkpoint_cleanup_pending"
            ]
            assert bool(warnings) is retained
            assert "private-" not in repr(sink.events)
            assert not graph.calls
        finally:
            await application.shutdown()
    assert attempts == [bad.id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        sqlite3.OperationalError("locked"),
        OSError("unavailable"),
        ValueError("no connection"),
    ],
)
async def test_unavailable_checkpoint_store_blocks_activation_without_losing_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
) -> None:
    home, workspace, [turn], states = await _seed_recovery_application(
        tmp_path, tool_names=("write_file",)
    )
    graph = CompletingRecoveryGraph(states)
    sink = CollectingEventSink()
    monkeypatch.setattr(composition, "compile_agent_graph", lambda saver: graph)
    application = await composition.compose_local_application(
        home=home,
        workspace=workspace,
        event_sink=sink,
        environ={"DEEPSEEK_API_KEY": "test-key"},
        gateway_factory=lambda provider, model: cast(Any, object()),
    )
    backend = cast(composition._LocalApplicationBackend, application._backend)

    async def unavailable(*args: object, **kwargs: object) -> Any:
        raise failure

    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(AsyncSqliteSaver, "aget_tuple", unavailable)
            reply = await application.initialize()
            assert not reply.ok and reply.error is not None
            assert (
                reply.error.code.value == "state_unavailable" and reply.error.retryable
            )
            assert "checkpoint" in reply.error.message.lower()
            assert backend._runtime is None
            assert not _recovery_events(sink)
        assert (await application.initialize()).ok
        [required] = _recovery_events(sink)
        assert required.turn_id == turn.id
        [record] = (await backend._conversation.read_thread(turn.thread_id)).turns
        assert record.status is TurnStatus.IN_PROGRESS
        assert backend._checkpoints is not None
        assert await backend._checkpoints.exists(turn.id)
        assert not graph.calls
    finally:
        await application.shutdown()


async def _seed_recovery_application(
    tmp_path: Path,
    *,
    tool_names: tuple[str | None, ...],
    arguments_json: str = "{}",
) -> tuple[Path, Path, list[Turn], dict[str, AgentState]]:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    database = ApplicationSQLite(home / "state" / "application.db")
    await database.initialize()
    try:
        await WorkspaceTrustService(SQLiteWorkspaceTrustStore(database)).accept(
            resolve_workspace(workspace)
        )
    finally:
        await database.aclose()
    first = await composition.compose_local_application(
        home=home,
        workspace=workspace,
        event_sink=CollectingEventSink(),
        environ={"DEEPSEEK_API_KEY": "test-key"},
        gateway_factory=lambda provider, model: cast(Any, object()),
    )
    assert (await first.initialize()).ok is True
    backend = cast(composition._LocalApplicationBackend, first._backend)
    turns: list[Turn] = []
    states: dict[str, AgentState] = {}
    for index, tool_name in enumerate(tool_names, start=1):
        turn, state = await _store_checkpoint(
            backend,
            name=f"recovery_{index}",
            arguments_json=arguments_json,
            tool_name=tool_name,
        )
        turns.append(turn)
        states[turn.id] = state
    assert (await first.shutdown()).ok is True
    return home, workspace, turns, states


class ApprovalQueueSink(CollectingEventSink):
    def __init__(self) -> None:
        super().__init__()
        self.approvals: asyncio.Queue[str] = asyncio.Queue()

    async def emit(self, event: Any) -> None:
        await super().emit(event)
        if (
            isinstance(event.payload, InteractionRequiredPayload)
            and event.payload.interaction_kind == "tool_approval"
        ):
            self.approvals.put_nowait(event.payload.interaction_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["approved", "applied", "cancel"])
async def test_memory_recovery_requires_new_approval_or_rejects_a_stale_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    paths = AwesomePaths.from_home(tmp_path / "home")
    UserConfigWriter(paths.config_file).update(
        lambda current: current.model_copy(
            update={
                "memory": current.memory.model_copy(update={"local_file_memory": True})
            }
        )
    )
    content = "Prefer short feedback."
    payload = json.dumps(
        {
            "scope": "user",
            "content": content,
            "expected_hash": hashlib.sha256(b"").hexdigest(),
        }
    )
    home, workspace, [turn], states = await _seed_recovery_application(
        tmp_path, tool_names=("memory_add",), arguments_json=payload
    )
    service = LocalMemoryService(
        paths=paths, workspace_key=resolve_workspace(workspace).key, enabled=True
    )
    if phase == "applied":
        # The file made it to disk before the corresponding tool response.
        service.add(
            MemoryScope.USER,
            content,
            expected_hash=service.snapshot(MemoryScope.USER).content_hash,
        )
    results: list[ToolResult] = []

    class ReviewGraph(CompletingRecoveryGraph):
        async def ainvoke(
            self, state: AgentState | None, config: dict[str, Any], *, context: object
        ) -> AgentState:
            step = await execute_one_tool(
                self._states[turn.id],
                Runtime(context=cast(AgentRuntimeContext, context)),
            )
            results.append(ToolResult.model_validate(step["tool_results"][-1]))
            return await super().ainvoke(state, config, context=context)

    graph = ReviewGraph(states)
    sink = ApprovalQueueSink()
    application, backend, _ = await _restart_with_graph(
        home, workspace, graph, sink, monkeypatch
    )
    try:
        [recovery] = _recovery_events(sink)
        assert recovery.payload.choices[0].decision == "abort"
        assert (
            await application.respond_interaction(
                recovery.payload.interaction_id, "retry"
            )
        ).ok
        assert backend._runtime is not None
        operation = next(
            event.operation_id
            for event in sink.events
            if event.event_type is EventType.OPERATION_STARTED
        )
        assert operation
        if phase != "applied":
            approval = await asyncio.wait_for(sink.approvals.get(), 5)
            notice = next(
                event.payload
                for event in sink.events
                if isinstance(event.payload, InteractionRequiredPayload)
                and event.payload.interaction_id == approval
            )
            assert approval != recovery.payload.interaction_id
            assert (
                notice.capability == "memory.write"
                and notice.choices[0].decision == "deny"
            )
            assert content in notice.target
            assert not service.list(MemoryScope.USER)
            if phase == "cancel":
                assert (await application.cancel_operation(operation)).ok
            else:
                assert (
                    await application.respond_interaction(approval, "allow_once")
                ).ok
        waiting = backend._runtime.turns.wait(operation)
        if phase == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(waiting, 5)
        else:
            await asyncio.wait_for(waiting, 5)
        assert sink.approvals.empty()
        view = await backend._conversation.read_thread(turn.thread_id)
        assert content not in repr(view.tool_activities)
        if phase == "cancel":
            late = await application.respond_interaction(approval, "allow_once")
            assert late.ok and late.value is not None
            assert not late.value.accepted and late.value.status == "not_found"
            assert view.turns[0].status is TurnStatus.CANCELLED
            assert not service.list(MemoryScope.USER)
        else:
            [result] = results
            if phase == "applied":
                assert (
                    result.error and result.error.code is ToolErrorCode.MEMORY_CONFLICT
                )
            else:
                assert result.status is ToolStatus.SUCCESS
            assert [e.content for e in service.list(MemoryScope.USER)] == [content]
    finally:
        await application.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["web_search", "web_fetch"])
@pytest.mark.parametrize(
    ("limit", "phase", "decision"),
    [
        (0, "before", "retry"),
        (1, "before", "retry"),
        (1, "deny", "abort"),
        (1, "reserved", "retry"),
        (1, "sent", "retry"),
        (1, "returned", "retry"),
        (1, "sent", "abort"),
        (8, "returned", "retry"),
        (8, "sent", "retry"),
        (8, "reserved", "retry"),
        (8, "before", "retry"),
    ],
)
async def test_web_reservation_survives_lagging_checkpoint_and_two_restarts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    limit: int,
    phase: str,
    decision: str,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    paths = AwesomePaths.from_home(home)
    UserConfigWriter(paths.config_file).update(
        lambda current: current.model_copy(
            update={
                "web": current.web.model_copy(update={"enabled": True}),
                "budgets": current.budgets.model_copy(update={"web_requests": limit}),
            }
        )
    )
    database = ApplicationSQLite(paths.application_db)
    await database.initialize()
    try:
        await WorkspaceTrustService(SQLiteWorkspaceTrustStore(database)).accept(
            resolve_workspace(workspace)
        )
    finally:
        await database.aclose()

    sends: list[str] = []
    boundary = "normal"

    class FakeWeb:
        def send(self, tool: str) -> None:
            if boundary == "reserved":
                raise asyncio.CancelledError
            sends.append(tool)
            if boundary == "sent":
                raise asyncio.CancelledError

        async def search(self, request: WebSearchRequest) -> WebSearchResponse:
            self.send("web_search")
            return WebSearchResponse(results=())

        async def fetch(self, request: WebFetchRequest) -> WebFetchResponse:
            self.send("web_fetch")
            return WebFetchResponse(url=request.url, content="body")

    @asynccontextmanager
    async def web_resources(*args: object, **kwargs: object) -> AsyncIterator[FakeWeb]:
        yield FakeWeb()

    monkeypatch.setattr(composition, "managed_tavily_web_client", web_resources)
    environ = {"TAVILY_API_KEY": "test-tavily-key", "DEEPSEEK_API_KEY": "test-key"}
    first = await composition.compose_local_application(
        home=home,
        workspace=workspace,
        event_sink=CollectingEventSink(),
        environ=environ,
        gateway_factory=lambda *_: cast(Any, object()),
    )

    def args(tool: str) -> dict[str, Any]:
        return (
            {"query": "search terms"}
            if tool == "web_search"
            else {"url": "https://example.com/article"}
        )

    prime = max(0, limit - 1)
    try:
        assert (await first.initialize()).ok
        backend = cast(composition._LocalApplicationBackend, first._backend)
        turn, state = await _store_checkpoint(
            backend, name="web", tool_name=name, arguments_json=json.dumps(args(name))
        )
        assert turn.budgets.web_requests == limit
        assert backend._runtime is not None
        runtime = await backend._runtime.turns._runtime_context_factory(
            turn, "operation_attempt", AsyncMock()
        )
        working = copy.deepcopy(state)

        async def attempt(tool: str, call_id: str, *, allow: bool = True) -> ToolResult:
            request = ToolRequest(call_id=call_id, tool_name=tool, arguments=args(tool))
            context = await runtime.tool_context_factory(working, request)
            approved = (
                ToolApprovalDecision.ALLOW_ONCE if allow else ToolApprovalDecision.DENY
            )
            context = replace(
                context, approval_resolver=AsyncMock(return_value=approved)
            )
            result = await runtime.executor.execute(request, context=context)
            working["web_requests"] = context.capability_quotas.used("network.read")
            return result

        for i in range(prime):
            prior = await attempt(
                "web_search" if i % 2 else "web_fetch", f"call_prior_{i}"
            )
            assert prior.status is ToolStatus.SUCCESS
        boundary = phase
        if phase in {"sent", "reserved"}:
            with pytest.raises(asyncio.CancelledError):
                await attempt(name, "call_web")
        elif phase == "returned":
            assert (await attempt(name, "call_web")).status is ToolStatus.SUCCESS
        elif phase == "deny":
            denied = await attempt(name, "call_web", allow=False)
            assert denied.error and denied.error.code is ToolErrorCode.PERMISSION_DENIED
    finally:
        await first.shutdown()

    class RetryGraph(CompletingRecoveryGraph):
        async def ainvoke(
            self, state: AgentState | None, config: dict[str, Any], *, context: object
        ) -> AgentState:
            step = await execute_one_tool(
                self._states[turn.id],
                Runtime(context=cast(AgentRuntimeContext, context)),
            )
            result = ToolResult.model_validate(step["tool_results"][-1])
            if reserved == limit:
                assert (
                    result.error
                    and result.error.code is ToolErrorCode.WEB_REQUEST_BUDGET_EXHAUSTED
                )
            else:
                assert result.status is ToolStatus.SUCCESS
            final = await super().ainvoke(state, config, context=context)
            final["web_requests"] = step["web_requests"]
            return final

    boundary = "normal"
    graph = RetryGraph({turn.id: state})
    initial_sends = prime + int(phase in {"sent", "returned"})
    reserved = prime + int(phase in {"reserved", "sent", "returned"})

    for index in range(2):
        sink = ApprovalQueueSink()
        application, backend, dispatcher = await _restart_with_graph(
            home,
            workspace,
            graph,
            sink,
            monkeypatch,
            environ=environ,
        )
        try:
            [required] = _recovery_events(sink)
            assert required.payload.choices[0].decision == "abort"
            assert "Reserved units" in required.payload.prompt
            assert len(sends) == initial_sends and graph.calls == []
            [persisted] = (
                await backend._conversation.read_thread(turn.thread_id)
            ).turns
            assert persisted.usage.web_requests == reserved
            if index == 0:
                continue
            resolved = _success_value(
                await dispatcher.dispatch(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "interaction.respond",
                        "params": {
                            "interaction_id": required.payload.interaction_id,
                            "decision": decision,
                        },
                    }
                )
            )
            assert resolved["accepted"]
            if decision == "retry":
                operation_id = next(
                    event.operation_id
                    for event in sink.events
                    if event.event_type is EventType.OPERATION_STARTED
                )
                assert operation_id is not None and backend._runtime is not None
                if reserved < limit:
                    approval = await asyncio.wait_for(sink.approvals.get(), 5)
                    assert len(sends) == initial_sends
                    accepted = _success_value(
                        await dispatcher.dispatch(
                            {
                                "jsonrpc": "2.0",
                                "id": 3,
                                "method": "interaction.respond",
                                "params": {
                                    "interaction_id": approval,
                                    "decision": "allow_once",
                                },
                            }
                        )
                    )
                    assert accepted["accepted"]
                await asyncio.wait_for(backend._runtime.turns.wait(operation_id), 5)
                assert sink.approvals.empty()
                assert graph.calls == [turn.id]
            [finalized] = (
                await backend._conversation.read_thread(turn.thread_id)
            ).turns
            extra = int(decision == "retry" and reserved < limit)
            assert len(sends) == initial_sends + extra <= limit
            assert finalized.usage.web_requests == reserved + extra
            assert finalized.status is (
                TurnStatus.COMPLETED if decision == "retry" else TurnStatus.FAILED
            )
        finally:
            await application.shutdown()


@pytest.mark.asyncio
async def test_invalid_live_budget_rejects_retry_without_discarding_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workspace, [turn], states = await _seed_recovery_application(
        tmp_path, tool_names=("write_file",)
    )
    graph = CompletingRecoveryGraph(states)
    for total in (36410, 262144):
        (home / "config.yaml").write_text(
            f"version: 2\nbudgets:\n  total_context_tokens: {total}\n", encoding="utf-8"
        )
        sink = CollectingEventSink()
        app, backend, _ = await _restart_with_graph(
            home, workspace, graph, sink, monkeypatch
        )
        try:
            [required] = _recovery_events(sink)
            assert required.turn_id == turn.id
            if total == 36410:
                denied = await app.respond_interaction(
                    required.payload.interaction_id, "retry"
                )
                assert (
                    denied.error
                    and denied.error.code is ProductErrorCode.CONFIGURATION_INVALID
                )
                assert backend._checkpoints and await backend._checkpoints.exists(
                    turn.id
                )
                current = (await app.get_state()).value
                assert (
                    current
                    and current.pending_interaction_id
                    == required.payload.interaction_id
                )
            else:
                assert (
                    await app.respond_interaction(
                        required.payload.interaction_id, "abort"
                    )
                ).ok
            assert not graph.calls
        finally:
            await app.shutdown()


async def _interrupt_change(
    home: Path, workspace: Path, turn: Turn, state: AgentState, phase: str
) -> str:
    root = home / "state"
    database = ApplicationSQLite(root / "application.db")
    await database.initialize()
    try:
        store = SQLiteChangeSetStore(database)
        blobs = FileChangeBlobStore(root / "change-journal")
        identity = resolve_workspace(workspace)
        journal = ChangeJournal(store, blobs, identity)
        change = await journal.begin(
            session_id="session_recovery", turn_id=turn.id, workspace=identity
        )
        path = workspace / "sample.txt"
        path.write_bytes(b"old")
        mode = stat.S_IMODE(path.stat().st_mode)
        before, after = blobs.put(b"old"), blobs.put(b"new")
        await store.save_pending(
            PendingMutation(
                id="operation_pending",
                change_set_id=change.id,
                workspace_key=identity.key,
                relative_path="sample.txt",
                kind=FileChangeKind.UPDATED,
                node_type=FileNodeType.FILE,
                before_hash=before,
                before_blob=before,
                before_mode=mode,
                intended_after_hash=after,
                intended_after_blob=after,
                intended_after_mode=mode,
                created_at=datetime.now(UTC),
            )
        )
        if phase == "intent":
            return change.id
        path.write_bytes(b"other" if phase == "conflict" else b"new")
        if phase in {"written", "conflict"}:
            return change.id
        await journal.reconcile_pending()
        if phase == "recorded":
            return change.id
        repositories = SQLiteConversationRepositories(database)
        await repositories.finalize(
            ToolActivityDraft(
                thread_id=turn.thread_id,
                turn_id=turn.id,
                operation_id="operation_agent",
                call_id="call_recovery_1",
                origin=ToolExecutionOrigin.AGENT,
                tool_name="edit_file",
                outcome="success",
                change_set_id=change.id,
                duration_ms=1,
            )
        )
        if phase == "audited":
            return change.id
        result = ToolResult(
            call_id="call_recovery_1",
            tool_name="edit_file",
            status=ToolStatus.SUCCESS,
            content="edited",
        )
        message = ToolResultMessage(call_id=result.call_id, content=result.content)
        state["tool_calls"] = 1
        state["next_tool_index"] = 1
        state["tool_results"] = [result.model_dump(mode="json")]
        state["messages"].append(message.model_dump(mode="json"))
        state["context_estimated_tokens"] += estimate_messages((message,))
        async with sqlite_checkpoint_saver(root / "checkpoints.db") as saver:
            checkpoint = empty_checkpoint()
            checkpoint["channel_values"] = dict(state)
            await saver.aput(
                {"configurable": {"thread_id": turn.id, "checkpoint_ns": ""}},
                checkpoint,
                {},
                {},
            )
        if phase == "terminal":
            await ConversationService(store=repositories).fail_turn(
                turn.id, "interrupted"
            )
        return change.id
    finally:
        await database.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phase", ["intent", "written", "recorded", "audited", "checkpointed", "terminal"]
)
async def test_journal_evidence_survives_restart_without_claiming_tool_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    home, workspace, [turn], states = await _seed_recovery_application(
        tmp_path, tool_names=("edit_file",)
    )
    identifier = await _interrupt_change(home, workspace, turn, states[turn.id], phase)
    graph = CompletingRecoveryGraph(states)
    audited = phase in {"audited", "checkpointed", "terminal"}
    recorded = phase != "intent"
    for restart in range(2):
        sink = CollectingEventSink()
        app, _, _ = await _restart_with_graph(home, workspace, graph, sink, monkeypatch)
        try:
            if phase == "terminal":
                assert not _recovery_events(sink)
            else:
                [event] = _recovery_events(sink)
                prompt = event.payload
                assert prompt.target.count(identifier) == 1
                assert "applied" in prompt.target
                assert ("sample.txt" in prompt.target) is recorded
                assert ("No linked tool activity" in prompt.target) is not audited
                assert "does not undo" in prompt.prompt
                if phase != "checkpointed":
                    assert "edit_file" in prompt.prompt
                    assert prompt.choices[0].decision == "abort"
                else:
                    assert prompt.choices[0].decision == "retry"
                if restart == 1:
                    assert (
                        await app.respond_interaction(prompt.interaction_id, "abort")
                    ).ok
            if restart == 1:
                page = await app.read_thread(ThreadReadQuery(thread_id=turn.thread_id))
                assert page.ok and page.value is not None
                [summary] = page.value.change_sets
                assert (
                    summary.change_set_id == identifier and summary.turn_id == turn.id
                )
                assert summary.operation_id == ("operation_agent" if audited else None)
                assert len(summary.changes) == int(recorded)
                assert len(page.value.view.tool_activities) == int(audited)
                assert (
                    await app.execute_command(
                        CommandIntent(
                            name=CommandName.RESUME, arguments=(turn.thread_id,)
                        )
                    )
                ).ok
                status = await app.execute_command(
                    CommandIntent(name=CommandName.STATUS)
                )
                assert status.value is not None and status.value.kind == "result"
                assert isinstance(status.value.payload, StatusCommandPayload)
                assert status.value.payload.snapshot.changed_file_count == int(recorded)
                diff = await app.execute_command(
                    CommandIntent(name=CommandName.DIFF, arguments=(identifier,))
                )
                assert diff.value is not None and diff.value.kind == "result"
                assert isinstance(diff.value.payload, DiffCommandPayload)
                assert diff.value.payload.change_set_id == identifier
                assert (
                    "sample.txt" if recorded else "No recorded file changes"
                ) in diff.value.payload.content
            assert graph.calls == []
            assert (workspace / "sample.txt").read_bytes() == (
                b"new" if recorded else b"old"
            )
        finally:
            await app.shutdown()


@pytest.mark.asyncio
async def test_pending_conflict_keeps_user_content_across_restarts(
    tmp_path: Path,
) -> None:
    home, workspace, [turn], states = await _seed_recovery_application(
        tmp_path, tool_names=("edit_file",)
    )
    await _interrupt_change(home, workspace, turn, states[turn.id], "conflict")
    for _ in range(2):
        sink = CollectingEventSink()
        app = await composition.compose_local_application(
            home=home, workspace=workspace, event_sink=sink, environ={}
        )
        try:
            boot = await app.initialize()
            assert (
                boot.error is not None
                and boot.error.code is ProductErrorCode.RECOVERY_REQUIRED
            )
            assert not _recovery_events(sink)
            assert (workspace / "sample.txt").read_bytes() == b"other"
        finally:
            await app.shutdown()


@pytest.mark.asyncio
async def test_empty_latest_set_links_only_to_the_earlier_workspace_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, workspace, [turn], states = await _seed_recovery_application(
        tmp_path, tool_names=("edit_file",)
    )
    earlier = await _interrupt_change(
        home, workspace, turn, states[turn.id], "recorded"
    )
    database = ApplicationSQLite(home / "state" / "application.db")
    await database.initialize()
    try:
        store = SQLiteChangeSetStore(database)
        original = await store.get(earlier)
        assert original
        for identifier, key in (
            ("change_other", "foreign"),
            ("change_empty", original.workspace_key),
        ):
            when = datetime.now(UTC)
            await store.save(
                original.model_copy(
                    update={
                        "id": identifier,
                        "workspace_key": key,
                        "files": [],
                        "created_at": when,
                        "sealed_at": when,
                    }
                )
            )
    finally:
        await database.aclose()
    sink = CollectingEventSink()
    app, _, _ = await _restart_with_graph(
        home, workspace, CompletingRecoveryGraph(states), sink, monkeypatch
    )
    try:
        [required] = _recovery_events(sink)
        target = required.payload.target
        assert (
            "change_empty" in target
            and earlier in target
            and "change_other" not in target
        )
        assert (
            await app.respond_interaction(required.payload.interaction_id, "abort")
        ).ok
        page = await app.read_thread(ThreadReadQuery(thread_id=turn.thread_id))
        assert page.value is not None
        assert [c.change_set_id for c in page.value.change_sets] == [
            earlier,
            "change_empty",
        ]
        diff = await app.execute_command(CommandIntent(name=CommandName.DIFF))
        assert diff.value is not None and diff.value.kind == "result"
        assert isinstance(diff.value.payload, DiffCommandPayload)
        assert diff.value.payload.change_set_id == "change_empty"
        assert f"/diff {earlier}" in diff.value.payload.content
        undo = await app.execute_command(CommandIntent(name=CommandName.UNDO))
        assert undo.value is not None and earlier not in undo.value.model_dump_json()
        assert (workspace / "sample.txt").read_bytes() == b"new"
    finally:
        await app.shutdown()


async def _restart_with_graph(
    home: Path,
    workspace: Path,
    graph: CompletingRecoveryGraph,
    sink: CollectingEventSink,
    monkeypatch: pytest.MonkeyPatch,
    *,
    environ: dict[str, str] | None = None,
) -> tuple[LocalApplication, composition._LocalApplicationBackend, JsonRpcDispatcher]:
    monkeypatch.setattr(composition, "compile_agent_graph", lambda saver: graph)
    application = await composition.compose_local_application(
        home=home,
        workspace=workspace,
        event_sink=sink,
        environ=environ or {"DEEPSEEK_API_KEY": "test-key"},
        gateway_factory=lambda provider, model: cast(Any, object()),
    )
    backend = cast(composition._LocalApplicationBackend, application._backend)
    dispatcher = JsonRpcDispatcher(application)
    initialized = await dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocol_version": 5,
                "client_name": "awesome",
                "client_version": PRODUCT_VERSION,
            },
        }
    )
    assert _success_value(initialized)["status"] == "ready"
    return application, backend, dispatcher


def _recovery_events(sink: CollectingEventSink) -> list[Any]:
    return [
        event
        for event in sink.events
        if isinstance(event.payload, InteractionRequiredPayload)
        and event.payload.interaction_kind == "recovery_decision"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name",
    [None, "write_file", "edit_file", "delete", "execute", "mcp.example.change"],
)
async def test_checkpoint_retries_at_most_once_through_application_protocol(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str | None,
) -> None:
    home, workspace, [turn], states = await _seed_recovery_application(
        tmp_path,
        tool_names=(tool_name,),
    )
    sink = CollectingEventSink()
    graph = CompletingRecoveryGraph(states)
    application, backend, dispatcher = await _restart_with_graph(
        home,
        workspace,
        graph,
        sink,
        monkeypatch,
    )
    [required] = _recovery_events(sink)
    assert required.turn_id == turn.id
    assert tuple(choice.decision for choice in required.payload.choices) == (
        ("retry", "abort") if tool_name is None else ("abort", "retry")
    )
    assert required.payload.target == (
        f"unfinished Turn {turn.id}"
        if tool_name is None
        else "uncertain side-effecting tool call"
    )
    state = _success_value(
        await dispatcher.dispatch(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "application.getState",
                "params": {},
            }
        )
    )
    assert state["pending_interaction_id"] == required.payload.interaction_id

    resolved = _success_value(
        await dispatcher.dispatch(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "interaction.respond",
                "params": {
                    "interaction_id": required.payload.interaction_id,
                    "decision": "retry",
                },
            }
        )
    )
    assert resolved == {"accepted": True, "status": "resolved"}
    operation_id = next(
        event.operation_id
        for event in sink.events
        if event.event_type is EventType.OPERATION_STARTED and event.turn_id == turn.id
    )
    assert operation_id is not None
    assert backend._runtime is not None
    await backend._runtime.turns.wait(operation_id)

    stale = _success_value(
        await dispatcher.dispatch(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "interaction.respond",
                "params": {
                    "interaction_id": required.payload.interaction_id,
                    "decision": "retry",
                },
            }
        )
    )
    assert stale["accepted"] is False
    assert stale["status"] == "not_found"
    assert graph.calls == [turn.id]
    assert (await backend._conversation.read_thread(turn.thread_id)).turns[
        0
    ].status is TurnStatus.COMPLETED
    await application.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name",
    ["write_file", "edit_file", "delete", "execute", "mcp.example.change"],
)
async def test_uncertain_side_effecting_checkpoint_aborts_without_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
) -> None:
    home, workspace, [turn], states = await _seed_recovery_application(
        tmp_path,
        tool_names=(tool_name,),
    )
    sink = CollectingEventSink()
    graph = CompletingRecoveryGraph(states)
    application, backend, dispatcher = await _restart_with_graph(
        home,
        workspace,
        graph,
        sink,
        monkeypatch,
    )
    [required] = _recovery_events(sink)
    assert required.turn_id == turn.id
    assert required.payload.target == "uncertain side-effecting tool call"

    aborted = _success_value(
        await dispatcher.dispatch(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "interaction.respond",
                "params": {
                    "interaction_id": required.payload.interaction_id,
                    "decision": "abort",
                },
            }
        )
    )

    assert aborted["accepted"] is True
    recovered = (await backend._conversation.read_thread(turn.thread_id)).turns[0]
    assert recovered.status is TurnStatus.FAILED
    assert recovered.error_code == "recovery_aborted"
    assert backend._checkpoints is not None
    assert await backend._checkpoints.exists(turn.id) is False
    assert graph.calls == []
    assert not any(
        event.event_type is EventType.OPERATION_STARTED for event in sink.events
    )
    await application.shutdown()


@pytest.mark.asyncio
async def test_recovery_queue_presents_one_item_and_rejects_old_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workspace, turns, states = await _seed_recovery_application(
        tmp_path,
        tool_names=(None, "execute"),
    )
    sink = CollectingEventSink()
    graph = CompletingRecoveryGraph(states)
    application, backend, dispatcher = await _restart_with_graph(
        home,
        workspace,
        graph,
        sink,
        monkeypatch,
    )
    [first] = _recovery_events(sink)
    first_id = first.payload.interaction_id

    first_response = _success_value(
        await dispatcher.dispatch(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "interaction.respond",
                "params": {"interaction_id": first_id, "decision": "retry"},
            }
        )
    )
    assert first_response["accepted"] is True
    first_operation_id = next(
        event.operation_id
        for event in sink.events
        if event.event_type is EventType.OPERATION_STARTED
        and event.turn_id == first.turn_id
    )
    assert first_operation_id is not None
    assert backend._runtime is not None
    await backend._runtime.turns.wait(first_operation_id)
    [_, second] = _recovery_events(sink)
    assert second.payload.interaction_id != first_id
    assert second.turn_id != first.turn_id
    interaction_events = [
        event
        for event in sink.events
        if event.event_type
        in {EventType.INTERACTION_REQUIRED, EventType.INTERACTION_RESOLVED}
    ]
    assert [event.event_type for event in interaction_events] == [
        EventType.INTERACTION_REQUIRED,
        EventType.INTERACTION_RESOLVED,
        EventType.INTERACTION_REQUIRED,
    ]

    stale = _success_value(
        await dispatcher.dispatch(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "interaction.respond",
                "params": {"interaction_id": first_id, "decision": "abort"},
            }
        )
    )
    assert stale == {"accepted": False, "status": "not_found"}
    current_state = _success_value(
        await dispatcher.dispatch(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "application.getState",
                "params": {},
            }
        )
    )
    assert current_state["pending_interaction_id"] == second.payload.interaction_id

    _success_value(
        await dispatcher.dispatch(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "interaction.respond",
                "params": {
                    "interaction_id": second.payload.interaction_id,
                    "decision": "abort",
                },
            }
        )
    )
    assert graph.calls == [first.turn_id]
    statuses = {
        turn.id: (await backend._conversation.read_thread(turn.thread_id)).turns[0]
        for turn in turns
    }
    assert statuses[first.turn_id].status is TurnStatus.COMPLETED
    assert statuses[second.turn_id].error_code == "recovery_aborted"
    await application.shutdown()


@pytest.mark.asyncio
async def test_retry_publishes_resolution_before_presenting_next_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workspace, turns, states = await _seed_recovery_application(
        tmp_path,
        tool_names=(None, "execute"),
    )
    sink = TurnCompletionBarrierSink()
    graph = CompletingRecoveryGraph(states)
    application, backend, dispatcher = await _restart_with_graph(
        home,
        workspace,
        graph,
        sink,
        monkeypatch,
    )
    assert backend._runtime is not None
    turn_coordinator = backend._runtime.turns
    resume_unfinished = turn_coordinator.resume_unfinished

    async def delay_response_until_turn_completion(
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        accepted = await resume_unfinished(*args, **kwargs)
        await sink.turn_completion_published.wait()
        return accepted

    monkeypatch.setattr(
        turn_coordinator,
        "resume_unfinished",
        delay_response_until_turn_completion,
    )
    [first] = _recovery_events(sink)

    resolved = _success_value(
        await dispatcher.dispatch(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "interaction.respond",
                "params": {
                    "interaction_id": first.payload.interaction_id,
                    "decision": "retry",
                },
            }
        )
    )
    assert resolved == {"accepted": True, "status": "resolved"}
    operation_id = next(
        event.operation_id
        for event in sink.events
        if event.event_type is EventType.OPERATION_STARTED
        and event.turn_id == first.turn_id
    )
    assert operation_id is not None
    await turn_coordinator.wait(operation_id)

    interaction_events = [
        event
        for event in sink.events
        if event.event_type
        in {EventType.INTERACTION_REQUIRED, EventType.INTERACTION_RESOLVED}
    ]
    assert [event.event_type for event in interaction_events] == [
        EventType.INTERACTION_REQUIRED,
        EventType.INTERACTION_RESOLVED,
        EventType.INTERACTION_REQUIRED,
    ]
    assert interaction_events[0].turn_id == first.turn_id
    assert interaction_events[1].turn_id == first.turn_id
    assert interaction_events[2].turn_id == next(
        turn.id for turn in turns if turn.id != first.turn_id
    )
    second_payload = interaction_events[2].payload
    assert isinstance(second_payload, InteractionRequiredPayload)

    _success_value(
        await dispatcher.dispatch(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "interaction.respond",
                "params": {
                    "interaction_id": second_payload.interaction_id,
                    "decision": "abort",
                },
            }
        )
    )
    await application.shutdown()


@pytest.mark.asyncio
async def test_retry_claim_survives_response_cancellation_without_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workspace, [turn], states = await _seed_recovery_application(
        tmp_path,
        tool_names=(None,),
    )
    sink = BlockingOperationStartedSink()
    graph = CompletingRecoveryGraph(states)
    application, backend, _ = await _restart_with_graph(
        home,
        workspace,
        graph,
        sink,
        monkeypatch,
    )
    [required] = _recovery_events(sink)
    responding = asyncio.create_task(
        backend.resolve_interaction(required.payload.interaction_id, "retry")
    )
    await asyncio.wait_for(sink.operation_started.wait(), timeout=1)

    responding.cancel()
    await asyncio.sleep(0)
    responding.cancel()
    sink.release.set()
    with pytest.raises(asyncio.CancelledError):
        await responding

    operation_events = [
        event
        for event in sink.events
        if event.event_type is EventType.OPERATION_STARTED
    ]
    assert len(operation_events) == 1
    operation_id = operation_events[0].operation_id
    assert operation_id is not None
    assert backend._runtime is not None
    await backend._runtime.turns.wait(operation_id)
    stale = await backend.resolve_interaction(
        required.payload.interaction_id,
        "retry",
    )

    assert stale.accepted is False
    assert stale.status == "not_found"
    assert graph.calls == [turn.id]
    assert (await backend._conversation.read_thread(turn.thread_id)).turns[
        0
    ].status is TurnStatus.COMPLETED
    assert backend._interactions.pending is None
    assert backend._recovery_queue == []
    await application.shutdown()


@pytest.mark.asyncio
async def test_retry_emitter_failure_does_not_replay_claimed_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workspace, turns, states = await _seed_recovery_application(
        tmp_path,
        tool_names=(None, "execute"),
    )
    sink = FailOnceOnRecoveryResolvedSink()
    graph = CompletingRecoveryGraph(states)
    application, backend, _ = await _restart_with_graph(
        home,
        workspace,
        graph,
        sink,
        monkeypatch,
    )
    [first] = _recovery_events(sink)

    resolved = await backend.resolve_interaction(first.payload.interaction_id, "retry")
    assert resolved.accepted is True
    assert sink.failed is True
    operation_id = next(
        event.operation_id
        for event in sink.events
        if event.event_type is EventType.OPERATION_STARTED
        and event.turn_id == first.turn_id
    )
    assert operation_id is not None
    assert backend._runtime is not None
    await backend._runtime.turns.wait(operation_id)

    stale = await backend.resolve_interaction(first.payload.interaction_id, "retry")
    assert stale.accepted is False
    assert stale.status == "not_found"
    assert graph.calls == [first.turn_id]
    [_, second] = _recovery_events(sink)
    interaction_events = [
        event
        for event in sink.events
        if event.event_type
        in {EventType.INTERACTION_REQUIRED, EventType.INTERACTION_RESOLVED}
    ]
    assert [event.event_type for event in interaction_events] == [
        EventType.INTERACTION_REQUIRED,
        EventType.INTERACTION_RESOLVED,
        EventType.INTERACTION_REQUIRED,
    ]
    assert second.turn_id == next(turn.id for turn in turns if turn.id != first.turn_id)
    aborted = await backend.resolve_interaction(
        second.payload.interaction_id,
        "abort",
    )
    assert aborted.accepted is True
    assert graph.calls == [first.turn_id]
    await application.shutdown()


@pytest.mark.asyncio
async def test_continuous_retry_resolution_failure_blocks_next_until_reinitialize(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workspace, turns, states = await _seed_recovery_application(
        tmp_path,
        tool_names=(None, None),
    )
    sink = FailRecoveryResolvedSink(failures=2)
    graph = CompletingRecoveryGraph(states)
    application, backend, _ = await _restart_with_graph(
        home,
        workspace,
        graph,
        sink,
        monkeypatch,
    )
    [first] = _recovery_events(sink)

    with pytest.raises(RuntimeError, match="resolution delivery failed"):
        await backend.resolve_interaction(first.payload.interaction_id, "retry")
    operation_id = next(
        event.operation_id
        for event in sink.events
        if event.event_type is EventType.OPERATION_STARTED
        and event.turn_id == first.turn_id
    )
    assert operation_id is not None
    assert backend._runtime is not None
    await backend._runtime.turns.wait(operation_id)

    assert sink.resolution_attempt_ids == [
        first.payload.interaction_id,
        first.payload.interaction_id,
    ]
    assert backend._recovery_resolution_delivery is not None
    assert backend._interactions.pending is None
    assert _recovery_events(sink) == [first]
    assert graph.calls == [first.turn_id]

    sink.failures_remaining = 0
    initialized = await backend.initialize_application()

    assert initialized.status.value == "ready"
    [_, second] = _recovery_events(sink)
    assert sink.resolution_attempt_ids[-1] == first.payload.interaction_id
    interaction_events = [
        event
        for event in sink.events
        if event.event_type
        in {EventType.INTERACTION_REQUIRED, EventType.INTERACTION_RESOLVED}
    ]
    assert [event.event_type for event in interaction_events] == [
        EventType.INTERACTION_REQUIRED,
        EventType.INTERACTION_RESOLVED,
        EventType.INTERACTION_REQUIRED,
    ]
    assert second.turn_id == next(turn.id for turn in turns if turn.id != first.turn_id)
    assert (
        await backend.resolve_interaction(first.payload.interaction_id, "retry")
    ).status == "not_found"
    await backend.resolve_interaction(second.payload.interaction_id, "abort")
    await application.shutdown()


@pytest.mark.asyncio
async def test_retry_resolution_cancellation_releases_next_without_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workspace, turns, states = await _seed_recovery_application(
        tmp_path,
        tool_names=(None, "execute"),
    )
    sink = BlockingRecoveryResolvedSink()
    graph = CompletingRecoveryGraph(states)
    application, backend, _ = await _restart_with_graph(
        home,
        workspace,
        graph,
        sink,
        monkeypatch,
    )
    [first] = _recovery_events(sink)
    responding = asyncio.create_task(
        backend.resolve_interaction(first.payload.interaction_id, "retry")
    )
    await asyncio.wait_for(sink.resolution_started.wait(), timeout=1)

    responding.cancel()
    await asyncio.sleep(0)
    responding.cancel()
    sink.release.set()
    with pytest.raises(asyncio.CancelledError):
        await responding
    operation_id = next(
        event.operation_id
        for event in sink.events
        if event.event_type is EventType.OPERATION_STARTED
        and event.turn_id == first.turn_id
    )
    assert operation_id is not None
    assert backend._runtime is not None
    await backend._runtime.turns.wait(operation_id)

    stale = await backend.resolve_interaction(first.payload.interaction_id, "retry")
    assert stale.accepted is False
    assert stale.status == "not_found"
    assert graph.calls == [first.turn_id]
    [_, second] = _recovery_events(sink)
    interaction_events = [
        event
        for event in sink.events
        if event.event_type
        in {EventType.INTERACTION_REQUIRED, EventType.INTERACTION_RESOLVED}
    ]
    assert [event.event_type for event in interaction_events] == [
        EventType.INTERACTION_REQUIRED,
        EventType.INTERACTION_RESOLVED,
        EventType.INTERACTION_REQUIRED,
    ]
    assert second.turn_id == next(turn.id for turn in turns if turn.id != first.turn_id)
    aborted = await backend.resolve_interaction(
        second.payload.interaction_id,
        "abort",
    )
    assert aborted.accepted is True
    assert graph.calls == [first.turn_id]
    await application.shutdown()


@pytest.mark.asyncio
async def test_abort_resolution_failure_once_advances_without_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workspace, turns, states = await _seed_recovery_application(
        tmp_path,
        tool_names=(None, None),
    )
    sink = FailOnceOnAbortResolvedSink()
    graph = CompletingRecoveryGraph(states)
    application, backend, _ = await _restart_with_graph(
        home,
        workspace,
        graph,
        sink,
        monkeypatch,
    )
    [first] = _recovery_events(sink)

    resolved = await backend.resolve_interaction(
        first.payload.interaction_id,
        "abort",
    )

    assert resolved.accepted is True
    assert sink.failed is True
    [_, second] = _recovery_events(sink)
    interaction_events = [
        event
        for event in sink.events
        if event.event_type
        in {EventType.INTERACTION_REQUIRED, EventType.INTERACTION_RESOLVED}
    ]
    assert [event.event_type for event in interaction_events] == [
        EventType.INTERACTION_REQUIRED,
        EventType.INTERACTION_RESOLVED,
        EventType.INTERACTION_REQUIRED,
    ]
    resolution = interaction_events[1].payload
    assert isinstance(resolution, InteractionResolvedPayload)
    assert resolution.interaction_id == first.payload.interaction_id
    assert second.payload.interaction_id != first.payload.interaction_id
    assert (
        await backend.resolve_interaction(first.payload.interaction_id, "abort")
    ).status == "not_found"
    assert graph.calls == []
    failed = [
        (await backend._conversation.read_thread(turn.thread_id)).turns[0].status
        is TurnStatus.FAILED
        for turn in turns
    ]
    assert sum(failed) == 1

    await backend.resolve_interaction(second.payload.interaction_id, "abort")
    await application.shutdown()


@pytest.mark.asyncio
async def test_abort_resolution_repeated_cancellation_finishes_once_before_next(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workspace, turns, states = await _seed_recovery_application(
        tmp_path,
        tool_names=(None, None),
    )
    sink = BlockingOnceOnAbortResolvedSink()
    graph = CompletingRecoveryGraph(states)
    application, backend, _ = await _restart_with_graph(
        home,
        workspace,
        graph,
        sink,
        monkeypatch,
    )
    [first] = _recovery_events(sink)
    responding = asyncio.create_task(
        backend.resolve_interaction(first.payload.interaction_id, "abort")
    )
    await asyncio.wait_for(sink.resolution_started.wait(), timeout=1)

    responding.cancel()
    await asyncio.sleep(0)
    responding.cancel()
    sink.release.set()
    with pytest.raises(asyncio.CancelledError):
        await responding

    [_, second] = _recovery_events(sink)
    interaction_events = [
        event
        for event in sink.events
        if event.event_type
        in {EventType.INTERACTION_REQUIRED, EventType.INTERACTION_RESOLVED}
    ]
    assert [event.event_type for event in interaction_events] == [
        EventType.INTERACTION_REQUIRED,
        EventType.INTERACTION_RESOLVED,
        EventType.INTERACTION_REQUIRED,
    ]
    resolution = interaction_events[1].payload
    assert isinstance(resolution, InteractionResolvedPayload)
    assert resolution.interaction_id == first.payload.interaction_id
    assert (
        await backend.resolve_interaction(first.payload.interaction_id, "abort")
    ).status == "not_found"
    assert graph.calls == []
    failed = [
        (await backend._conversation.read_thread(turn.thread_id)).turns[0].status
        is TurnStatus.FAILED
        for turn in turns
    ]
    assert sum(failed) == 1

    await backend.resolve_interaction(second.payload.interaction_id, "abort")
    await application.shutdown()


@pytest.mark.asyncio
async def test_next_recovery_required_failure_once_reuses_interaction_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workspace, _, states = await _seed_recovery_application(
        tmp_path,
        tool_names=(None, None),
    )
    sink = FailNextRecoveryRequiredSink(failures=1)
    graph = CompletingRecoveryGraph(states)
    application, backend, _ = await _restart_with_graph(
        home,
        workspace,
        graph,
        sink,
        monkeypatch,
    )
    [first] = _recovery_events(sink)

    resolved = await backend.resolve_interaction(first.payload.interaction_id, "retry")
    assert resolved.accepted is True
    operation_id = next(
        event.operation_id
        for event in sink.events
        if event.event_type is EventType.OPERATION_STARTED
        and event.turn_id == first.turn_id
    )
    assert operation_id is not None
    assert backend._runtime is not None
    await backend._runtime.turns.wait(operation_id)

    [_, second] = _recovery_events(sink)
    assert sink.required_attempt_ids == [
        first.payload.interaction_id,
        second.payload.interaction_id,
        second.payload.interaction_id,
    ]
    assert backend._interactions.pending is not None
    assert backend._interactions.pending.id == second.payload.interaction_id
    assert graph.calls == [first.turn_id]

    await backend.resolve_interaction(second.payload.interaction_id, "abort")
    await application.shutdown()


@pytest.mark.asyncio
async def test_continuous_next_required_failure_keeps_same_pending_for_reinitialize(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workspace, turns, states = await _seed_recovery_application(
        tmp_path,
        tool_names=(None, None),
    )
    sink = FailNextRecoveryRequiredSink(failures=2)
    graph = CompletingRecoveryGraph(states)
    application, backend, _ = await _restart_with_graph(
        home,
        workspace,
        graph,
        sink,
        monkeypatch,
    )
    [first] = _recovery_events(sink)

    resolved = await backend.resolve_interaction(first.payload.interaction_id, "retry")
    assert resolved.accepted is True
    operation_id = next(
        event.operation_id
        for event in sink.events
        if event.event_type is EventType.OPERATION_STARTED
        and event.turn_id == first.turn_id
    )
    assert operation_id is not None
    assert backend._runtime is not None
    await backend._runtime.turns.wait(operation_id)

    pending = backend._interactions.pending
    assert pending is not None
    assert pending.turn_id == next(
        turn.id for turn in turns if turn.id != first.turn_id
    )
    assert sink.required_attempt_ids[-2:] == [pending.id, pending.id]
    assert _recovery_events(sink) == [first]

    sink.failures_remaining = 0
    initialized = await backend.initialize_application()

    assert initialized.status.value == "ready"
    [_, second] = _recovery_events(sink)
    assert second.payload.interaction_id == pending.id
    assert sink.required_attempt_ids[-1] == pending.id
    await backend.resolve_interaction(second.payload.interaction_id, "abort")
    await application.shutdown()


@pytest.mark.asyncio
async def test_shutdown_during_next_recovery_delivery_preserves_pending_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workspace, _, states = await _seed_recovery_application(
        tmp_path,
        tool_names=(None, None),
    )
    sink = BlockingNextRecoveryRequiredSink()
    graph = CompletingRecoveryGraph(states)
    application, backend, _ = await _restart_with_graph(
        home,
        workspace,
        graph,
        sink,
        monkeypatch,
    )
    [first] = _recovery_events(sink)

    resolved = await backend.resolve_interaction(first.payload.interaction_id, "retry")
    assert resolved.accepted is True
    await asyncio.wait_for(sink.next_required_started.wait(), timeout=1)

    shutdown = await asyncio.wait_for(application.shutdown(), timeout=2)

    assert shutdown.ok is True
    assert sink.next_interaction_id is not None
    assert backend._interactions.pending is not None
    assert backend._interactions.pending.id == sink.next_interaction_id
    assert backend._recovery_queue


@pytest.mark.asyncio
async def test_recovery_response_waits_for_startup_bootstrap_to_finish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workspace, [turn], states = await _seed_recovery_application(
        tmp_path,
        tool_names=(None,),
    )
    graph = CompletingRecoveryGraph(states)
    monkeypatch.setattr(composition, "compile_agent_graph", lambda saver: graph)
    sink = BlockingRecoveryEventSink()
    application = await composition.compose_local_application(
        home=home,
        workspace=workspace,
        event_sink=sink,
        environ={"DEEPSEEK_API_KEY": "test-key"},
        gateway_factory=lambda provider, model: cast(Any, object()),
    )
    backend = cast(composition._LocalApplicationBackend, application._backend)
    dispatcher = JsonRpcDispatcher(application)
    initializing = asyncio.create_task(
        dispatcher.dispatch(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocol_version": 5,
                    "client_name": "awesome",
                    "client_version": PRODUCT_VERSION,
                },
            }
        )
    )
    await asyncio.wait_for(sink.recovery_emitted.wait(), timeout=1)
    [required] = _recovery_events(sink)
    responding = asyncio.create_task(
        dispatcher.dispatch(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "interaction.respond",
                "params": {
                    "interaction_id": required.payload.interaction_id,
                    "decision": "abort",
                },
            }
        )
    )
    await asyncio.sleep(0)
    assert responding.done() is False

    sink.release.set()
    assert _success_value(await initializing)["status"] == "ready"
    assert _success_value(await responding)["accepted"] is True
    recovered = (await backend._conversation.read_thread(turn.thread_id)).turns[0]
    assert recovered.error_code == "recovery_aborted"
    assert graph.calls == []
    await application.shutdown()
