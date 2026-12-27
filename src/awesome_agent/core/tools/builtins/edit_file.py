from __future__ import annotations

from typing import cast

from pydantic import BaseModel, Field

from awesome_agent.core.changes import ChangeJournal, NodeSnapshot
from awesome_agent.core.changes.errors import ChangeCapacityExceeded
from awesome_agent.core.changes.models import FileChangeKind, FileNodeType
from awesome_agent.core.filesystem import (
    MutationTargetChanged,
    WorkspaceFileTooLarge,
)
from awesome_agent.core.tools.builtins.read_file import MAX_FILE_BYTES
from awesome_agent.core.tools.context import ToolExecutionContext, ToolHandler
from awesome_agent.core.tools.contracts import (
    ToolArguments,
    ToolErrorCode,
    ToolOutput,
    ToolPresentation,
)
from awesome_agent.core.tools.errors import ExpectedToolFailure, ToolInvariantError
from awesome_agent.core.tools.filesystem import WorkspaceFileTransaction
from awesome_agent.core.tools.policy import resolve_workspace_path


class EditFileArguments(ToolArguments):
    path: str
    old_string: str = Field(min_length=1, max_length=200_000)
    new_string: str = Field(max_length=200_000)
    replace_all: bool = False


def create_edit_file_handler(journal: ChangeJournal) -> ToolHandler:
    async def edit_file(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        options = cast(EditFileArguments, arguments)
        if context.change_set_id is None:
            raise ToolInvariantError("edit_file requires an open ChangeSet.")
        safe = resolve_workspace_path(
            context.workspace,
            options.path,
            must_exist=True,
            expected_kind="file",
        )
        try:
            with WorkspaceFileTransaction(safe) as transaction:
                opened = transaction.read_regular(max_bytes=MAX_FILE_BYTES)
                assert opened is not None
                text, occurrences, capture_bytes = _plan_edit(
                    opened.data,
                    options,
                    safe.relative.as_posix(),
                )
                await journal.preflight_batch(
                    change_set_id=context.change_set_id,
                    additional_nodes=1,
                    additional_bytes=capture_bytes,
                )
                content = text.replace(
                    options.old_string, options.new_string, occurrences
                ).encode("utf-8")
                mode = opened.snapshot.mode
                change = await journal.apply_file_mutation(
                    change_set_id=context.change_set_id,
                    kind=FileChangeKind.UPDATED,
                    intended_after=NodeSnapshot(FileNodeType.FILE, content, mode),
                    target=transaction.replace_mutation(
                        before=opened,
                        content=content,
                        mode=mode,
                    ),
                )
        except ChangeCapacityExceeded as error:
            raise ExpectedToolFailure(
                ToolErrorCode.EXECUTION_FAILED,
                f"{error} Split the edit into smaller changes across Turns.",
                metadata={"path": safe.relative.as_posix()},
            ) from error
        except WorkspaceFileTooLarge as error:
            raise ExpectedToolFailure(
                ToolErrorCode.EXECUTION_FAILED,
                "File exceeds the 1 MiB edit limit.",
                metadata={"path": safe.relative.as_posix()},
            ) from error
        except MutationTargetChanged as error:
            raise ExpectedToolFailure(
                ToolErrorCode.CONFLICT,
                "Workspace path changed while the file was being opened.",
                metadata={"path": safe.relative.as_posix()},
            ) from error
        return ToolOutput(
            content=f"Edited {change.path}.",
            metadata={
                "path": change.path,
                "replacements": occurrences if options.replace_all else 1,
                "change_set_id": context.change_set_id,
            },
            presentation=ToolPresentation(
                verb="Edit",
                target=change.path,
                outcome="Updated",
                summary=(
                    f"{occurrences if options.replace_all else 1} "
                    f"{'replacement' if occurrences == 1 else 'replacements'}"
                ),
            ),
        )

    return edit_file


def _plan_edit(
    data: bytes,
    options: EditFileArguments,
    relative_path: str,
) -> tuple[str, int, int]:
    if b"\x00" in data:
        raise ExpectedToolFailure(
            ToolErrorCode.EXECUTION_FAILED,
            "Binary files cannot be edited as text.",
            metadata={"path": relative_path},
        )
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise ExpectedToolFailure(
            ToolErrorCode.EXECUTION_FAILED,
            "File is not valid UTF-8 text.",
            metadata={"path": relative_path},
        ) from error

    occurrences = text.count(options.old_string)
    if occurrences == 0:
        raise ExpectedToolFailure(
            ToolErrorCode.NOT_FOUND,
            "Exact text was not found.",
            metadata={"path": relative_path},
        )
    if occurrences > 1 and not options.replace_all:
        raise ExpectedToolFailure(
            ToolErrorCode.CONFLICT,
            "Exact text occurs more than once; set replace_all to continue.",
            metadata={"path": relative_path},
        )

    # Match the Journal's distinct before/after snapshots. UTF-8 decoding
    # preserves BOM and newlines, and count() uses the same non-overlapping
    # matches as replace(). Never allocate the expanded text before admission.
    capture_bytes = len(data)
    if options.old_string != options.new_string:
        delta = len(options.new_string.encode("utf-8")) - len(
            options.old_string.encode("utf-8")
        )
        capture_bytes += len(data) + occurrences * delta
    return text, occurrences, capture_bytes
