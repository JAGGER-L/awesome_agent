from pathlib import Path

import pytest

from awesome_agent.application.change_commands import ChangeCommandService
from awesome_agent.application.command_results import (
    ChangeCommandPayload,
    DiffCommandPayload,
)
from awesome_agent.application.commands import CommandIntent, CommandName
from awesome_agent.core.changes import ChangeJournal, ChangeOperations
from awesome_agent.core.workspace import resolve_workspace
from awesome_agent.storage import ApplicationSQLite
from awesome_agent.storage.changes import FileChangeBlobStore, SQLiteChangeSetStore


@pytest.mark.asyncio
async def test_commands_explain_the_workspace_target_without_skipping_sets(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = resolve_workspace(root)
    database = ApplicationSQLite(tmp_path / "application.db")
    await database.initialize()
    try:
        store = SQLiteChangeSetStore(database)
        blobs = FileChangeBlobStore(tmp_path / "blobs")
        journal = ChangeJournal(store, blobs, workspace)
        service = ChangeCommandService(
            store=store,
            workspace_key=workspace.key,
            operations=ChangeOperations(store, blobs, workspace),
        )
        first = await journal.begin(
            session_id="session_1", turn_id="turn_1", workspace=workspace
        )
        await journal.seal(first.id)
        empty = await service.undo(CommandIntent(name=CommandName.UNDO))
        assert empty.kind == "result" and isinstance(
            empty.payload, ChangeCommandPayload
        )
        assert empty.payload.change_set_id == first.id
        assert empty.payload.warning and "No files" in empty.payload.warning
        again = await service.undo(CommandIntent(name=CommandName.UNDO))
        assert again.kind == "error" and again.code == "invalid_change_lifecycle"
        assert f"/diff {first.id}" in again.message and "undone" in again.message
        other = await journal.begin(
            session_id="session_2", turn_id="turn_2", workspace=workspace
        )
        await journal.record_execute(
            change_set_id=other.id, command="redacted", observed_paths=[]
        )
        await journal.seal(other.id)
        review = await service.diff(CommandIntent(name=CommandName.DIFF))
        assert review.kind == "result" and isinstance(
            review.payload, DiffCommandPayload
        )
        assert (
            review.payload.change_set_id == other.id
            and "Shell" in review.payload.content
        )
        for command, handler, code in [
            (CommandName.UNDO, service.undo, "change_not_reversible"),
            (CommandName.REDO, service.redo, "invalid_change_lifecycle"),
        ]:
            denied = await handler(CommandIntent(name=command))
            assert denied.kind == "error" and denied.code == code
            assert (
                f"/diff {other.id}" in denied.message and first.id not in denied.message
            )
            assert "applied" in denied.message
        redone = await service.redo(
            CommandIntent(name=CommandName.REDO, arguments=(first.id,))
        )
        assert redone.kind == "result" and isinstance(
            redone.payload, ChangeCommandPayload
        )
        assert redone.payload.change_set_id == first.id
    finally:
        await database.aclose()
