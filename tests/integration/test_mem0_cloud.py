from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest

from awesome_agent.agent import PostAnswerFinalizationRequest
from awesome_agent.application.command_results import (
    CommandError,
    CommandInteractionResult,
    CommandResult,
    CommandSelection,
    MemoryMutationCommandPayload,
    MemorySearchCommandPayload,
    MemoryStatusCommandPayload,
)
from awesome_agent.application.commands import CommandIntent, CommandName
from awesome_agent.application.extension_commands import ApplicationExtensionService
from awesome_agent.config import (
    CredentialSource,
    ProviderCredentialStatus,
    ProviderCredentialStatuses,
    UserConfigWriter,
    missing_provider_credential_statuses,
)
from awesome_agent.config.loader import read_user_config_document
from awesome_agent.context import mem0_context_source
from awesome_agent.conversation import ConversationService
from awesome_agent.core.tools.registry import ToolRegistry
from awesome_agent.core.workspace import resolve_workspace
from awesome_agent.extensions.mcp import McpManager
from awesome_agent.extensions.skills import SkillCatalog
from awesome_agent.memory import (
    DistillationResult,
    DistillationStatus,
    Mem0CloudAdapter,
    Mem0Identity,
    Mem0PostAnswerFinalizer,
    MemoryCandidate,
    MemoryScope,
)
from awesome_agent.modeling import SelectedModel
from awesome_agent.paths import AwesomePaths
from awesome_agent.storage import ApplicationSQLite, SQLiteMcpEnablementStore
from awesome_agent.storage.conversations import SQLiteConversationRepositories


class FakeMem0Client:
    def __init__(self) -> None:
        self.records: dict[str, dict[str, object]] = {}
        self.calls: list[str] = []
        self.fail_content: str | None = None

    async def search(self, query: str, **kwargs: object) -> object:
        self.calls.append("search")
        user_id = _filter_value(kwargs["filters"], "user_id")
        expected_hash = _filter_value(kwargs["filters"], "fact_hash")
        results = []
        for record in self.records.values():
            metadata = cast(dict[str, object], record["metadata"])
            if record["user_id"] != user_id:
                continue
            if metadata["scope"] == "workspace" and metadata.get(
                "workspace_key"
            ) != _workspace_filter(kwargs["filters"]):
                continue
            if expected_hash is not None and metadata.get("fact_hash") != expected_hash:
                continue
            if (
                expected_hash is None
                and query not in {"*", "question"}
                and query.casefold() not in str(record["memory"]).casefold()
            ):
                continue
            results.append(record)
        return {"results": results[: cast(int, kwargs["limit"])]}

    async def add(self, messages: object, **kwargs: object) -> object:
        self.calls.append("add")
        content = cast(list[dict[str, str]], messages)[0]["content"]
        if content == self.fail_content:
            raise RuntimeError("cloud failure private detail")
        identifier = f"remote-{len(self.records) + 1}"
        self.records[identifier] = {
            "id": identifier,
            "memory": content,
            "user_id": kwargs["user_id"],
            "metadata": kwargs["metadata"],
        }
        assert kwargs["infer"] is False
        return {"id": identifier}

    async def get(self, memory_id: str) -> object:
        self.calls.append("get")
        return self.records.get(memory_id)

    async def delete(self, memory_id: str) -> object:
        self.calls.append("delete")
        self.records.pop(memory_id, None)
        return {"status": "deleted"}


_ACTIVE_DATABASE: ApplicationSQLite | None = None


@pytest.fixture(autouse=True)
async def application_database(tmp_path: Path) -> AsyncIterator[ApplicationSQLite]:
    global _ACTIVE_DATABASE
    assert _ACTIVE_DATABASE is None
    database = ApplicationSQLite(tmp_path / "home" / "state" / "application.db")
    await database.initialize()
    _ACTIVE_DATABASE = database
    try:
        yield database
    finally:
        _ACTIVE_DATABASE = None
        await database.aclose()


def _database() -> ApplicationSQLite:
    assert _ACTIVE_DATABASE is not None
    return _ACTIVE_DATABASE


def _credential_statuses() -> ProviderCredentialStatuses:
    statuses = missing_provider_credential_statuses()
    return statuses.model_copy(
        update={
            "mem0": ProviderCredentialStatus(
                provider="mem0",
                environment_variable="MEM0_API_KEY",
                environment_configured=False,
                awesome_configured=True,
                selected_source=CredentialSource.AWESOME,
            )
        }
    )


def _workspace_filter(filters: object) -> object:
    return _filter_value(filters, "workspace_key")


def _filter_value(filters: object, key: str) -> object:
    if isinstance(filters, dict):
        if key in filters:
            return filters[key]
        for value in filters.values():
            found = _filter_value(value, key)
            if found is not None:
                return found
    if isinstance(filters, list):
        for value in filters:
            found = _filter_value(value, key)
            if found is not None:
                return found
    return None


class Distiller:
    def __init__(self, candidates: tuple[MemoryCandidate, ...]) -> None:
        self.candidates = candidates

    async def distill(self, **kwargs: object) -> DistillationResult:
        assert set(kwargs) >= {
            "user_text",
            "final_answer",
            "selected_model",
            "workspace_key",
        }
        return DistillationResult(
            status=DistillationStatus.COMPLETED,
            candidates=self.candidates,
            model_calls=1,
        )


async def _extensions(
    tmp_path: Path,
    *,
    client: FakeMem0Client,
    mem0_enabled: bool = False,
    state_changes: list[tuple[bool, object]] | None = None,
) -> tuple[ApplicationExtensionService, str, Path, str, Mem0CloudAdapter]:
    workspace_path = tmp_path / "workspace"
    workspace_path.mkdir(exist_ok=True)
    workspace = resolve_workspace(workspace_path)
    paths = AwesomePaths.from_home(tmp_path / "home")
    conversation = ConversationService(
        store=SQLiteConversationRepositories(_database())
    )
    thread = await conversation.create_thread(workspace.key)
    catalog = SkillCatalog((), ())
    enablements = SQLiteMcpEnablementStore(_database())

    adapter = Mem0CloudAdapter(client)
    current_config = read_user_config_document(paths.config_file)
    registry = ToolRegistry()
    return (
        ApplicationExtensionService(
            conversation=conversation,
            catalog=catalog,
            manager=McpManager(
                configs=(),
                workspace_trusted=True,
                enablements=await enablements.snapshot(workspace.key),
                registry=registry,
            ),
            enablements=enablements,
            workspace_key=workspace.key,
            registry=registry,
            current_thread_id=lambda: thread.id,
            credential_statuses=_credential_statuses,
            config_writer=UserConfigWriter(paths.config_file),
            mem0_cloud=adapter,
            mem0_enabled=mem0_enabled,
            mem0_user_id=current_config.memory.mem0_user_id,
            mem0_state_changed=(
                lambda enabled, identity: (
                    state_changes.append((enabled, identity))
                    if state_changes is not None
                    else None
                )
            ),
        ),
        thread.id,
        paths.config_file,
        workspace.key,
        adapter,
    )


@pytest.mark.asyncio
async def test_mem0_commands_recall_write_restart_remove_and_disable(
    tmp_path: Path,
) -> None:
    client = FakeMem0Client()
    state_changes: list[tuple[bool, object]] = []
    service, _thread_id, config_path, workspace_key, adapter = await _extensions(
        tmp_path,
        client=client,
        state_changes=state_changes,
    )

    menu = await service.memory(
        CommandIntent(name=CommandName.MEMORY, arguments=("mem0",))
    )
    assert isinstance(menu, CommandInteractionResult) and isinstance(
        menu.interaction, CommandSelection
    )
    for detail in ("across workspaces", "automatically", "does not delete"):
        assert detail in menu.interaction.prompt
    assert not client.calls
    enabled = await service.memory(
        CommandIntent(name=CommandName.MEMORY, arguments=("mem0", "on")),
    )
    document = read_user_config_document(config_path)
    assert isinstance(enabled, CommandResult)
    assert isinstance(enabled.payload, MemoryStatusCommandPayload)
    assert enabled.payload.cloud_enabled is True
    assert document.memory.mem0_cloud is True
    assert document.memory.mem0_user_id is not None
    assert state_changes and state_changes[-1][0] is True
    identity = Mem0Identity(
        user_id=document.memory.mem0_user_id,
        workspace_key=workspace_key,
    )

    candidates = (
        MemoryCandidate(
            scope=MemoryScope.USER,
            content="User prefers concise answers.",
            fact_hash="a" * 64,
        ),
        MemoryCandidate(
            scope=MemoryScope.WORKSPACE,
            content="Project uses pytest.",
            fact_hash="b" * 64,
        ),
        MemoryCandidate(
            scope=MemoryScope.USER,
            content="write fails safely",
            fact_hash="c" * 64,
        ),
    )
    client.fail_content = "write fails safely"
    memory_statuses: list[str] = []

    async def project_memory_status(*, enabled: bool, status: str) -> None:
        assert enabled
        memory_statuses.append(status)

    finalizer = Mem0PostAnswerFinalizer(
        distiller=cast(Any, Distiller(candidates)),
        adapter=adapter,
        identity=identity,
        project_status=project_memory_status,
    )
    request = PostAnswerFinalizationRequest(
        user_text="remember stable facts",
        final_answer="done",
        selected_model=SelectedModel(
            provider="deepseek",
            model="deepseek/deepseek-v4-flash",
        ),
        remaining_model_calls=10,
        remaining_provider_retries=6,
        workspace_key=workspace_key,
    )
    first = await finalizer.finalize(request)
    await finalizer.finalize(request)
    assert [item.code for item in first.diagnostics] == ["mem0_unavailable"]
    assert memory_statuses == ["warning", "warning"]
    assert [call for call in client.calls if call == "add"].count("add") == 4

    recalled = await mem0_context_source(
        enabled=True,
        adapter=adapter,
        identity=identity,
        query="question",
    )
    assert recalled.source is not None
    assert "concise answers" in recalled.source.content
    assert "uses pytest" in recalled.source.content

    restarted, _restarted_thread, _, _, _ = await _extensions(
        tmp_path,
        client=client,
        mem0_enabled=True,
        state_changes=state_changes,
    )
    before = list(client.calls)
    sensitive = await restarted.memory(
        CommandIntent(
            name=CommandName.MEMORY,
            arguments=("mem0", "search", "api_key=private-marker"),
        )
    )
    assert (
        isinstance(sensitive, CommandError) and sensitive.code == "mem0_query_filtered"
    )
    assert (
        client.calls == before and "private-marker" not in sensitive.model_dump_json()
    )
    searched = await restarted.memory(
        CommandIntent(
            name=CommandName.MEMORY,
            arguments=("mem0", "search", "pytest"),
        ),
    )
    assert isinstance(searched, CommandResult)
    assert isinstance(searched.payload, MemorySearchCommandPayload)
    memory_id = searched.payload.memories[0].id

    client.records["foreign"] = {
        "id": "foreign",
        "memory": "foreign fact",
        "user_id": "user_ffffffffffffffffffffffffffffffff",
        "metadata": {
            "app_id": "awesome-agent",
            "scope": "workspace",
            "workspace_key": "ws_ffffffffffffffffffffffffffffffff",
            "fact_hash": "f" * 64,
        },
    }
    removed = await restarted.memory(
        CommandIntent(
            name=CommandName.MEMORY,
            arguments=("mem0", "remove", memory_id),
        ),
    )
    rejected = await restarted.memory(
        CommandIntent(
            name=CommandName.MEMORY,
            arguments=("mem0", "remove", "foreign"),
        ),
    )
    assert isinstance(removed, CommandResult)
    assert isinstance(removed.payload, MemoryMutationCommandPayload)
    assert isinstance(rejected, CommandError) and rejected.code == "memory_not_found"

    disabled = await restarted.memory(
        CommandIntent(name=CommandName.MEMORY, arguments=("mem0", "off")),
    )
    before = list(client.calls)
    blocked = await restarted.memory(
        CommandIntent(
            name=CommandName.MEMORY,
            arguments=("mem0", "search", "anything"),
        ),
    )
    assert isinstance(disabled, CommandResult)
    assert isinstance(disabled.payload, MemoryStatusCommandPayload)
    assert disabled.payload.cloud_enabled is False
    assert state_changes[-1][0] is False
    assert (
        read_user_config_document(config_path).memory.mem0_user_id == identity.user_id
    )
    assert isinstance(blocked, CommandError) and blocked.code == "memory_disabled"
    assert client.calls == before
