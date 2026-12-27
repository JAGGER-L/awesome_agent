from __future__ import annotations

import json
from dataclasses import dataclass

from awesome_agent.application.contracts import ChangeSetSummary
from awesome_agent.conversation import ThreadView, ToolActivityOrigin
from awesome_agent.core.changes import ChangeAnalyzer, ChangeLifecycle
from awesome_agent.core.changes.analysis import review_path_count
from awesome_agent.safety.redaction import redact_text
from awesome_agent.storage.changes import SQLiteChangeSetStore


@dataclass(frozen=True, slots=True)
class ChangeEvidence:
    """Associate journal facts with a Turn, never with a guessed tool call."""

    store: SQLiteChangeSetStore
    analyzer: ChangeAnalyzer
    workspace_key: str

    async def latest_file_count(self, thread_id: str) -> int:
        record = await self.store.latest_sealed_for_thread(
            self.workspace_key, thread_id
        )
        if record is None or record.lifecycle is not ChangeLifecycle.APPLIED:
            return 0
        return review_path_count(record.files)

    async def page_summaries(self, view: ThreadView) -> tuple[ChangeSetSummary, ...]:
        records = await self.store.for_turns(
            self.workspace_key, view.thread.id, tuple(turn.id for turn in view.turns)
        )
        # Direct operations have no Turn. Only their own page activities link them.
        seen: set[str] = set()
        for activity in view.tool_activities:
            identifier = activity.change_set_id
            if (
                not identifier
                or identifier in seen
                or activity.origin is not ToolActivityOrigin.DIRECT
                or activity.thread_id != view.thread.id
            ):
                continue
            seen.add(identifier)
            direct = await self.store.get(identifier)
            if (
                direct is not None
                and direct.id == identifier
                and direct.workspace_key == self.workspace_key
                and direct.turn_id is None
            ):
                records.append((direct, activity.operation_id))
        summaries: list[ChangeSetSummary] = []
        for record, operation_id in records:
            changes = await self.analyzer.summarize_record(record)
            if not changes and operation_id is not None:
                continue
            summaries.append(
                ChangeSetSummary(
                    change_set_id=record.id,
                    turn_id=record.turn_id,
                    operation_id=operation_id,
                    lifecycle=record.lifecycle.value,
                    changes=changes,
                    created_at=record.created_at,
                    sealed_at=record.sealed_at,
                )
            )
        return tuple(summaries)

    async def recovery_target(
        self, thread_id: str, turn_id: str, *, fallback: str
    ) -> str:
        records = await self.store.for_turns(self.workspace_key, thread_id, (turn_id,))
        if not records:
            return fallback
        lines = ["Turn records only. They cannot confirm this call or later edits."]
        for record, operation_id in reversed(records):
            audit = (
                "No linked tool activity"
                if operation_id is None
                else "Linked tool activity"
            )
            paths = {change.path: change.kind.value for change in record.files}
            line = f"/diff {record.id} ({record.lifecycle.value}). {audit}. "
            if paths:
                samples = [
                    f"{kind} {json.dumps(redact_text(path).text, ensure_ascii=False)}"
                    for path, kind in list(paths.items())[:5]
                ]
                line += f"{len(paths)} recorded path(s), last edits: " + ", ".join(
                    samples
                )
                if len(paths) > 5:
                    line += " (more paths in diff)"
            else:
                line += "No recorded file changes."
            lines.append(line)
            if sum(map(len, lines)) + 3 * (len(lines) - 1) > 7900:
                return (
                    " | ".join(lines)[:7900]
                    + "… (preview truncated, review history after the decision)"
                )
        return " | ".join(lines)
