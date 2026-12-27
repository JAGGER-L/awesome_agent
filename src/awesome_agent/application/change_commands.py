from __future__ import annotations

import re
from typing import Literal

from awesome_agent.application.command_results import (
    ChangeCommandPayload,
    CommandError,
    CommandOutcome,
    DiffCommandPayload,
    error,
    result,
)
from awesome_agent.application.commands import CommandIntent
from awesome_agent.core.changes import ChangeOperations
from awesome_agent.core.changes.errors import (
    ChangeConflict,
    ChangeLifecycleError,
    ChangeNotReversible,
    ChangeSetNotFound,
)
from awesome_agent.storage.changes import SQLiteChangeSetStore


class ChangeCommandService:
    """Own deterministic Change Journal commands and exact domain errors."""

    def __init__(
        self,
        *,
        operations: ChangeOperations,
        store: SQLiteChangeSetStore,
        workspace_key: str,
    ) -> None:
        self._operations = operations
        self._store = store
        self._workspace_key = workspace_key

    async def diff(self, intent: CommandIntent) -> CommandOutcome:
        if len(intent.arguments) > 1:
            return error("invalid_arguments", "Usage: /diff [change_set_id]")
        explicit = intent.arguments[0] if intent.arguments else None
        identifier = explicit or await self._latest_identifier()
        if identifier is None:
            return result(DiffCommandPayload())
        try:
            content = await self._operations.diff(identifier)
        except ChangeSetNotFound:
            return error(
                "change_set_not_found",
                "No matching ChangeSet. Try /diff for the latest workspace record.",
            )
        except ChangeLifecycleError:
            return error(
                "invalid_change_lifecycle",
                "ChangeSet is not in the required lifecycle.",
            )
        if not content:
            content = (
                "No recorded file changes in this selection. "
                "Shell and external effects may be untracked."
            )
            earlier = await self._store.previous_identifier(
                self._workspace_key, identifier
            )
            if earlier:
                content += (
                    f" Review the preceding workspace record with /diff {earlier}"
                )
        return result(DiffCommandPayload(change_set_id=identifier, content=content))

    async def undo(self, intent: CommandIntent) -> CommandOutcome:
        return await self._change(intent, action="undo")

    async def redo(self, intent: CommandIntent) -> CommandOutcome:
        return await self._change(intent, action="redo")

    async def _change(
        self,
        intent: CommandIntent,
        *,
        action: Literal["undo", "redo"],
    ) -> CommandOutcome:
        if len(intent.arguments) > 1:
            return error("invalid_arguments", f"Usage: /{action} [change_set_id]")
        identifier = (
            intent.arguments[0] if intent.arguments else await self._latest_identifier()
        )
        if identifier is None:
            return error(
                "change_set_not_found",
                "No matching ChangeSet. Try /diff for the latest workspace record.",
            )
        try:
            changed = (
                await self._operations.undo(identifier)
                if action == "undo"
                else await self._operations.redo(identifier)
            )
        except ChangeSetNotFound:
            return error(
                "change_set_not_found",
                "No matching ChangeSet. Try /diff for the latest workspace record.",
            )
        except ChangeConflict:
            return await self._target_error(
                identifier,
                "workspace_conflict",
                "File history or workspace content conflicts. Keep your edits.",
            )
        except ChangeNotReversible:
            return await self._target_error(
                identifier,
                "change_not_reversible",
                "No reversible files. Check shell effects manually.",
            )
        except ChangeLifecycleError:
            required = "applied" if action == "undo" else "undone"
            return await self._target_error(
                identifier,
                "invalid_change_lifecycle",
                f"/{action} requires an {required} ChangeSet.",
            )
        warning = changed.warning
        if not changed.restored_paths:
            warning = "No files were restored. Only the journal status changed." + (
                f" {warning}" if warning else ""
            )
        return result(
            ChangeCommandPayload(
                action=action,
                change_set_id=changed.change_set_id,
                lifecycle=changed.lifecycle.value,
                restored_paths=changed.restored_paths,
                warning=warning,
            )
        )

    async def _target_error(
        self, identifier: str, code: str, message: str
    ) -> CommandError:
        record = await self._store.get(identifier)
        if (
            record is None
            or record.workspace_key != self._workspace_key
            or record.id != identifier
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", identifier)
        ):
            return error(
                code, "Check the workspace and use /diff to review its latest record."
            )
        return error(
            code,
            f"{message} Record ({record.lifecycle.value}). "
            f"Review with /diff {identifier}",
        )

    async def _latest_identifier(self) -> str | None:
        latest = await self._store.latest(self._workspace_key)
        return latest.id if latest is not None else None
