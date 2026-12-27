from __future__ import annotations

from pydantic import TypeAdapter

from awesome_agent.agent.budgets import loop_exhaustion
from awesome_agent.agent.context import AgentRuntimeContext, PreparedAgentContext
from awesome_agent.agent.state import AgentState
from awesome_agent.modeling import ModelMessage, ToolDefinition

_MESSAGES: TypeAdapter[tuple[ModelMessage, ...]] = TypeAdapter(tuple[ModelMessage, ...])


def available_tools(
    state: AgentState, context: AgentRuntimeContext
) -> tuple[ToolDefinition, ...]:
    if (
        loop_exhaustion(state, context.budget)
        or state["model_calls"] >= context.budget.model_calls - 1
    ):
        return ()
    return tuple(
        ToolDefinition(
            name=spec.name, description=spec.description, input_schema=spec.input_schema
        )
        for spec in context.tool_catalog()
    )


def _apply(state: AgentState, prepared: PreparedAgentContext) -> None:
    state["messages"] = [
        message.model_dump(mode="json") for message in prepared.messages
    ]
    state["context_manifest"] = list(prepared.manifest)
    state["context_estimated_tokens"] = prepared.estimated_input_tokens
    state["context_effective_limit"] = prepared.effective_input_limit


async def fit_input(
    state: AgentState,
    context: AgentRuntimeContext,
    *,
    prepared: PreparedAgentContext | None = None,
    compressed: bool = False,
    tools: tuple[ToolDefinition, ...] | None = None,
) -> int | None:
    """Fit the next request while preserving the checkpoint's message-only estimate."""
    if prepared is not None:
        _apply(state, prepared)
    if tools is None:
        tools = available_tools(state, context)
    tool_cost = context.context_token_estimator(tools)
    limit = state["context_effective_limit"]
    total = state["context_estimated_tokens"] + tool_cost
    if total > limit and context.rebalance_context is not None:
        rebuilt = await context.rebalance_context(state, tool_cost)
        if (
            rebuilt is not None
            and rebuilt.effective_input_limit == limit
            and context.context_token_estimator(rebuilt.messages)
            == rebuilt.estimated_input_tokens
        ):
            prepared = rebuilt
            _apply(state, prepared)
            total = state["context_estimated_tokens"] + tool_cost
    if prepared is not None:
        await _record_context(context, prepared, compressed=compressed)
    if total > limit:
        state["termination_reason"] = "context_unrecoverable"
        state["compression_requested"] = False
        state["compression_reason"] = None
        await context.event_projector.project_warning(
            code="context_unrecoverable",
            message=(
                "Required messages, tools and observations exceed the input limit. "
                "Reduce explicit context or increase total_context_tokens."
            ),
        )
        return None
    return total


async def checked_messages(
    state: AgentState, context: AgentRuntimeContext, tools: tuple[ToolDefinition, ...]
) -> tuple[ModelMessage, ...] | None:
    raw = state["messages"]
    messages = _MESSAGES.validate_python(raw)
    state["context_estimated_tokens"] = context.context_token_estimator(messages)
    if await fit_input(state, context, tools=tools) is None:
        return None
    if state["messages"] is not raw:
        return _MESSAGES.validate_python(state["messages"])
    return messages


def crossed_threshold(
    state: AgentState, context: AgentRuntimeContext, total: int
) -> bool:
    """Check a single newly completed batch without retriggering on the same tail."""
    threshold = context.compression_threshold
    if threshold is None or total < threshold:
        return False
    batch_size = len(state["pending_tool_calls"]) + 1
    tail = _MESSAGES.validate_python(state["messages"][-batch_size:])
    return total - context.context_token_estimator(tail) < threshold


async def _record_context(
    context: AgentRuntimeContext, prepared: PreparedAgentContext, *, compressed: bool
) -> None:
    await context.context_snapshot_recorder(prepared.manifest)
    await context.event_projector.project_context(
        source_count=len(prepared.manifest),
        estimated_tokens=prepared.estimated_input_tokens,
        compressed=compressed,
    )
    if prepared.omitted_history_entries:
        span = prepared.omitted_history_span
        detail = f" within sequences {span[0]}-{span[1]}" if span else ""
        await context.event_projector.project_warning(
            code="context_history_omitted",
            message=(
                f"Omitted {prepared.omitted_history_entries} history entries{detail} "
                "to fit the input limit. Restate any essential constraints."
            ),
        )
