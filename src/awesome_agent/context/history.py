from __future__ import annotations

from collections.abc import Iterator

from awesome_agent.conversation import (
    ThreadEntry,
    ThreadEntryKind,
    ThreadView,
    TurnStatus,
)


def eligible_history(
    view: ThreadView, *, after: int, through: int
) -> Iterator[tuple[ThreadEntry, str | None]]:
    """Yield complete Turn pairs and direct commands in the requested interval."""

    entries = {
        entry.id: entry for entry in view.entries if after < entry.sequence <= through
    }
    owners: dict[str, str] = {}
    for turn in view.turns:
        if turn.status is not TurnStatus.COMPLETED or turn.assistant_entry_id is None:
            continue
        user = entries.get(turn.user_entry_id)
        answer = entries.get(turn.assistant_entry_id)
        if user is not None and answer is not None and user.sequence < answer.sequence:
            owners[user.id] = owners[answer.id] = turn.id
    for entry in sorted(entries.values(), key=lambda item: item.sequence):
        if entry.kind is ThreadEntryKind.DIRECT_COMMAND:
            yield entry, None
        elif entry.id in owners:
            yield entry, owners[entry.id]
