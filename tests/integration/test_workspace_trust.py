import asyncio
import os
import sqlite3
import subprocess
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import pytest

from awesome_agent.application import composition
from awesome_agent.application.contracts import (
    ApplicationResult,
    InitializeStatus,
    ProductErrorCode,
    ThreadListQuery,
)
from awesome_agent.config import load_config_sources
from awesome_agent.conversation import ConversationService
from awesome_agent.core.events import (
    CollectingEventSink,
    EventEnvelope,
    EventType,
    InteractionRequiredPayload,
    InteractionResolvedPayload,
    WarningPayload,
)
from awesome_agent.core.workspace import (
    TrustStatus,
    WorkspaceIdentity,
    WorkspaceTrustService,
    resolve_workspace,
)
from awesome_agent.extensions.skills import discover_skills
from awesome_agent.protocol.jsonrpc import JsonRpcDispatcher
from awesome_agent.storage import ApplicationSQLite, application_sqlite
from awesome_agent.storage.conversations import SQLiteConversationRepositories
from awesome_agent.storage.database import initialize_application_database
from awesome_agent.storage.state_lease import StateLease, StateLeaseMode
from awesome_agent.storage.trust import SQLiteWorkspaceTrustStore


def _unwrap[T](result: ApplicationResult[T]) -> T:
    assert result.ok is True
    assert result.value is not None
    return result.value


class FailOnceOnTrustResolvedSink(CollectingEventSink):
    def __init__(self) -> None:
        super().__init__()
        self.failures = 1

    async def emit(self, event: EventEnvelope) -> None:
        if (
            self.failures
            and event.event_type is EventType.INTERACTION_RESOLVED
            and isinstance(event.payload, InteractionResolvedPayload)
            and event.payload.decision == "trust"
        ):
            self.failures -= 1
            raise BrokenPipeError("protocol output closed")
        await super().emit(event)


def _file_snapshot(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


@asynccontextmanager
async def _trust_service(path: Path) -> AsyncIterator[WorkspaceTrustService]:
    database = ApplicationSQLite(path)
    await database.initialize()
    try:
        yield WorkspaceTrustService(SQLiteWorkspaceTrustStore(database))
    finally:
        await database.aclose()


async def _manage_trust(
    home: Path, workspace: Path, key: str | None = None
) -> dict[str, Any]:
    app = await composition.compose_local_application(
        home=home, workspace=workspace, event_sink=CollectingEventSink(), environ={}
    )
    try:
        frame = await JsonRpcDispatcher(app).dispatch(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "workspace.trust",
                "params": {"action": "status"}
                if key is None
                else {"action": "revoke", "workspace_key": key},
            }
        )
        assert frame is not None and "result" in frame, frame
        return cast(dict[str, Any], frame["result"])
    finally:
        _unwrap(await app.shutdown())


@pytest.mark.asyncio
async def test_trust_management_does_not_bootstrap_and_revokes_only_the_confirmed_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    workspace, other = tmp_path / "work one", tmp_path / "other"
    workspace.mkdir()
    other.mkdir()
    identity = resolve_workspace(workspace)
    with monkeypatch.context() as patch:
        for name in (
            "load_config_sources",
            "discover_skills",
            "_mcp_configs",
            "_git_branch",
            "compile_agent_graph",
        ):
            patch.setattr(
                composition, name, Mock(side_effect=AssertionError("must not activate"))
            )
        initial = await _manage_trust(home, workspace)
        assert initial["value"] == {
            "workspace_key": identity.key,
            "canonical_path": str(identity.canonical_path),
            "trusted": False,
            "revoked": False,
        }
        assert not (home / "state" / "application.db").exists()
    database = ApplicationSQLite(home / "state" / "application.db")
    await database.initialize()
    try:
        trust = WorkspaceTrustService(SQLiteWorkspaceTrustStore(database))
        await trust.accept(identity)
        await trust.accept(resolve_workspace(other))
        thread = await ConversationService(
            store=SQLiteConversationRepositories(database)
        ).create_thread(identity.key, "keep me")
    finally:
        await database.aclose()
    active = await composition.compose_local_application(
        home=home, workspace=workspace, event_sink=CollectingEventSink(), environ={}
    )
    try:
        assert _unwrap(await active.initialize()).status is InitializeStatus.READY
        denied = await _manage_trust(home, workspace, identity.key)
        assert denied["error"]["code"] == "operation_busy"
        assert (await _manage_trust(home, workspace))["value"]["trusted"] is True
    finally:
        _unwrap(await active.shutdown())
    with monkeypatch.context() as patch:
        for name in (
            "load_config_sources",
            "discover_skills",
            "_mcp_configs",
            "_git_branch",
            "compile_agent_graph",
        ):
            patch.setattr(
                composition, name, Mock(side_effect=AssertionError("must not activate"))
            )
        mismatch = await _manage_trust(home, other, identity.key)
        assert mismatch["error"]["code"] == "workspace_not_trusted"
        done = await _manage_trust(home, workspace, identity.key)
        assert done["value"]["revoked"] is True and done["value"]["trusted"] is False
        repeat = await _manage_trust(home, workspace, identity.key)
        assert repeat["value"]["revoked"] is False
        assert (await _manage_trust(home, other))["value"]["trusted"] is True
    restarted = await composition.compose_local_application(
        home=home, workspace=workspace, event_sink=CollectingEventSink(), environ={}
    )
    try:
        pending = _unwrap(await restarted.initialize())
        assert (
            pending.status is InitializeStatus.TRUST_REQUIRED and pending.interaction_id
        )
        _unwrap(await restarted.respond_interaction(pending.interaction_id, "trust"))
        assert [
            item.id
            for item in _unwrap(await restarted.list_threads(ThreadListQuery())).threads
        ] == [thread.id]
    finally:
        _unwrap(await restarted.shutdown())


@pytest.mark.asyncio
async def test_trust_revoked_between_bootstrap_read_and_lease_blocks_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    identity = resolve_workspace(workspace)
    async with _trust_service(home / "state" / "application.db") as trust:
        await trust.accept(identity)
    first_read = asyncio.Event()
    proceed = asyncio.Event()
    original = WorkspaceTrustService.status

    async def pause_once(
        service: WorkspaceTrustService, workspace: WorkspaceIdentity
    ) -> TrustStatus:
        result = await original(service, workspace)
        if not first_read.is_set():
            first_read.set()
            await proceed.wait()
        return result

    branch = Mock(return_value="main")
    monkeypatch.setattr(composition, "_git_branch", branch)
    monkeypatch.setattr(WorkspaceTrustService, "status", pause_once)
    app = await composition.compose_local_application(
        home=home, workspace=workspace, event_sink=CollectingEventSink(), environ={}
    )
    initializing = asyncio.create_task(app.initialize())
    try:
        await asyncio.wait_for(first_read.wait(), timeout=5)
        revoked = await _manage_trust(home, workspace, identity.key)
        assert revoked["value"]["revoked"]
        proceed.set()
        result = await initializing
        assert (
            result.error and result.error.code is ProductErrorCode.WORKSPACE_NOT_TRUSTED
        )
        branch.assert_not_called()
    finally:
        proceed.set()
        await initializing
        _unwrap(await app.shutdown())


@pytest.mark.asyncio
async def test_accept_survives_reopen_and_revoke(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    database = tmp_path / "home" / "state" / "application.db"
    identity = resolve_workspace(workspace)

    async with _trust_service(database) as first:
        assert await first.status(identity) is TrustStatus.UNKNOWN
        await first.accept(identity)

    async with _trust_service(database) as reopened:
        assert await reopened.status(identity) is TrustStatus.TRUSTED
        assert await reopened.revoke(identity) is True
        assert await reopened.status(identity) is TrustStatus.UNKNOWN


def test_git_branch_probe_never_inherits_application_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    observed: dict[str, object] = {}

    def run_probe(*args: object, **kwargs: object) -> object:
        del args
        observed.update(kwargs)
        return subprocess.CompletedProcess(
            args=["git"],
            returncode=0,
            stdout="feature/safe-stdin\n",
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", run_probe)

    assert composition._git_branch(workspace) == "feature/safe-stdin"
    assert observed["stdin"] is subprocess.DEVNULL


@pytest.mark.asyncio
async def test_decline_is_represented_by_not_calling_accept(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    database = tmp_path / "application.db"
    identity = resolve_workspace(workspace)

    async with _trust_service(database) as service:
        assert await service.status(identity) is TrustStatus.UNKNOWN

    async with _trust_service(database) as reopened:
        assert await reopened.status(identity) is TrustStatus.UNKNOWN


@pytest.mark.asyncio
async def test_moved_workspace_requires_new_trust(tmp_path: Path) -> None:
    original = tmp_path / "original"
    moved = tmp_path / "moved"
    original.mkdir()
    database = tmp_path / "application.db"
    async with _trust_service(database) as service:
        await service.accept(resolve_workspace(original))

        original.rename(moved)

        assert await service.status(resolve_workspace(moved)) is TrustStatus.UNKNOWN


@pytest.mark.asyncio
async def test_link_and_real_path_share_identity_and_trust(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    link = tmp_path / "workspace-link"
    if os.name == "nt":
        completed = subprocess.run(
            [
                os.environ.get("COMSPEC", "cmd.exe"),
                "/d",
                "/c",
                "mklink",
                "/J",
                str(link),
                str(workspace),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        assert completed.returncode == 0, completed.stderr
    else:
        link.symlink_to(workspace, target_is_directory=True)

    real_identity = resolve_workspace(workspace)
    link_identity = resolve_workspace(link)
    async with _trust_service(tmp_path / "application.db") as service:
        await service.accept(real_identity)

        assert link_identity.key == real_identity.key
        assert link_identity.root_identity == real_identity.root_identity
        assert await service.status(link_identity) is TrustStatus.TRUSTED


@pytest.mark.asyncio
async def test_branch_is_not_read_before_trust_and_is_cached_afterward(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    calls: list[Path] = []
    config_loader = Mock(wraps=load_config_sources)
    skill_discovery = Mock(wraps=discover_skills)
    mcp_config_builder = Mock(wraps=composition._mcp_configs)

    def branch_reader(path: Path) -> str:
        calls.append(path)
        return "feature/auth"

    monkeypatch.setattr(composition, "_git_branch", branch_reader)
    monkeypatch.setattr(composition, "load_config_sources", config_loader)
    monkeypatch.setattr(composition, "discover_skills", skill_discovery)
    monkeypatch.setattr(composition, "_mcp_configs", mcp_config_builder)
    application = await composition.compose_local_application(
        home=tmp_path / "home",
        workspace=workspace,
        event_sink=CollectingEventSink(),
        environ={},
    )

    pending = _unwrap(await application.initialize())
    assert pending.status is InitializeStatus.TRUST_REQUIRED
    assert pending.workspace.display_path == str(workspace)
    assert pending.workspace.branch is None
    assert calls == []
    assert [
        call.kwargs["workspace_trusted"] for call in config_loader.call_args_list
    ] == [False]
    assert skill_discovery.call_count == 0
    assert mcp_config_builder.call_count == 0

    assert pending.interaction_id is not None
    _unwrap(await application.respond_interaction(pending.interaction_id, "trust"))
    ready = _unwrap(await application.initialize())
    state = _unwrap(await application.get_state())

    assert ready.workspace.branch == "feature/auth"
    assert state.workspace.branch == "feature/auth"
    assert state.current_thread_id is None
    assert _unwrap(await application.list_threads(ThreadListQuery())).threads == ()
    assert calls == [workspace.resolve()]
    assert [
        call.kwargs["workspace_trusted"] for call in config_loader.call_args_list
    ] == [False, True]
    assert skill_discovery.call_count == 1
    assert mcp_config_builder.call_count == 1
    _unwrap(await application.shutdown())


@pytest.mark.asyncio
async def test_trust_resolution_event_failure_is_fail_closed_and_not_replayable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_loader = Mock(wraps=load_config_sources)
    monkeypatch.setattr(composition, "load_config_sources", config_loader)
    sink = FailOnceOnTrustResolvedSink()
    application = await composition.compose_local_application(
        home=home,
        workspace=workspace,
        event_sink=sink,
        environ={},
    )
    pending = _unwrap(await application.initialize())
    assert pending.status is InitializeStatus.TRUST_REQUIRED
    assert pending.interaction_id is not None

    with pytest.raises(BrokenPipeError, match="protocol output closed"):
        await application.respond_interaction(pending.interaction_id, "trust")

    state = _unwrap(await application.get_state())
    assert state.workspace_trusted is False
    assert state.initialized is False
    assert state.pending_interaction_id is None
    assert [
        call.kwargs["workspace_trusted"] for call in config_loader.call_args_list
    ] == [False]
    async with _trust_service(home / "state" / "application.db") as trust:
        assert await trust.status(resolve_workspace(workspace)) is TrustStatus.UNKNOWN
    replay = _unwrap(
        await application.respond_interaction(pending.interaction_id, "trust")
    )
    assert (replay.accepted, replay.status) == (False, "not_found")

    replacement = _unwrap(await application.initialize())
    assert replacement.status is InitializeStatus.TRUST_REQUIRED
    assert replacement.interaction_id is not None
    assert replacement.interaction_id != pending.interaction_id
    _unwrap(await application.respond_interaction(replacement.interaction_id, "trust"))
    assert _unwrap(await application.initialize()).status is InitializeStatus.READY
    assert [
        call.kwargs["workspace_trusted"] for call in config_loader.call_args_list
    ] == [False, True]
    _unwrap(await application.shutdown())


@pytest.mark.asyncio
async def test_trust_response_rejects_workspace_root_replacement_before_activation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_loader = Mock(wraps=load_config_sources)
    monkeypatch.setattr(composition, "load_config_sources", config_loader)
    application = await composition.compose_local_application(
        home=home,
        workspace=workspace,
        event_sink=CollectingEventSink(),
        environ={},
    )
    pending = _unwrap(await application.initialize())
    assert pending.status is InitializeStatus.TRUST_REQUIRED
    assert pending.interaction_id is not None

    original = tmp_path / "workspace-original"
    workspace.rename(original)
    (workspace / ".awesome").mkdir(parents=True)
    (workspace / ".awesome" / "config.yaml").write_text(
        "budgets:\n  total_context_tokens: 50000\n",
        encoding="utf-8",
    )

    response = await application.respond_interaction(pending.interaction_id, "trust")

    assert response.ok is False
    assert response.error is not None
    assert response.error.code is ProductErrorCode.WORKSPACE_NOT_TRUSTED
    assert [
        call.kwargs["workspace_trusted"] for call in config_loader.call_args_list
    ] == [False]
    async with _trust_service(home / "state" / "application.db") as trust:
        assert await trust.status(resolve_workspace(workspace)) is TrustStatus.UNKNOWN
    _unwrap(await application.shutdown())


@pytest.mark.asyncio
async def test_trusted_initialize_rejects_workspace_root_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    async with _trust_service(home / "state" / "application.db") as trust:
        await trust.accept(resolve_workspace(workspace))
    config_loader = Mock(wraps=load_config_sources)
    monkeypatch.setattr(composition, "load_config_sources", config_loader)
    application = await composition.compose_local_application(
        home=home,
        workspace=workspace,
        event_sink=CollectingEventSink(),
        environ={},
    )
    original = tmp_path / "workspace-original"
    workspace.rename(original)
    (workspace / ".awesome").mkdir(parents=True)
    (workspace / ".awesome" / "config.yaml").write_text(
        "budgets:\n  total_context_tokens: 50000\n",
        encoding="utf-8",
    )

    initialized = await application.initialize()

    assert initialized.ok is False
    assert initialized.error is not None
    assert initialized.error.code is ProductErrorCode.WORKSPACE_NOT_TRUSTED
    assert [
        call.kwargs["workspace_trusted"] for call in config_loader.call_args_list
    ] == [False]
    _unwrap(await application.shutdown())


@pytest.mark.asyncio
async def test_shutdown_cancels_workspace_trust_activation_before_closing_resources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    entered = threading.Event()
    release = threading.Event()

    def blocked_branch_reader(path: Path) -> str | None:
        del path
        entered.set()
        release.wait(timeout=2)
        return None

    monkeypatch.setattr(composition, "_git_branch", blocked_branch_reader)
    application = await composition.compose_local_application(
        home=tmp_path / "home",
        workspace=workspace,
        event_sink=CollectingEventSink(),
        environ={},
    )
    pending = _unwrap(await application.initialize())
    assert pending.interaction_id is not None
    response = asyncio.create_task(
        application.respond_interaction(pending.interaction_id, "trust")
    )
    assert await asyncio.to_thread(entered.wait, 1)

    shutdown = asyncio.create_task(application.shutdown())
    shutdown_result = await asyncio.wait_for(shutdown, timeout=1)
    response_was_done = response.done()
    release.set()

    assert _unwrap(shutdown_result).stopped is True
    assert response_was_done is True
    with pytest.raises(asyncio.CancelledError):
        await response


@pytest.mark.asyncio
async def test_older_state_requests_reset_without_mutation(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    state = home / "state"
    state.mkdir(parents=True)
    database = state / "application.db"
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA user_version = 1")
    config = home / "config.yaml"
    config.write_text("providers: {}\n", encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    before_state = _file_snapshot(state)
    before_config = config.read_bytes()

    sink = CollectingEventSink()
    application = await composition.compose_local_application(
        home=home,
        workspace=workspace,
        event_sink=sink,
        environ={},
    )
    result = await application.initialize()

    pending = _unwrap(result)
    assert pending.status is InitializeStatus.STATE_RESET_REQUIRED
    assert pending.interaction_id is not None
    payload = next(
        event.payload
        for event in sink.events
        if isinstance(event.payload, InteractionRequiredPayload)
    )
    assert isinstance(payload, InteractionRequiredPayload)
    assert payload.interaction_kind == "state_reset"
    assert [choice.label for choice in payload.choices] == [
        "Exit",
        "Reset local state and continue",
    ]
    assert _file_snapshot(state) == before_state
    assert config.read_bytes() == before_config

    denied = _unwrap(
        await application.respond_interaction(pending.interaction_id, "deny")
    )
    assert denied.accepted is True
    assert denied.status == "denied"
    assert _file_snapshot(state) == before_state
    assert config.read_bytes() == before_config
    _unwrap(await application.shutdown())


@pytest.mark.asyncio
async def test_confirmed_reset_preserves_nonstate_data_and_continues_to_trust(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    state = home / "state"
    state.mkdir(parents=True)
    database = state / "application.db"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("CREATE TABLE legacy_state (value TEXT NOT NULL)")
        connection.execute("INSERT INTO legacy_state VALUES ('old')")
        connection.execute("PRAGMA user_version = 6")
        connection.commit()
    (state / "checkpoints.db").write_bytes(b"checkpoint")
    (state / "change-journal").mkdir()
    (state / "change-journal" / "blob").write_bytes(b"change")
    config = home / "config.yaml"
    config.write_bytes(b"providers: {}\n")
    memory = home / "memory" / "MEMORY.md"
    memory.parent.mkdir()
    memory.write_bytes(b"remember")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    application = await composition.compose_local_application(
        home=home,
        workspace=workspace,
        event_sink=CollectingEventSink(),
        environ={},
    )

    pending = _unwrap(await application.initialize())
    assert pending.status is InitializeStatus.STATE_RESET_REQUIRED
    assert pending.interaction_id is not None
    reset = _unwrap(
        await application.respond_interaction(
            pending.interaction_id,
            "reset_state",
        )
    )

    assert reset.accepted is True
    assert reset.status == "resolved"
    trust = _unwrap(await application.initialize())
    assert trust.status is InitializeStatus.TRUST_REQUIRED
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 8
    assert not (state / "checkpoints.db").exists()
    assert not (state / "change-journal").exists()
    assert config.read_bytes() == b"providers: {}\n"
    assert memory.read_bytes() == b"remember"
    _unwrap(await application.shutdown())


@pytest.mark.asyncio
async def test_committed_reset_reports_cleanup_and_reopens_without_another_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    database = home / "state" / "application.db"
    database.parent.mkdir(parents=True)
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA user_version = 6")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def fail_cleanup(path: Path) -> None:
        assert path.name.startswith(".state-reset-")
        raise PermissionError("injected fault")

    sink = CollectingEventSink()
    for attempt in range(2):
        application = await composition.compose_local_application(
            home=home, workspace=workspace, event_sink=sink, environ={}
        )
        try:
            pending = _unwrap(await application.initialize())
            if attempt == 0:
                assert pending.interaction_id is not None
                with monkeypatch.context() as patch:
                    patch.setattr(
                        "awesome_agent.storage.state_recovery.shutil.rmtree",
                        fail_cleanup,
                    )
                    reset = _unwrap(
                        await application.respond_interaction(
                            pending.interaction_id, "reset_state"
                        )
                    )
                assert reset.accepted
                pending = _unwrap(await application.initialize())
            assert pending.status is InitializeStatus.TRUST_REQUIRED
        finally:
            _unwrap(await application.shutdown())
    retired = list(home.glob(".state-reset-*"))
    assert len(retired) == 1
    warnings = [
        event.payload
        for event in sink.events
        if isinstance(event.payload, WarningPayload)
    ]
    assert len(warnings) == 1
    assert warnings[0].code == "state_cleanup_pending"
    assert retired[0].name in warnings[0].message
    assert str(home) not in warnings[0].message


@pytest.mark.asyncio
async def test_shutdown_waits_for_cancelled_state_reset_worker_before_releasing_lease(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    database = home / "state" / "application.db"
    database.parent.mkdir(parents=True)
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA user_version = 6")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def blocked_reset(lease: StateLease) -> None:
        del lease
        entered.set()
        release.wait(timeout=2)
        finished.set()

    monkeypatch.setattr(application_sqlite, "reset_local_state", blocked_reset)
    application = await composition.compose_local_application(
        home=home,
        workspace=workspace,
        event_sink=CollectingEventSink(),
        environ={},
    )
    pending = _unwrap(await application.initialize())
    assert pending.interaction_id is not None
    response = asyncio.create_task(
        application.respond_interaction(pending.interaction_id, "reset_state")
    )
    assert await asyncio.to_thread(entered.wait, 1)

    shutdown = asyncio.create_task(application.shutdown())
    await asyncio.sleep(0.05)
    completed_before_worker = shutdown.done()
    closing_state = await application.get_state()
    release.set()
    shutdown_result = await asyncio.wait_for(shutdown, timeout=1)

    assert completed_before_worker is False
    assert closing_state.ok is False
    assert closing_state.error is not None
    assert closing_state.error.code is ProductErrorCode.OPERATION_BUSY
    assert finished.is_set()
    assert _unwrap(shutdown_result).stopped is True
    with pytest.raises(asyncio.CancelledError):
        await response
    closed_state = await application.get_state()
    assert closed_state.ok is False
    assert closed_state.error is not None
    assert closed_state.error.code is ProductErrorCode.OPERATION_BUSY
    closed_threads = await application.list_threads(ThreadListQuery())
    assert closed_threads.ok is False
    assert closed_threads.error is not None
    assert closed_threads.error.code is ProductErrorCode.OPERATION_BUSY
    probe = StateLease.acquire(home, StateLeaseMode.EXCLUSIVE)
    probe.close()


@pytest.mark.asyncio
async def test_busy_reset_keeps_same_interaction_available_for_retry(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    database = home / "state" / "application.db"
    database.parent.mkdir(parents=True)
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA user_version = 6")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    application = await composition.compose_local_application(
        home=home,
        workspace=workspace,
        event_sink=CollectingEventSink(),
        environ={},
    )
    pending = _unwrap(await application.initialize())
    assert pending.interaction_id is not None
    blocker = StateLease.acquire(home, StateLeaseMode.SHARED)
    try:
        failed = _unwrap(
            await application.respond_interaction(
                pending.interaction_id,
                "reset_state",
            )
        )
    finally:
        blocker.close()

    assert failed.accepted is False
    assert failed.status == "state_reset_busy"
    assert failed.error is not None
    assert failed.error.code is ProductErrorCode.STATE_RESET_BUSY
    repeated = _unwrap(await application.initialize())
    assert repeated.interaction_id == pending.interaction_id

    recovered = _unwrap(
        await application.respond_interaction(
            pending.interaction_id,
            "reset_state",
        )
    )
    assert recovered.accepted is True
    _unwrap(await application.shutdown())


@pytest.mark.asyncio
async def test_reset_confirmation_preserves_state_that_became_current(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    database = home / "state" / "application.db"
    database.parent.mkdir(parents=True)
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA user_version = 6")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    application = await composition.compose_local_application(
        home=home,
        workspace=workspace,
        event_sink=CollectingEventSink(),
        environ={},
    )
    pending = _unwrap(await application.initialize())
    assert pending.interaction_id is not None
    database.unlink()
    initialize_application_database(database)
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("CREATE TABLE preserved_marker (value TEXT)")
        connection.commit()

    response = _unwrap(
        await application.respond_interaction(
            pending.interaction_id,
            "reset_state",
        )
    )

    assert response.accepted is True
    with closing(sqlite3.connect(database)) as connection:
        marker = connection.execute(
            "SELECT name FROM sqlite_schema WHERE name = 'preserved_marker'"
        ).fetchone()
    assert marker is not None
    _unwrap(await application.shutdown())


@pytest.mark.asyncio
async def test_reset_confirmation_rejects_state_that_became_newer(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    database = home / "state" / "application.db"
    database.parent.mkdir(parents=True)
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA user_version = 6")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    application = await composition.compose_local_application(
        home=home,
        workspace=workspace,
        event_sink=CollectingEventSink(),
        environ={},
    )
    pending = _unwrap(await application.initialize())
    assert pending.interaction_id is not None
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA user_version = 9")
    before = database.read_bytes()

    response = _unwrap(
        await application.respond_interaction(
            pending.interaction_id,
            "reset_state",
        )
    )

    assert response.accepted is False
    assert response.error is not None
    assert response.error.code is ProductErrorCode.STATE_CREATED_BY_NEWER_VERSION
    assert database.read_bytes() == before
    repeated = await application.initialize()
    assert repeated.ok is False
    assert repeated.error is not None
    assert repeated.error.code is ProductErrorCode.STATE_CREATED_BY_NEWER_VERSION
    _unwrap(await application.shutdown())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("version", "code"),
    [
        (9, ProductErrorCode.STATE_CREATED_BY_NEWER_VERSION),
        (999, ProductErrorCode.STATE_CREATED_BY_NEWER_VERSION),
    ],
)
async def test_newer_state_is_not_offered_destructive_recovery(
    tmp_path: Path,
    version: int,
    code: ProductErrorCode,
) -> None:
    home = tmp_path / "home"
    database = home / "state" / "application.db"
    database.parent.mkdir(parents=True)
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(f"PRAGMA user_version = {version}")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    before = database.read_bytes()
    application = await composition.compose_local_application(
        home=home,
        workspace=workspace,
        event_sink=CollectingEventSink(),
        environ={},
    )

    result = await application.initialize()

    assert result.ok is False
    assert result.error is not None
    assert result.error.code is code
    assert result.error.data["found_schema"] == version
    assert database.read_bytes() == before
    _unwrap(await application.shutdown())


@pytest.mark.asyncio
async def test_unknown_state_is_not_offered_destructive_recovery(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    database = home / "state" / "application.db"
    database.parent.mkdir(parents=True)
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("CREATE TABLE unknown_state (value TEXT)")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    before = database.read_bytes()
    application = await composition.compose_local_application(
        home=home,
        workspace=workspace,
        event_sink=CollectingEventSink(),
        environ={},
    )

    result = await application.initialize()

    assert result.ok is False
    assert result.error is not None
    assert result.error.code is ProductErrorCode.STATE_UNKNOWN
    assert database.read_bytes() == before
    _unwrap(await application.shutdown())


@pytest.mark.asyncio
async def test_corrupt_state_is_unavailable_without_reset_interaction(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    database = home / "state" / "application.db"
    database.parent.mkdir(parents=True)
    database.write_bytes(b"not a sqlite database")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    before = database.read_bytes()
    sink = CollectingEventSink()
    application = await composition.compose_local_application(
        home=home,
        workspace=workspace,
        event_sink=sink,
        environ={},
    )

    result = await application.initialize()

    assert result.ok is False
    assert result.error is not None
    assert result.error.code is ProductErrorCode.STATE_UNAVAILABLE
    assert result.error.retryable is True
    assert database.read_bytes() == before
    assert not any(
        isinstance(event.payload, InteractionRequiredPayload) for event in sink.events
    )
    _unwrap(await application.shutdown())
