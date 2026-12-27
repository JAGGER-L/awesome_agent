"""Bounded, read-only metadata for the last retained context snapshot."""

from pathlib import Path, PureWindowsPath

from awesome_agent.application.command_results import (
    ContextDetailsCommandPayload,
    ContextFilePreview,
)
from awesome_agent.context import (
    ContextBudgetTooSmall,
    ContextManifestItem,
    ContextSourceKind,
    calculate_context_budget,
)
from awesome_agent.context.history import eligible_history
from awesome_agent.conversation import ThreadView
from awesome_agent.core.tools.policy import is_sensitive_workspace_path
from awesome_agent.safety import redact_text


def _input_limit(total: int, model_limit: int) -> int | None:
    try:
        return calculate_context_budget(total, model_limit).effective_input_limit
    except ContextBudgetTooSmall:
        return None


def _display_path(raw: str) -> str:
    path = Path(raw)
    if (
        "\\" in raw
        or PureWindowsPath(raw).anchor
        or path.is_absolute()
        or ".." in PureWindowsPath(raw).parts
        or not raw.isprintable()
        or is_sensitive_workspace_path(path)
    ):
        return "[hidden]"
    safe = redact_text(raw).text
    return safe if len(safe) <= 160 else safe[:159] + "…"


def context_details(
    view: ThreadView, *, configured: int, model_limit: int
) -> ContextDetailsCommandPayload:
    anchor = next(
        (turn for turn in reversed(view.turns) if turn.context_manifest), None
    )
    current_limit = _input_limit(configured, model_limit)
    if anchor is None:
        return ContextDetailsCommandPayload(
            current_input_limit=current_limit,
            snapshot_estimated_tokens=0,
            truncated_sources=0,
            file_count=0,
            files=(),
        )

    items = tuple(
        ContextManifestItem.model_validate(raw) for raw in anchor.context_manifest
    )
    files = [item for item in items if item.kind is ContextSourceKind.EXPLICIT_PATH]
    summary = next(
        (item for item in items if item.kind is ContextSourceKind.THREAD_SUMMARY), None
    )
    end = summary.covered_sequence_end if summary else None
    start = next(
        (entry.sequence for entry in view.entries if entry.id == anchor.user_entry_id),
        None,
    )
    retained = {
        item.covered_sequence_end
        for item in items
        if item.kind
        in (ContextSourceKind.RECENT_TURNS, ContextSourceKind.DIRECT_COMMAND)
    }
    # A later /compact, direct command or cancelled Turn cannot change this snapshot.
    omitted = None
    if start is not None and (not summary or end is not None) and None not in retained:
        omitted = sum(
            entry.sequence not in retained
            for entry, _ in eligible_history(view, after=end or 0, through=start - 1)
        )
    total = anchor.budgets.total_context_tokens
    return ContextDetailsCommandPayload(
        current_input_limit=current_limit,
        snapshot_turn_id=anchor.id,
        snapshot_input_limit=_input_limit(total, total),
        snapshot_estimated_tokens=sum(item.estimated_tokens for item in items),
        omitted_history_entries=omitted,
        summary_through=end,
        truncated_sources=sum(item.truncated for item in items),
        file_count=len(files),
        files=tuple(
            ContextFilePreview(
                path=_display_path(item.source_id),
                estimated_tokens=item.estimated_tokens,
                truncated=item.truncated,
            )
            for item in files[:8]
        ),
    )
