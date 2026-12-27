from __future__ import annotations

import json
import os
from pathlib import Path
from typing import cast

from pydantic import BaseModel, Field, JsonValue

from awesome_agent.core.changes import ChangeJournal
from awesome_agent.core.tools.command_policy import (
    CommandPolicyAction,
    evaluate_command,
    host_shell_dialect,
)
from awesome_agent.core.tools.context import (
    ToolExecutionContext,
    ToolHandler,
)
from awesome_agent.core.tools.contracts import (
    MAX_TOOL_CONTENT_CHARS,
    ToolArguments,
    ToolErrorCode,
    ToolExecutionOrigin,
    ToolInvocationDescription,
    ToolOutput,
    ToolPresentation,
)
from awesome_agent.core.tools.errors import ExpectedToolFailure, ToolInvariantError
from awesome_agent.core.tools.policy import (
    resolve_workspace_path,
    validate_workspace_path_syntax,
)
from awesome_agent.core.tools.process import ProcessResult, ShellExecutionBackend
from awesome_agent.safety.redaction import redact_text

_EXECUTE_CLEANUP_BUDGET_SECONDS = 10.0


class ExecuteArguments(ToolArguments):
    command: str = Field(min_length=1, max_length=8_000)
    cwd: str = "."
    timeout_seconds: float = Field(default=60.0, gt=0, le=600.0)
    max_output_chars: int = Field(default=30_000, ge=1_000, le=200_000)


def _command_summary(command: str) -> str:
    text = redact_text(command).text
    return text if len(text) <= 2_000 else text[:1_999] + "…"


def describe_execute(arguments: BaseModel) -> ToolInvocationDescription:
    options = cast(ExecuteArguments, arguments)
    cwd = json.dumps(options.cwd, ensure_ascii=False)
    prompt = f"Run in {cwd} (timeout {options.timeout_seconds}s)?"
    if len(prompt) > 2_000:
        raise ExpectedToolFailure(
            ToolErrorCode.INVALID_ARGUMENTS,
            "Working directory is too long to review. Use a shorter workspace path.",
        )
    return ToolInvocationDescription(
        verb="Run",
        display_target=_command_summary(options.command),
        approval_operation="run",
        approval_target=options.command,
        approval_prompt=prompt,
    )


def resolve_execute_timeout(arguments: BaseModel) -> float:
    options = cast(ExecuteArguments, arguments)
    return options.timeout_seconds + _EXECUTE_CLEANUP_BUDGET_SECONDS


def admit_execute(
    arguments: BaseModel,
    context: ToolExecutionContext,
) -> None:
    """Bind cwd and apply the command circuit breaker before permission policy."""

    options = cast(ExecuteArguments, arguments)
    validate_workspace_path_syntax(options.cwd)
    cwd = resolve_workspace_path(
        context.workspace,
        options.cwd,
        must_exist=True,
        expected_kind="directory",
    )
    decision = evaluate_command(
        options.command,
        dialect=host_shell_dialect(),
        cwd=cwd.resolved,
        workspace=context.workspace.canonical_path,
    )
    if decision.action is CommandPolicyAction.DENY:
        raise ExpectedToolFailure(
            ToolErrorCode.PERMISSION_DENIED,
            decision.reason,
        )


def _sanitized_environment() -> dict[str, str]:
    denied_suffixes = ("_API_KEY", "_TOKEN", "_SECRET", "PASSWORD")
    return {
        name: value
        for name, value in os.environ.items()
        if not name.upper().endswith(denied_suffixes)
    }


def _shell_argv(command: str) -> list[str]:
    if os.name == "nt":
        return [
            os.environ.get("COMSPEC", "cmd.exe"),
            "/d",
            "/s",
            "/c",
            "%AWESOME_EXEC_COMMAND%",
        ]
    return ["/bin/sh", "-lc", command]


def _bounded_stream(text: str, budget: int) -> str:
    """Fit the escaped JSON payload without splitting an escape sequence."""
    if len(json.dumps(text[:budget], ensure_ascii=False)) - 2 <= budget:
        return text[:budget]
    low, high = 0, min(budget, len(text))
    while low < high:
        mid = (low + high + 1) // 2
        if len(json.dumps(text[:mid], ensure_ascii=False)) - 2 <= budget:
            low = mid
        else:
            high = mid - 1
    return text[:low]


def _process_observation(
    result: ProcessResult,
    stdout: str,
    stderr: str,
    *,
    origin: ToolExecutionOrigin,
) -> tuple[str | None, dict[str, JsonValue]]:
    facts: dict[str, JsonValue] = {
        "exit_code": None if result.timed_out else result.exit_code,
        "timed_out": result.timed_out,
        "stdout_truncated": result.stdout_truncated,
        "stderr_truncated": result.stderr_truncated,
    }
    if result.timed_out or origin is ToolExecutionOrigin.DIRECT:
        return None, facts

    def encode(out: str, err: str) -> str:
        return json.dumps(
            {**facts, "stdout": out, "stderr": err},
            ensure_ascii=False,
            separators=(",", ":"),
        )

    if len(stdout) + len(stderr) <= MAX_TOOL_CONTENT_CHARS:
        complete = encode(stdout, stderr)
        if len(complete) <= MAX_TOOL_CONTENT_CHARS:
            return complete, facts

    # Share the available space, giving each stream any unused space from the other.
    # Changing a truncation flag from false to true can only shorten the envelope.
    space = MAX_TOOL_CONTENT_CHARS - len(encode("", ""))
    stdout_size = len(json.dumps(stdout[:space], ensure_ascii=False)) - 2
    stderr_size = len(json.dumps(stderr[:space], ensure_ascii=False)) - 2
    out = _bounded_stream(stdout, max(space // 2, space - stderr_size))
    err = _bounded_stream(stderr, max(space - space // 2, space - stdout_size))
    facts["stdout_truncated"] = result.stdout_truncated or len(out) < len(stdout)
    facts["stderr_truncated"] = result.stderr_truncated or len(err) < len(stderr)
    return encode(out, err), facts


def create_execute_handler(
    journal: ChangeJournal,
    process_runner: ShellExecutionBackend,
) -> ToolHandler:
    async def execute(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        options = cast(ExecuteArguments, arguments)
        if context.change_set_id is None:
            raise ToolInvariantError("execute requires an open ChangeSet.")
        lexical_cwd = context.workspace.canonical_path / Path(options.cwd)
        if lexical_cwd.is_symlink():
            raise ExpectedToolFailure(
                ToolErrorCode.PERMISSION_DENIED,
                "Shell working directory cannot be a symlink.",
                metadata={"cwd": options.cwd},
            )
        cwd = resolve_workspace_path(
            context.workspace,
            options.cwd,
            must_exist=True,
            expected_kind="directory",
        )
        decision = evaluate_command(
            options.command,
            dialect=host_shell_dialect(),
            cwd=cwd.resolved,
            workspace=context.workspace.canonical_path,
        )
        if decision.action is CommandPolicyAction.DENY:
            raise ExpectedToolFailure(
                ToolErrorCode.PERMISSION_DENIED,
                decision.reason,
            )
        environment = _sanitized_environment()
        if os.name == "nt":
            environment["AWESOME_EXEC_COMMAND"] = options.command
        await journal.record_execute(
            change_set_id=context.change_set_id,
            command=redact_text(options.command).text,
            observed_paths=[],
        )
        result = await process_runner.run(
            argv=_shell_argv(options.command),
            cwd=cwd.resolved,
            environment=environment,
            timeout_seconds=options.timeout_seconds,
            max_output_chars=options.max_output_chars,
        )
        stdout = redact_text(result.stdout)
        stderr = redact_text(result.stderr)
        observation, metadata = _process_observation(
            result, stdout.text, stderr.text, origin=context.origin
        )
        metadata["duration_ms"] = result.duration_ms
        metadata["redacted"] = stdout.redacted or stderr.redacted
        if result.timed_out:
            raise ExpectedToolFailure(
                ToolErrorCode.TIMEOUT,
                "Command execution timed out (timed_out=true, exit_code=unknown).",
                metadata=metadata,
            )
        content = stdout.text
        if stderr.text:
            content = f"{content}\n[stderr]\n{stderr.text}" if content else stderr.text
        return ToolOutput(
            content=observation if observation is not None else content,
            metadata=metadata,
            presentation=ToolPresentation(
                verb="Run",
                target=_command_summary(options.command),
                outcome="Completed" if result.exit_code == 0 else "Failed",
                summary=f"Exit code {result.exit_code}",
                detail=content[:4_000] or None,
            ),
        )

    return execute
