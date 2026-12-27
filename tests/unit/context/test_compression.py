import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any, cast

import pytest

from awesome_agent.config import BudgetConfig
from awesome_agent.context import (
    CompressionRequest,
    CompressionStatus,
    ThreadCompressor,
    estimate_messages,
    plan_compression,
)
from awesome_agent.conversation import (
    Thread,
    ThreadEntry,
    ThreadEntryKind,
    ThreadSummary,
    ThreadView,
    Turn,
    TurnStatus,
)
from awesome_agent.modeling import (
    AssistantMessage,
    GatewayEvent,
    ModelErrorCode,
    ModelErrorInfo,
    ModelRequest,
    ModelTurn,
    ModelUsage,
    ProviderRetrying,
    SelectedModel,
    StopReason,
    TextDelta,
    TurnCompleted,
    TurnFailed,
)


def _view(turn_count: int, summary: ThreadSummary | None = None) -> ThreadView:
    now = datetime.now(UTC)
    thread = Thread(
        id="thread_1",
        workspace_key="workspace_1",
        title="Thread",
        created_at=now,
        updated_at=now,
    )
    entries: list[ThreadEntry] = []
    turns: list[Turn] = []
    sequence = 1
    for index in range(turn_count):
        user = ThreadEntry(
            id=f"user_{index}",
            thread_id=thread.id,
            sequence=sequence,
            kind=ThreadEntryKind.USER_MESSAGE,
            content=f"question {index}",
            client_message_id=f"client_{index}",
            created_at=now,
        )
        assistant = ThreadEntry(
            id=f"assistant_{index}",
            thread_id=thread.id,
            sequence=sequence + 1,
            kind=ThreadEntryKind.ASSISTANT_MESSAGE,
            content=f"answer {index}",
            created_at=now,
        )
        entries.extend((user, assistant))
        turns.append(
            Turn(
                id=f"turn_{index}",
                thread_id=thread.id,
                checkpoint_key=f"turn_{index}",
                status=TurnStatus.COMPLETED,
                provider="deepseek",
                model="deepseek/deepseek-v4-flash",
                budgets=BudgetConfig(),
                user_entry_id=user.id,
                assistant_entry_id=assistant.id,
                completed_at=now,
                created_at=now,
                updated_at=now,
            )
        )
        sequence += 2
    return ThreadView(
        thread=thread,
        entries=tuple(entries),
        turns=tuple(turns),
        summary=summary,
    )


@pytest.mark.parametrize("turn_count", range(9))
def test_plan_keeps_latest_four_completed_turns(turn_count: int) -> None:
    plan = plan_compression(_view(turn_count))

    expected = max(0, turn_count - 4)
    assert plan.candidate_turn_count == expected
    assert plan.covered_entry_sequence == expected * 2
    assert len(plan.entries) == expected * 2


def test_second_plan_uses_previous_summary_and_only_new_entries() -> None:
    summary = ThreadSummary(
        thread_id="thread_1",
        content="prior summary",
        content_hash="a" * 64,
        covered_entry_sequence=2,
        covered_turn_count=1,
        estimated_tokens=10,
        provider="deepseek",
        model="deepseek/deepseek-v4-flash",
        updated_at=datetime.now(UTC),
    )

    plan = plan_compression(_view(6, summary))

    assert plan.previous_summary == "prior summary"
    assert [entry.sequence for entry in plan.entries] == [3, 4]
    assert plan.covered_entry_sequence == 4
    assert plan.candidate_turn_count == 2


@pytest.mark.parametrize("status", [TurnStatus.CANCELLED, TurnStatus.FAILED])
def test_compression_excludes_noncompleted_turns_between_candidates(
    status: TurnStatus,
) -> None:
    view = _view(7)
    cancelled = view.turns[1].model_copy(
        update={
            "status": status,
            "assistant_entry_id": None,
            "error_code": "interrupted",
        }
    )
    view = view.model_copy(
        update={
            "turns": (view.turns[0], cancelled, *view.turns[2:]),
            "entries": tuple(e for e in view.entries if e.id != "assistant_1"),
        }
    )
    plan = plan_compression(view)
    assert [e.sequence for e in plan.entries] == [1, 2, 5, 6]
    assert plan.covered_entry_sequence == 6
    assert plan.candidate_turn_count == 2


class FakeGateway:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.requests: list[ModelRequest] = []

    async def complete(
        self, selected: SelectedModel, request: ModelRequest
    ) -> ModelTurn:
        del selected
        self.requests.append(request)
        if self.fail:
            raise RuntimeError("provider failed")
        return ModelTurn(
            provider="deepseek",
            model="deepseek/deepseek-v4-flash",
            assistant=AssistantMessage(content="new summary"),
            stop_reason=StopReason.COMPLETED,
            usage=ModelUsage(input_tokens=20, output_tokens=5),
        )


class RetryingStreamGateway:
    def __init__(self) -> None:
        self.attempts = 0

    async def stream(
        self,
        selected: SelectedModel,
        request: ModelRequest,
    ) -> AsyncIterator[GatewayEvent]:
        del request
        self.attempts += 1
        yield ProviderRetrying(
            attempt=2,
            maximum=2,
            delay_seconds=0,
            error_code=ModelErrorCode.RATE_LIMIT,
        )
        self.attempts += 1
        yield TurnCompleted(
            turn=ModelTurn(
                provider=selected.provider,
                model=selected.model,
                assistant=AssistantMessage(content="retry summary"),
                stop_reason=StopReason.COMPLETED,
                usage=ModelUsage(provider_retries=1),
            )
        )

    async def complete(self, selected: object, request: object) -> ModelTurn:
        del selected, request
        raise AssertionError("bounded compression must consume the event stream")


class PartialFailureStreamGateway:
    async def stream(
        self,
        selected: SelectedModel,
        request: ModelRequest,
    ) -> AsyncIterator[GatewayEvent]:
        del request
        yield TextDelta(text="partial summary must be ignored")
        yield TurnFailed(
            error=ModelErrorInfo(
                code=ModelErrorCode.CONTEXT_LENGTH,
                message="too long",
                retryable=False,
                provider=selected.provider,
            )
        )

    async def complete(self, selected: object, request: object) -> ModelTurn:
        del selected, request
        raise AssertionError("bounded compression must consume the event stream")


class CancellingStreamGateway:
    async def stream(
        self,
        selected: SelectedModel,
        request: ModelRequest,
    ) -> AsyncIterator[GatewayEvent]:
        del selected, request
        raise asyncio.CancelledError
        if False:
            yield TextDelta(text="unreachable")

    async def complete(self, selected: object, request: object) -> ModelTurn:
        del selected, request
        raise AssertionError("bounded compression must consume the event stream")


@pytest.mark.asyncio
async def test_compressor_uses_tools_disabled_and_returns_usage() -> None:
    gateway = FakeGateway()
    compressor = ThreadCompressor(cast(Any, gateway))

    result = await compressor.compact(
        CompressionRequest(
            effective_input_limit=203_162,
            view=_view(5),
            provider="deepseek",
            model="deepseek/deepseek-v4-flash",
        )
    )

    assert result.status is CompressionStatus.COMPLETED
    assert result.summary is not None
    assert result.summary.covered_turn_count == 1
    assert result.usage.input_tokens == 20
    request = gateway.requests[0]
    assert request.tools == ()


@pytest.mark.asyncio
async def test_very_long_history_advances_only_over_whole_bounded_prefixes() -> None:
    view = _view(9)
    entries = tuple(
        item.model_copy(update={"content": f"entry_{item.sequence} " + ("x" * 119_000)})
        for item in view.entries
    )
    view = view.model_copy(update={"entries": entries})
    gateway = FakeGateway()
    compressor = ThreadCompressor(cast(Any, gateway))
    end = 0
    for _ in range(6):
        result = await compressor.compact(
            CompressionRequest(
                effective_input_limit=203_162,
                view=view,
                provider="deepseek",
                model="deepseek/deepseek-v4-flash",
            )
        )
        if result.status is CompressionStatus.NOOP:
            break
        assert result.summary is not None
        new_end = result.summary.covered_entry_sequence
        assert end < new_end <= 10 and new_end % 2 == 0
        assert result.summary.covered_turn_count == new_end // 2
        request = gateway.requests[-1]
        assert estimate_messages(request.messages) <= 203_162
        body = request.messages[-1].content
        assert ("[Previous summary]" in body) == bool(end)
        for seq in range(1, 19):
            assert (f"entry_{seq} " in body) == (end < seq <= new_end)
        end = new_end
        view = view.model_copy(update={"summary": result.summary})
    assert end == 10
    assert result.status is CompressionStatus.NOOP
    assert len(gateway.requests) >= 2


@pytest.mark.asyncio
async def test_failure_returns_no_summary_and_does_not_advance_coverage() -> None:
    result = await ThreadCompressor(cast(Any, FakeGateway(fail=True))).compact(
        CompressionRequest(
            effective_input_limit=203_162,
            view=_view(5),
            provider="deepseek",
            model="deepseek/deepseek-v4-flash",
        )
    )

    assert result.status is CompressionStatus.FAILED
    assert result.summary is None
    assert result.error_code == "compression_failed"


@pytest.mark.asyncio
async def test_turn_compression_retry_budget_stops_before_the_next_attempt() -> None:
    gateway = RetryingStreamGateway()

    result = await ThreadCompressor(cast(Any, gateway)).compact(
        CompressionRequest(
            effective_input_limit=203_162,
            view=_view(5),
            provider="deepseek",
            model="deepseek/deepseek-v4-flash",
            max_provider_retries=0,
        )
    )

    assert result.status is CompressionStatus.FAILED
    assert result.error_code == "compression_retry_budget_exhausted"
    assert result.usage.provider_retries == 0
    assert gateway.attempts == 1


@pytest.mark.asyncio
async def test_turn_compression_uses_only_the_reserved_retry_attempt() -> None:
    gateway = RetryingStreamGateway()

    result = await ThreadCompressor(cast(Any, gateway)).compact(
        CompressionRequest(
            effective_input_limit=203_162,
            view=_view(5),
            provider="deepseek",
            model="deepseek/deepseek-v4-flash",
            max_provider_retries=1,
        )
    )

    assert result.status is CompressionStatus.COMPLETED
    assert result.summary is not None
    assert result.summary.content == "retry summary"
    assert result.usage.provider_retries == 1
    assert gateway.attempts == 2


@pytest.mark.asyncio
async def test_bounded_compression_discards_partial_and_propagates_cancel() -> None:
    partial = await ThreadCompressor(cast(Any, PartialFailureStreamGateway())).compact(
        CompressionRequest(
            effective_input_limit=203_162,
            view=_view(5),
            provider="deepseek",
            model="deepseek/deepseek-v4-flash",
            max_provider_retries=0,
        )
    )
    assert partial.status is CompressionStatus.FAILED
    assert partial.summary is None
    assert partial.error_code == "compression_failed"

    with pytest.raises(asyncio.CancelledError):
        await ThreadCompressor(cast(Any, CancellingStreamGateway())).compact(
            CompressionRequest(
                effective_input_limit=203_162,
                view=_view(5),
                provider="deepseek",
                model="deepseek/deepseek-v4-flash",
                max_provider_retries=0,
            )
        )
