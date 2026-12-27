import asyncio
import warnings
from dataclasses import replace
from pathlib import Path
from typing import ClassVar, cast
from unittest.mock import AsyncMock

import pytest
from pydantic import (
    BaseModel,
    ConfigDict,
    JsonValue,
    ValidationError,
    model_validator,
)

from awesome_agent.core.citations import Citation
from awesome_agent.core.events import (
    CollectingEventSink,
    EventEmitter,
    EventEnvelope,
    EventType,
)
from awesome_agent.core.tools import (
    ExpectedToolFailure,
    ToolActivityDraft,
    ToolActivityWriter,
    ToolErrorCode,
    ToolExecutionContext,
    ToolExecutionOrigin,
    ToolHandler,
    ToolInvocationDescription,
    ToolOutput,
    ToolPresentation,
    ToolRequest,
    ToolSpec,
    ToolStatus,
)
from awesome_agent.core.tools.builtins.web_fetch import create_web_fetch_registration
from awesome_agent.core.tools.builtins.web_search import create_web_search_registration
from awesome_agent.core.tools.context import CapabilityQuotaLedger
from awesome_agent.core.tools.errors import ToolInvariantError
from awesome_agent.core.tools.executor import ToolExecutor
from awesome_agent.core.tools.permissions import (
    PermissionPolicy,
    PermissionSession,
    PolicyAction,
    PolicyDecision,
    PolicyRequest,
    ToolApprovalDecision,
    ToolApprovalRequest,
    ToolCapability,
)
from awesome_agent.core.tools.registry import (
    MAX_REGISTERED_TOOL_CATALOG_BYTES,
    MAX_REGISTERED_TOOLS,
    ApprovalTargetResolver,
    DuplicateToolName,
    RegisteredTool,
    ToolAdmitter,
    ToolDescriber,
    ToolRegistry,
    ToolRegistryLimitError,
    ToolReplaySafety,
    ToolTimeoutResolver,
)
from awesome_agent.core.workspace import resolve_workspace


class EmptyArguments(BaseModel):
    pass


async def handler(arguments: BaseModel, context: object) -> ToolOutput:
    return ToolOutput(content="ok")


class EchoArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    text: str


def test_expected_tool_failure_constructor_rejects_invalid_contract() -> None:
    with pytest.raises(TypeError, match="Invalid expected tool failure contract"):
        ExpectedToolFailure(
            cast(ToolErrorCode, "invalid"),
            cast(str, None),
            retryable=cast(bool, "yes"),
            metadata=cast(dict[str, JsonValue], {"value": float("nan")}),
        )


def execution_context(
    tmp_path: Path,
) -> tuple[ToolExecutionContext, CollectingEventSink, "CollectingActivityWriter"]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    identity = resolve_workspace(workspace)
    sink = CollectingEventSink()
    writer = CollectingActivityWriter()
    ticks = iter((1.0, 1.125, 2.0, 2.5, 3.0, 3.25))
    context = ToolExecutionContext(
        workspace=identity,
        thread_id="thread_1",
        operation_id="operation_1",
        turn_id="turn_1",
        origin=ToolExecutionOrigin.AGENT,
        emitter=EventEmitter(
            session_id="session_1",
            workspace_key=identity.key,
            sink=sink,
        ),
        activity_writer=writer,
        monotonic=lambda: next(ticks),
    )
    return context, sink, writer


class CollectingActivityWriter(ToolActivityWriter):
    def __init__(self) -> None:
        self.activities: dict[tuple[str, str], ToolActivityDraft] = {}

    async def finalize(self, activity: ToolActivityDraft) -> None:
        self.activities.setdefault((activity.operation_id, activity.call_id), activity)


@pytest.mark.asyncio
@pytest.mark.parametrize("fetch", [False, True])
async def test_outbound_preview_is_approval_only_and_omits_raw_web_arguments(
    tmp_path: Path, fetch: bool
) -> None:
    provider = AsyncMock()
    registered = (
        create_web_fetch_registration(provider)
        if fetch
        else create_web_search_registration(provider, blocked_domains=("example.org",))
    )
    registry = ToolRegistry()
    registry.register(
        spec=registered.spec,
        input_model=registered.input_model,
        handler=registered.handler,
        describe=registered.describe,
        admit=registered.admit,
    )
    context, sink, writer = execution_context(tmp_path)
    approvals: list[ToolApprovalRequest] = []

    async def deny(request: ToolApprovalRequest) -> ToolApprovalDecision:
        approvals.append(request)
        return ToolApprovalDecision.DENY

    context = replace(
        context,
        approval_resolver=deny,
        capability_quotas=CapabilityQuotaLedger({"network.read": 1}),
    )
    arguments: dict[str, JsonValue] = (
        {"url": "https://example.com/private-path?q=private-marker"}
        if fetch
        else {"query": "private-marker", "max_results": 3}
    )
    result = await ToolExecutor(registry).execute(
        ToolRequest(
            call_id="call_preview", tool_name=registered.spec.name, arguments=arguments
        ),
        context=context,
    )
    assert result.error and result.error.code == ToolErrorCode.PERMISSION_DENIED
    assert context.capability_quotas.used("network.read") == 0
    assert not provider.mock_calls
    [approval] = approvals
    assert "Tavily" in approval.prompt
    assert "private-marker" not in str(approval) and "private-path" not in str(approval)
    if fetch:
        preview = approval.prompt.partition(" for host ")[2]
        host, _, details = preview.partition(" with ")
        assert host == "example.com"
        assert details.startswith("1 query field")
        assert "URL" in approval.prompt and "characters" in approval.prompt
    else:
        assert "14 characters" in approval.prompt and "3 results" in approval.prompt
        assert "1 excluded domain" in approval.prompt
    durable = str(writer.activities) + str(sink.events)
    for private in (
        "example.com",
        "private-path",
        "private-marker",
        "Tavily Privacy",
        "excluded domain",
    ):
        assert private not in durable


class FailingActivityWriter(ToolActivityWriter):
    def __init__(self) -> None:
        self.calls = 0

    async def finalize(self, activity: ToolActivityDraft) -> None:
        del activity
        self.calls += 1
        raise RuntimeError("audit storage unavailable")


class BlockingActivityWriter(ToolActivityWriter):
    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.activities: dict[tuple[str, str], ToolActivityDraft] = {}

    async def finalize(self, activity: ToolActivityDraft) -> None:
        self.entered.set()
        await self.release.wait()
        self.activities.setdefault((activity.operation_id, activity.call_id), activity)


class FailingToolTerminalSink(CollectingEventSink):
    def __init__(self) -> None:
        super().__init__()
        self.terminal_attempts = 0

    async def emit(self, event: EventEnvelope) -> None:
        if event.event_type is EventType.TOOL_CANCELLED:
            self.terminal_attempts += 1
            raise BrokenPipeError("protocol output closed")
        await super().emit(event)


class BlockingToolTerminalSink(CollectingEventSink):
    def __init__(self) -> None:
        super().__init__()
        self.terminal_entered = asyncio.Event()
        self.release_terminal = asyncio.Event()
        self.terminal_attempts = 0

    async def emit(self, event: EventEnvelope) -> None:
        await super().emit(event)
        if event.event_type is EventType.TOOL_CANCELLED:
            self.terminal_attempts += 1
            self.terminal_entered.set()
            await self.release_terminal.wait()


class PreDeliveryBlockingToolTerminalSink(CollectingEventSink):
    def __init__(self) -> None:
        super().__init__()
        self.terminal_entered = asyncio.Event()
        self.release_terminal = asyncio.Event()
        self.terminal_attempts = 0

    async def emit(self, event: EventEnvelope) -> None:
        if event.event_type in {
            EventType.TOOL_COMPLETED,
            EventType.TOOL_FAILED,
        }:
            self.terminal_attempts += 1
            self.terminal_entered.set()
            await self.release_terminal.wait()
        await super().emit(event)


class PreDeliveryBlockingToolStartedSink(CollectingEventSink):
    def __init__(self) -> None:
        super().__init__()
        self.started_entered = asyncio.Event()

    async def emit(self, event: EventEnvelope) -> None:
        if event.event_type is EventType.TOOL_STARTED:
            self.started_entered.set()
            await asyncio.Event().wait()
        await super().emit(event)


def echo_registry(
    handler_override: ToolHandler | None = None,
    *,
    capability: str = "workspace.read",
) -> ToolRegistry:
    async def echo(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        assert isinstance(arguments, EchoArguments)
        return ToolOutput(content=arguments.text)

    registry = ToolRegistry()
    registry.register(
        spec=ToolSpec(
            name="echo",
            description="Echo text",
            input_schema=EchoArguments.model_json_schema(),
            capability=capability,
            read_only=True,
        ),
        input_model=EchoArguments,
        handler=echo if handler_override is None else handler_override,
    )
    return registry


def test_registry_preserves_falsey_describer() -> None:
    class FalseyDescriber:
        def __bool__(self) -> bool:
            return False

        def __call__(self, arguments: BaseModel) -> ToolInvocationDescription:
            del arguments
            return ToolInvocationDescription(
                verb="Echo",
                approval_operation="echo",
                approval_target="value",
            )

    describer = FalseyDescriber()
    registry = ToolRegistry()
    registry.register(
        spec=ToolSpec(
            name="echo",
            description="Echo text",
            input_schema=EchoArguments.model_json_schema(),
            capability="workspace.read",
            read_only=True,
        ),
        input_model=EchoArguments,
        handler=handler,
        describe=describer,
    )

    registered = registry.resolve("echo")
    assert registered is not None
    assert registered.describe is describer


@pytest.mark.asyncio
async def test_executor_runs_registration_policy_in_exact_order_once(
    tmp_path: Path,
) -> None:
    order: list[str] = []

    class OrderedArguments(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
        validation_order: ClassVar[list[str]] = order

        text: str

        @model_validator(mode="before")
        @classmethod
        def record_validation(cls, value: object) -> object:
            cls.validation_order.append("validate")
            return value

    class RecordingRegistry(ToolRegistry):
        def resolve(self, name: str) -> RegisteredTool | None:
            order.append("resolve")
            return super().resolve(name)

    class RecordingPolicy(PermissionPolicy):
        def evaluate(self, request: PolicyRequest) -> PolicyDecision:
            order.append("policy")
            return super().evaluate(request)

    def admit(arguments: BaseModel, context: ToolExecutionContext) -> None:
        assert isinstance(arguments, OrderedArguments)
        del context
        order.append("admit")

    def describe(arguments: BaseModel) -> ToolInvocationDescription:
        assert isinstance(arguments, OrderedArguments)
        order.append("describe")
        return ToolInvocationDescription(
            verb="Echo",
            display_target=arguments.text,
            approval_operation="echo",
            approval_target=arguments.text,
        )

    def timeout(arguments: BaseModel) -> float:
        assert isinstance(arguments, OrderedArguments)
        order.append("timeout")
        return 1.0

    async def ordered_handler(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        del arguments, context
        order.append("handler")
        return ToolOutput(content="ok")

    async def approve(request: ToolApprovalRequest) -> ToolApprovalDecision:
        assert request.target == "validated"
        order.append("approval")
        return ToolApprovalDecision.ALLOW_ONCE

    registry = RecordingRegistry()
    registry.register(
        spec=ToolSpec(
            name="echo",
            description="Echo text",
            input_schema=OrderedArguments.model_json_schema(),
            capability="workspace.write",
            read_only=False,
        ),
        input_model=OrderedArguments,
        handler=ordered_handler,
        describe=describe,
        admit=admit,
        replay_safety=ToolReplaySafety.REPLAYABLE,
        timeout_resolver=timeout,
    )
    order.clear()
    context, _, _ = execution_context(tmp_path)
    context = replace(context, approval_resolver=approve)

    result = await ToolExecutor(
        registry,
        permission_policy=RecordingPolicy(),
    ).execute(
        ToolRequest(
            call_id="call_order",
            tool_name="echo",
            arguments={"text": "validated"},
        ),
        context=context,
    )

    assert result.status is ToolStatus.SUCCESS
    assert order == [
        "resolve",
        "validate",
        "admit",
        "describe",
        "policy",
        "approval",
        "timeout",
        "handler",
    ]


@pytest.mark.asyncio
async def test_admission_failure_never_describes_or_asks_and_has_no_target(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    def deny(arguments: BaseModel, context: ToolExecutionContext) -> None:
        del arguments, context
        calls.append("admit")
        raise ExpectedToolFailure(
            ToolErrorCode.PERMISSION_DENIED,
            "Registration denied the invocation.",
        )

    def describe(arguments: BaseModel) -> ToolInvocationDescription:
        del arguments
        calls.append("describe")
        raise AssertionError("denied arguments must not be described")

    async def approve(request: ToolApprovalRequest) -> ToolApprovalDecision:
        del request
        calls.append("approval")
        return ToolApprovalDecision.ALLOW_ONCE

    registry = ToolRegistry()
    registry.register(
        spec=ToolSpec(
            name="echo",
            description="Echo text",
            input_schema=EchoArguments.model_json_schema(),
            capability="workspace.write",
            read_only=False,
            display_metadata={"verb": "Echo"},
        ),
        input_model=EchoArguments,
        handler=handler,
        describe=describe,
        admit=deny,
    )
    context, sink, _ = execution_context(tmp_path)
    context = replace(context, approval_resolver=approve)

    result = await ToolExecutor(registry).execute(
        ToolRequest(
            call_id="call_denied",
            tool_name="echo",
            arguments={"text": "private target"},
        ),
        context=context,
    )

    assert result.status is ToolStatus.ERROR
    assert result.error is not None
    assert result.error.code is ToolErrorCode.PERMISSION_DENIED
    assert calls == ["admit"]
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_FAILED,
    ]
    assert all(event.payload.target is None for event in sink.events)  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_invalid_raw_arguments_never_admit_describe_or_ask(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    def admit(arguments: BaseModel, context: ToolExecutionContext) -> None:
        del arguments, context
        calls.append("admit")

    def describe(arguments: BaseModel) -> ToolInvocationDescription:
        del arguments
        calls.append("describe")
        return ToolInvocationDescription(
            verb="Echo",
            display_target="should-not-appear",
            approval_operation="echo",
            approval_target="should-not-appear",
        )

    async def approve(request: ToolApprovalRequest) -> ToolApprovalDecision:
        del request
        calls.append("approval")
        return ToolApprovalDecision.ALLOW_ONCE

    registry = ToolRegistry()
    registry.register(
        spec=ToolSpec(
            name="echo",
            description="Echo text",
            input_schema=EchoArguments.model_json_schema(),
            capability="workspace.write",
            read_only=False,
            display_metadata={"verb": "Echo"},
        ),
        input_model=EchoArguments,
        handler=handler,
        describe=describe,
        admit=admit,
    )
    context, sink, _ = execution_context(tmp_path)
    context = replace(context, approval_resolver=approve)

    result = await ToolExecutor(registry).execute(
        ToolRequest(
            call_id="call_invalid_raw",
            tool_name="echo",
            arguments={"text": "private", "unexpected": "secret"},
        ),
        context=context,
    )

    assert result.status is ToolStatus.ERROR
    assert result.error is not None
    assert result.error.code is ToolErrorCode.INVALID_ARGUMENTS
    assert calls == []
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_FAILED,
    ]
    assert all(event.payload.target is None for event in sink.events)  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_malformed_description_is_finalized_without_warning_or_target(
    tmp_path: Path,
) -> None:
    class MalformedDescription(ToolInvocationDescription):
        pass

    handler_calls = 0

    def malformed(arguments: BaseModel) -> ToolInvocationDescription:
        del arguments
        return MalformedDescription.model_construct(
            verb=123,
            display_target=object(),
            approval_operation="echo",
            approval_target="target",
        )

    async def unreachable(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        nonlocal handler_calls
        del arguments, context
        handler_calls += 1
        return ToolOutput(content="unreachable")

    registry = echo_registry(unreachable)
    registered = registry.resolve("echo")
    assert registered is not None
    registry.unregister("echo")
    registry.register(
        spec=registered.spec,
        input_model=registered.input_model,
        handler=registered.handler,
        describe=malformed,
        admit=registered.admit,
        replay_safety=registered.replay_safety,
    )
    context, sink, writer = execution_context(tmp_path)

    with warnings.catch_warnings(record=True) as captured_warnings:
        warnings.simplefilter("always")
        with pytest.raises(
            ToolInvariantError,
            match="Unexpected tool invocation policy failure",
        ):
            await ToolExecutor(registry).execute(
                ToolRequest(
                    call_id="call_malformed_description",
                    tool_name="echo",
                    arguments={"text": "value"},
                ),
                context=context,
            )

    assert captured_warnings == []
    assert handler_calls == 0
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_FAILED,
    ]
    assert all(event.payload.target is None for event in sink.events)  # type: ignore[union-attr]
    [activity] = writer.activities.values()
    assert activity.outcome == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_type", [RuntimeError, TypeError])
async def test_unexpected_input_validation_failure_is_finalized_without_leakage(
    tmp_path: Path,
    failure_type: type[Exception],
) -> None:
    class ExplodingArguments(BaseModel):
        @model_validator(mode="before")
        @classmethod
        def explode(cls, value: object) -> object:
            del cls, value
            raise failure_type("private validator value")

    handler_calls = 0

    async def unreachable(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        nonlocal handler_calls
        del arguments, context
        handler_calls += 1
        return ToolOutput(content="unreachable")

    registry = ToolRegistry()
    registry.register(
        spec=ToolSpec(
            name="echo",
            description="Echo text",
            input_schema={"type": "object"},
            capability="workspace.read",
            read_only=True,
        ),
        input_model=ExplodingArguments,
        handler=unreachable,
    )
    context, sink, writer = execution_context(tmp_path)

    with pytest.raises(
        ToolInvariantError,
        match="Unexpected tool input validation failure",
    ) as captured:
        await ToolExecutor(registry).execute(
            ToolRequest(
                call_id="call_invalid_validator",
                tool_name="echo",
                arguments={},
            ),
            context=context,
        )

    assert "private validator value" not in str(captured.value)
    assert handler_calls == 0
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_FAILED,
    ]
    [activity] = writer.activities.values()
    assert activity.outcome == "error"
    assert activity.error_code == ToolErrorCode.EXECUTION_FAILED


@pytest.mark.asyncio
async def test_input_validation_cancellation_preserves_original_cancellation(
    tmp_path: Path,
) -> None:
    class CancellingArguments(BaseModel):
        @model_validator(mode="before")
        @classmethod
        def cancel(cls, value: object) -> object:
            del cls, value
            raise asyncio.CancelledError("cancelled in validator")

    registry = ToolRegistry()
    registry.register(
        spec=ToolSpec(
            name="echo",
            description="Echo text",
            input_schema={"type": "object"},
            capability="workspace.read",
            read_only=True,
        ),
        input_model=CancellingArguments,
        handler=handler,
    )
    context, sink, writer = execution_context(tmp_path)

    with pytest.raises(asyncio.CancelledError) as captured:
        await ToolExecutor(registry).execute(
            ToolRequest(
                call_id="call_cancelled_validator",
                tool_name="echo",
                arguments={},
            ),
            context=context,
        )

    assert captured.value.args == ("cancelled in validator",)
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_CANCELLED,
    ]
    [activity] = writer.activities.values()
    assert activity.outcome == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid_kind",
    [
        "none",
        "malformed",
        "nested_presentation",
        "nested_awaitable",
        "awaitable",
    ],
)
async def test_invalid_handler_output_is_finalized_as_invariant_failure(
    tmp_path: Path,
    invalid_kind: str,
) -> None:
    class MalformedToolOutput(ToolOutput):
        pass

    class ClosableAwaitable:
        def __init__(self) -> None:
            self.closed = False

        def __await__(self):  # type: ignore[no-untyped-def]
            if False:
                yield None
            return ToolOutput(content="unreachable")

        def close(self) -> None:
            self.closed = True

    nested = ClosableAwaitable()

    async def invalid_handler(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        del arguments, context
        if invalid_kind == "none":
            return cast(ToolOutput, None)
        if invalid_kind == "awaitable":
            return cast(ToolOutput, nested)
        if invalid_kind == "nested_presentation":
            malformed_presentation = ToolPresentation.model_construct(
                verb=123,
                target=object(),
            )
            return ToolOutput.model_construct(
                content="safe",
                metadata={},
                presentation=malformed_presentation,
            )
        if invalid_kind == "nested_awaitable":
            return ToolOutput.model_construct(
                content="safe",
                metadata={},
                presentation=nested,
            )
        return MalformedToolOutput.model_construct(content=123)

    context, sink, writer = execution_context(tmp_path)

    with warnings.catch_warnings(record=True) as captured_warnings:
        warnings.simplefilter("always")
        with pytest.raises(
            ToolInvariantError,
            match="Unexpected tool handler failure",
        ):
            await ToolExecutor(echo_registry(invalid_handler)).execute(
                ToolRequest(
                    call_id="call_invalid_output",
                    tool_name="echo",
                    arguments={"text": "value"},
                ),
                context=context,
            )

    assert captured_warnings == []
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_FAILED,
    ]
    [activity] = writer.activities.values()
    assert activity.outcome == "error"
    assert activity.error_code == ToolErrorCode.EXECUTION_FAILED
    assert nested.closed is (invalid_kind in {"awaitable", "nested_awaitable"})


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["admit", "handler"])
async def test_mutated_expected_failure_contract_is_finalized_as_invariant(
    tmp_path: Path,
    failure_stage: str,
) -> None:
    failure = ExpectedToolFailure(ToolErrorCode.NOT_FOUND, "Initially valid.")
    failure.code = cast(ToolErrorCode, "private-invalid-code")
    handler_calls = 0

    def admit(arguments: BaseModel, context: ToolExecutionContext) -> None:
        del arguments, context
        if failure_stage == "admit":
            raise failure

    async def failing_handler(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        nonlocal handler_calls
        del arguments, context
        handler_calls += 1
        raise failure

    registry = ToolRegistry()
    registry.register(
        spec=ToolSpec(
            name="echo",
            description="Echo text",
            input_schema=EchoArguments.model_json_schema(),
            capability="workspace.read",
            read_only=True,
        ),
        input_model=EchoArguments,
        handler=failing_handler,
        admit=admit,
    )
    context, sink, writer = execution_context(tmp_path)
    expected_message = (
        "Unexpected tool invocation policy failure"
        if failure_stage == "admit"
        else "Unexpected tool handler failure"
    )

    with pytest.raises(ToolInvariantError, match=expected_message) as captured:
        await ToolExecutor(registry).execute(
            ToolRequest(
                call_id="call_malformed_expected_failure",
                tool_name="echo",
                arguments={"text": "value"},
            ),
            context=context,
        )

    assert "private-invalid-code" not in str(captured.value)
    assert handler_calls == (1 if failure_stage == "handler" else 0)
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_FAILED,
    ]
    [activity] = writer.activities.values()
    assert activity.outcome == "error"
    assert activity.error_code == ToolErrorCode.EXECUTION_FAILED


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_decision", [None, "allow_once"])
async def test_invalid_approval_decision_fails_closed_before_handler(
    tmp_path: Path,
    invalid_decision: object,
) -> None:
    handler_calls = 0

    async def counted_handler(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        nonlocal handler_calls
        del arguments, context
        handler_calls += 1
        return ToolOutput(content="unreachable")

    async def invalid_resolver(
        request: ToolApprovalRequest,
    ) -> ToolApprovalDecision:
        del request
        return cast(ToolApprovalDecision, invalid_decision)

    context, sink, writer = execution_context(tmp_path)
    context = replace(context, approval_resolver=invalid_resolver)

    with pytest.raises(ToolInvariantError, match="Unexpected tool handler failure"):
        await ToolExecutor(
            echo_registry(counted_handler, capability="workspace.write")
        ).execute(
            ToolRequest(
                call_id="call_invalid_approval",
                tool_name="echo",
                arguments={"text": "value"},
            ),
            context=context,
        )

    assert handler_calls == 0
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_FAILED,
    ]
    [activity] = writer.activities.values()
    assert activity.outcome == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_policy", [None, "invalid_action"])
async def test_invalid_permission_policy_decision_fails_closed_before_handler(
    tmp_path: Path,
    invalid_policy: object,
) -> None:
    handler_calls = 0

    async def counted_handler(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        nonlocal handler_calls
        del arguments, context
        handler_calls += 1
        return ToolOutput(content="unreachable")

    class InvalidPolicy(PermissionPolicy):
        def evaluate(self, request: PolicyRequest) -> PolicyDecision:
            del request
            if invalid_policy is None:
                return cast(PolicyDecision, None)
            return PolicyDecision(
                action=cast(PolicyAction, invalid_policy),
                reason="invalid",
            )

    context, sink, writer = execution_context(tmp_path)

    with pytest.raises(ToolInvariantError, match="Unexpected tool handler failure"):
        await ToolExecutor(
            echo_registry(counted_handler),
            permission_policy=InvalidPolicy(),
        ).execute(
            ToolRequest(
                call_id="call_invalid_policy",
                tool_name="echo",
                arguments={"text": "value"},
            ),
            context=context,
        )

    assert handler_calls == 0
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_FAILED,
    ]
    [activity] = writer.activities.values()
    assert activity.outcome == "error"


@pytest.mark.asyncio
async def test_executor_closes_invalid_admission_awaitable_and_fails_closed(
    tmp_path: Path,
) -> None:
    class ClosableAwaitable:
        def __init__(self) -> None:
            self.closed = False

        def __await__(self):  # type: ignore[no-untyped-def]
            if False:
                yield None
            return None

        def close(self) -> None:
            self.closed = True

    returned = ClosableAwaitable()
    handler_calls = 0

    def invalid_admit(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> object:
        del arguments, context
        return returned

    async def unreachable_handler(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        nonlocal handler_calls
        del arguments, context
        handler_calls += 1
        return ToolOutput(content="unreachable")

    registered = RegisteredTool(
        spec=ToolSpec(
            name="echo",
            description="Echo text",
            input_schema=EchoArguments.model_json_schema(),
            capability="workspace.read",
            read_only=True,
        ),
        input_model=EchoArguments,
        handler=unreachable_handler,
        admit=cast(ToolAdmitter, invalid_admit),
    )

    class UnvalidatedRegistry(ToolRegistry):
        def resolve(self, name: str) -> RegisteredTool | None:
            return registered if name == "echo" else None

    context, sink, writer = execution_context(tmp_path)

    with pytest.raises(ToolInvariantError, match="invocation policy"):
        await ToolExecutor(UnvalidatedRegistry()).execute(
            ToolRequest(
                call_id="call_invalid_admit",
                tool_name="echo",
                arguments={"text": "value"},
            ),
            context=context,
        )

    assert returned.closed is True
    assert handler_calls == 0
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_FAILED,
    ]
    assert next(iter(writer.activities.values())).error_code == "execution_failed"


def test_registry_replay_safety_is_fail_closed_for_defaults_and_misses() -> None:
    registry = echo_registry()

    assert registry.replay_safety("echo") is ToolReplaySafety.NON_REPLAYABLE
    assert registry.replay_safety("missing_tool") is ToolReplaySafety.NON_REPLAYABLE


@pytest.mark.asyncio
async def test_executor_asks_before_write_and_executes_handler_only_once(
    tmp_path: Path,
) -> None:
    calls = 0
    approvals: list[ToolApprovalRequest] = []

    async def write_handler(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        nonlocal calls
        calls += 1
        return ToolOutput(content="written")

    async def approve(request: ToolApprovalRequest) -> ToolApprovalDecision:
        assert calls == 0
        approvals.append(request)
        return ToolApprovalDecision.ALLOW_ONCE

    context, _, _ = execution_context(tmp_path)
    context = replace(
        context,
        permission_session=PermissionSession(),
        approval_resolver=approve,
    )
    executor = ToolExecutor(echo_registry(write_handler, capability="workspace.write"))

    result = await executor.execute(
        ToolRequest(call_id="call_1", tool_name="echo", arguments={"text": "ok"}),
        context=context,
    )

    assert result.status is ToolStatus.SUCCESS
    assert calls == 1
    assert len(approvals) == 1
    assert approvals[0].capability == "workspace.write"


@pytest.mark.asyncio
async def test_denied_write_never_executes_handler(tmp_path: Path) -> None:
    calls = 0

    async def write_handler(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        nonlocal calls
        calls += 1
        return ToolOutput(content="unreachable")

    async def deny(request: ToolApprovalRequest) -> ToolApprovalDecision:
        return ToolApprovalDecision.DENY

    context, _, _ = execution_context(tmp_path)
    context = replace(context, approval_resolver=deny)
    executor = ToolExecutor(echo_registry(write_handler, capability="workspace.write"))

    result = await executor.execute(
        ToolRequest(call_id="call_1", tool_name="echo", arguments={"text": "ok"}),
        context=context,
    )

    assert result.status is ToolStatus.ERROR
    assert result.error is not None
    assert result.error.code is ToolErrorCode.PERMISSION_DENIED
    assert calls == 0


@pytest.mark.asyncio
async def test_thread_write_grant_suppresses_later_write_approval(
    tmp_path: Path,
) -> None:
    approvals: list[ToolApprovalRequest] = []

    async def approve(request: ToolApprovalRequest) -> ToolApprovalDecision:
        approvals.append(request)
        return ToolApprovalDecision.ALLOW_THREAD_WRITES

    context, _, _ = execution_context(tmp_path)
    context = replace(context, approval_resolver=approve)
    executor = ToolExecutor(echo_registry(capability="workspace.write"))

    for call_id in ("call_1", "call_2"):
        result = await executor.execute(
            ToolRequest(
                call_id=call_id,
                tool_name="echo",
                arguments={"text": "ok"},
            ),
            context=context,
        )
        assert result.status is ToolStatus.SUCCESS

    assert len(approvals) == 1


@pytest.mark.asyncio
async def test_thread_network_grant_is_scoped_to_the_exact_context_thread(
    tmp_path: Path,
) -> None:
    approvals: list[ToolApprovalRequest] = []

    async def approve(request: ToolApprovalRequest) -> ToolApprovalDecision:
        approvals.append(request)
        return ToolApprovalDecision.ALLOW_THREAD_NETWORK

    context, _, _ = execution_context(tmp_path)
    context = replace(context, approval_resolver=approve)
    executor = ToolExecutor(echo_registry(capability=ToolCapability.NETWORK_READ))

    first = await executor.execute(
        ToolRequest(call_id="call_1", tool_name="echo", arguments={"text": "ok"}),
        context=context,
    )
    second = await executor.execute(
        ToolRequest(call_id="call_2", tool_name="echo", arguments={"text": "ok"}),
        context=context,
    )
    other_thread = replace(context, thread_id="thread_2")
    third = await executor.execute(
        ToolRequest(call_id="call_3", tool_name="echo", arguments={"text": "ok"}),
        context=other_thread,
    )

    assert (first.status, second.status, third.status) == (
        ToolStatus.SUCCESS,
        ToolStatus.SUCCESS,
        ToolStatus.SUCCESS,
    )
    assert [request.capability for request in approvals] == [
        ToolCapability.NETWORK_READ.value,
        ToolCapability.NETWORK_READ.value,
    ]
    assert context.permission_session.thread_granted_capabilities == frozenset(
        {
            ("thread_1", ToolCapability.NETWORK_READ.value),
            ("thread_2", ToolCapability.NETWORK_READ.value),
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("capability", "decision"),
    [
        (ToolCapability.WORKSPACE_WRITE, ToolApprovalDecision.ALLOW_THREAD_NETWORK),
        (ToolCapability.NETWORK_READ, ToolApprovalDecision.ALLOW_THREAD_WRITES),
    ],
)
async def test_scoped_approval_cannot_grant_another_capability(
    tmp_path: Path,
    capability: ToolCapability,
    decision: ToolApprovalDecision,
) -> None:
    async def invalid_approval(
        request: ToolApprovalRequest,
    ) -> ToolApprovalDecision:
        del request
        return decision

    context, _, _ = execution_context(tmp_path)
    context = replace(context, approval_resolver=invalid_approval)

    with pytest.raises(ToolInvariantError, match="Unexpected tool handler failure"):
        await ToolExecutor(echo_registry(capability=capability)).execute(
            ToolRequest(
                call_id="call_invalid_scope",
                tool_name="echo",
                arguments={"text": "ok"},
            ),
            context=context,
        )


@pytest.mark.asyncio
async def test_capability_quota_is_checked_before_approval_and_consumed_once(
    tmp_path: Path,
) -> None:
    approvals = 0
    handler_calls = 0

    def admit(arguments: BaseModel, context: ToolExecutionContext) -> None:
        assert isinstance(arguments, EchoArguments)
        context.capability_quotas.require_remaining(ToolCapability.NETWORK_READ.value)

    async def web_handler(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        nonlocal handler_calls
        assert isinstance(arguments, EchoArguments)
        handler_calls += 1
        await context.capability_quotas.consume(ToolCapability.NETWORK_READ.value)
        return ToolOutput(content=arguments.text)

    async def approve(request: ToolApprovalRequest) -> ToolApprovalDecision:
        nonlocal approvals
        approvals += 1
        return ToolApprovalDecision.ALLOW_ONCE

    registry = ToolRegistry()
    registry.register(
        spec=ToolSpec(
            name="echo",
            description="Echo text",
            input_schema=EchoArguments.model_json_schema(),
            capability=ToolCapability.NETWORK_READ,
            read_only=True,
        ),
        input_model=EchoArguments,
        handler=web_handler,
        admit=admit,
    )
    context, _, _ = execution_context(tmp_path)
    context = replace(
        context,
        approval_resolver=approve,
        capability_quotas=CapabilityQuotaLedger({ToolCapability.NETWORK_READ.value: 1}),
    )
    executor = ToolExecutor(registry)

    first = await executor.execute(
        ToolRequest(call_id="call_1", tool_name="echo", arguments={"text": "ok"}),
        context=context,
    )
    second = await executor.execute(
        ToolRequest(call_id="call_2", tool_name="echo", arguments={"text": "ok"}),
        context=context,
    )

    assert first.status is ToolStatus.SUCCESS
    assert second.status is ToolStatus.ERROR
    assert second.error is not None
    assert second.error.code is ToolErrorCode.WEB_REQUEST_BUDGET_EXHAUSTED
    assert approvals == 1
    assert handler_calls == 1
    assert context.capability_quotas.used_counts == {
        ToolCapability.NETWORK_READ.value: 1
    }


@pytest.mark.asyncio
async def test_registry_replacement_during_approval_keeps_current_snapshot(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry()

    def describe(target: str) -> ToolDescriber:
        def callback(arguments: BaseModel) -> ToolInvocationDescription:
            del arguments
            return ToolInvocationDescription(
                verb="Echo",
                display_target=target,
                approval_operation="echo",
                approval_target=target,
            )

        return callback

    async def old_handler(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        del arguments, context
        return ToolOutput(content="old")

    async def new_handler(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        del arguments, context
        return ToolOutput(content="new")

    spec = ToolSpec(
        name="echo",
        description="Echo text",
        input_schema=EchoArguments.model_json_schema(),
        capability="workspace.write",
        read_only=False,
    )
    registry.register(
        spec=spec,
        input_model=EchoArguments,
        handler=old_handler,
        describe=describe("old"),
        replay_safety=ToolReplaySafety.REPLAYABLE,
    )
    replacement = RegisteredTool(
        spec=spec,
        input_model=EchoArguments,
        handler=new_handler,
        describe=describe("new"),
        replay_safety=ToolReplaySafety.NON_REPLAYABLE,
    )
    approvals = 0

    async def approve(request: ToolApprovalRequest) -> ToolApprovalDecision:
        nonlocal approvals
        approvals += 1
        if approvals == 1:
            assert request.target == "old"
            registry.replace_exact_set(("echo",), (replacement,))
        else:
            assert request.target == "new"
        return ToolApprovalDecision.ALLOW_ONCE

    context, sink, _ = execution_context(tmp_path)
    context = replace(context, approval_resolver=approve)
    executor = ToolExecutor(registry)

    first = await executor.execute(
        ToolRequest(
            call_id="call_old",
            tool_name="echo",
            arguments={"text": "value"},
        ),
        context=context,
    )
    second = await executor.execute(
        ToolRequest(
            call_id="call_new",
            tool_name="echo",
            arguments={"text": "value"},
        ),
        context=context,
    )

    assert (first.content, second.content) == ("old", "new")
    started_targets = [
        event.payload.target  # type: ignore[union-attr]
        for event in sink.events
        if event.event_type is EventType.TOOL_STARTED
    ]
    assert started_targets == ["old", "new"]
    assert registry.replay_safety("echo") is ToolReplaySafety.NON_REPLAYABLE


def test_registry_rejects_duplicates_and_lists_sorted_specs() -> None:
    registry = ToolRegistry()
    for name in ("grep", "ls"):
        registry.register(
            spec=ToolSpec(
                name=name,
                description=name,
                input_schema=EmptyArguments.model_json_schema(),
                capability="workspace.read",
                read_only=True,
            ),
            input_model=EmptyArguments,
            handler=handler,
        )

    assert [spec.name for spec in registry.specifications()] == ["grep", "ls"]
    registered = registry.resolve("ls")
    assert registered is not None
    with pytest.raises(DuplicateToolName):
        registry.register(
            spec=registered.spec,
            input_model=EmptyArguments,
            handler=handler,
        )


def test_tool_names_allow_only_baseline_and_reserved_namespaces() -> None:
    for name in (
        "read_file",
        "mcp.fixture.search-code",
        "user.package.tool-name",
    ):
        assert (
            ToolSpec(
                name=name,
                description=name,
                input_schema={},
                capability="workspace.read",
                read_only=True,
            ).name
            == name
        )

    for name in (
        "MCP.fixture.tool",
        "mcp.fixture",
        "mcp.fixture.bad.tool",
        "other.package.tool",
        "bad-name",
    ):
        with pytest.raises(ValidationError):
            ToolSpec(
                name=name,
                description=name,
                input_schema={},
                capability="workspace.read",
                read_only=True,
            )


def test_registry_replaces_one_namespace_atomically() -> None:
    registry = echo_registry()

    def registered(name: str) -> RegisteredTool:
        return RegisteredTool(
            ToolSpec(
                name=name,
                description=name,
                input_schema={},
                capability="workspace.write",
                read_only=False,
            ),
            EmptyArguments,
            handler,
        )

    registry.replace_namespace("mcp.one", (registered("mcp.one.first"),))
    registry.replace_namespace("mcp.two", (registered("mcp.two.second"),))
    registry.replace_namespace("mcp.one", (registered("mcp.one.replaced"),))

    assert [spec.name for spec in registry.specifications()] == [
        "echo",
        "mcp.one.replaced",
        "mcp.two.second",
    ]

    with pytest.raises(ValueError):
        registry.replace_namespace("mcp.one", (registered("mcp.two.invalid"),))
    assert registry.resolve("mcp.one.replaced") is not None

    registry.remove_namespace("mcp.one")
    assert registry.resolve("echo") is not None
    assert registry.resolve("mcp.two.second") is not None
    assert registry.resolve("mcp.one.replaced") is None


def test_registry_replaces_an_exact_tool_set_without_touching_mcp_namespace() -> None:
    registry = echo_registry()

    def registered(name: str) -> RegisteredTool:
        return RegisteredTool(
            ToolSpec(
                name=name,
                description=name,
                input_schema={},
                capability="workspace.read",
                read_only=True,
            ),
            EmptyArguments,
            handler,
        )

    mcp_tool = registered("mcp.fixture.search")
    registry.replace_namespace("mcp.fixture", (mcp_tool,))
    managed_names = ("memory_list", "memory_add")

    registry.replace_exact_set(
        managed_names,
        (registered("memory_list"), registered("memory_add")),
    )

    assert registry.resolve("mcp.fixture.search") is mcp_tool
    assert registry.resolve("echo") is not None
    assert registry.resolve("memory_list") is not None
    assert registry.resolve("memory_add") is not None

    registry.replace_exact_set(managed_names, ())

    assert registry.resolve("mcp.fixture.search") is mcp_tool
    assert registry.resolve("echo") is not None
    assert registry.resolve("memory_list") is None
    assert registry.resolve("memory_add") is None


@pytest.mark.parametrize("base_count", [125, 126, 127, 128])
def test_registry_rejects_exact_set_over_aggregate_limit_without_partial_change(
    base_count: int,
) -> None:
    registry = ToolRegistry()

    def registered(name: str) -> RegisteredTool:
        return RegisteredTool(
            ToolSpec(
                name=name,
                description="bounded",
                input_schema={},
                capability="workspace.read",
                read_only=True,
            ),
            EmptyArguments,
            handler,
        )

    for index in range(base_count - 1):
        item = registered(f"base_{index}")
        registry.register(
            spec=item.spec,
            input_model=item.input_model,
            handler=item.handler,
        )
    mcp_tool = registered("mcp.fixture.search")
    registry.replace_namespace("mcp.fixture", (mcp_tool,))
    before = registry.specifications()

    with pytest.raises(ToolRegistryLimitError, match="128-tool aggregate limit"):
        registry.replace_exact_set(
            ("memory_list", "memory_add", "memory_replace", "memory_remove"),
            tuple(
                registered(name)
                for name in (
                    "memory_list",
                    "memory_add",
                    "memory_replace",
                    "memory_remove",
                )
            ),
        )

    assert registry.specifications() == before
    assert registry.resolve("mcp.fixture.search") is mcp_tool
    assert all(
        registry.resolve(name) is None
        for name in (
            "memory_list",
            "memory_add",
            "memory_replace",
            "memory_remove",
        )
    )


def test_registry_accepts_exact_set_at_aggregate_limit() -> None:
    registry = ToolRegistry()

    def registered(name: str) -> RegisteredTool:
        return RegisteredTool(
            ToolSpec(
                name=name,
                description="bounded",
                input_schema={},
                capability="workspace.read",
                read_only=True,
            ),
            EmptyArguments,
            handler,
        )

    for index in range(MAX_REGISTERED_TOOLS - 4):
        item = registered(f"base_{index}")
        registry.register(
            spec=item.spec,
            input_model=item.input_model,
            handler=item.handler,
        )
    memory_tools = tuple(
        registered(name)
        for name in (
            "memory_list",
            "memory_add",
            "memory_replace",
            "memory_remove",
        )
    )

    registry.replace_exact_set(
        tuple(tool.spec.name for tool in memory_tools),
        memory_tools,
    )

    assert len(registry.specifications()) == MAX_REGISTERED_TOOLS
    assert all(registry.resolve(tool.spec.name) is tool for tool in memory_tools)


def test_registry_rejects_invalid_exact_set_contracts_without_mutation() -> None:
    registry = echo_registry()
    before = registry.specifications()
    valid_spec = ToolSpec(
        name="memory_list",
        description="List memory.",
        input_schema={},
        capability="memory.read",
        read_only=True,
    )
    invalid_spec = ToolSpec.model_construct(
        name="memory_list",
        description="",
        input_schema={},
        capability="memory.read",
        read_only=True,
        display_metadata={},
    )
    candidates = (
        RegisteredTool(invalid_spec, EmptyArguments, handler),
        RegisteredTool(valid_spec, EmptyArguments, cast(ToolHandler, None)),
        RegisteredTool(
            valid_spec,
            EmptyArguments,
            handler,
            cancellation_grace_seconds=0.0,
        ),
        RegisteredTool(
            valid_spec,
            EmptyArguments,
            handler,
            cancellation_grace_seconds=cast(float, "invalid"),
        ),
        RegisteredTool(
            valid_spec,
            EmptyArguments,
            handler,
            replay_safety=cast(ToolReplaySafety, "replayable"),
        ),
    )

    for candidate in candidates:
        with pytest.raises(ToolRegistryLimitError):
            registry.replace_exact_set(("memory_list",), (candidate,))
        assert registry.specifications() == before


def test_registry_rejects_async_invocation_callbacks_atomically() -> None:
    registry = echo_registry()
    before = registry.specifications()
    spec = ToolSpec(
        name="memory_list",
        description="List memory.",
        input_schema=EmptyArguments.model_json_schema(),
        capability="memory.read",
        read_only=True,
    )

    async def async_describe(arguments: BaseModel) -> ToolInvocationDescription:
        del arguments
        return ToolInvocationDescription(
            verb="List",
            approval_operation="list",
            approval_target="memory",
        )

    async def async_admit(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> None:
        del arguments, context

    async def async_timeout(arguments: BaseModel) -> float:
        del arguments
        return 1.0

    class AsyncAdmitter:
        async def __call__(
            self,
            arguments: BaseModel,
            context: ToolExecutionContext,
        ) -> None:
            del arguments, context

    candidates = (
        RegisteredTool(
            spec,
            EmptyArguments,
            handler,
            describe=cast(ToolDescriber, async_describe),
        ),
        RegisteredTool(
            spec,
            EmptyArguments,
            handler,
            admit=cast(ToolAdmitter, async_admit),
        ),
        RegisteredTool(
            spec,
            EmptyArguments,
            handler,
            admit=cast(ToolAdmitter, AsyncAdmitter()),
        ),
        RegisteredTool(
            spec,
            EmptyArguments,
            handler,
            timeout_resolver=cast(ToolTimeoutResolver, async_timeout),
        ),
        RegisteredTool(
            spec,
            EmptyArguments,
            handler,
            approval_target_resolver=cast(ApprovalTargetResolver, lambda _: "target"),
        ),
    )

    for candidate in candidates:
        with pytest.raises(ToolRegistryLimitError):
            registry.validate_exact_set(("memory_list",), (candidate,))
        assert registry.specifications() == before
        with pytest.raises(ToolRegistryLimitError):
            registry.replace_exact_set(("memory_list",), (candidate,))
        assert registry.specifications() == before


def test_registry_rejects_duplicate_or_unmanaged_exact_set_tools() -> None:
    registry = echo_registry()

    def registered(name: str) -> RegisteredTool:
        return RegisteredTool(
            ToolSpec(
                name=name,
                description=name,
                input_schema={},
                capability="workspace.read",
                read_only=True,
            ),
            EmptyArguments,
            handler,
        )

    before = registry.specifications()
    duplicate = registered("memory_list")
    with pytest.raises(DuplicateToolName, match="memory_list"):
        registry.replace_exact_set(
            ("memory_list",),
            (duplicate, duplicate),
        )
    with pytest.raises(ValueError, match="outside the managed exact set"):
        registry.replace_exact_set(
            ("memory_list",),
            (registered("memory_add"),),
        )

    assert registry.specifications() == before


def test_registry_rejects_aggregate_tool_count_without_partial_replacement() -> None:
    registry = ToolRegistry()

    def registered(name: str) -> RegisteredTool:
        return RegisteredTool(
            ToolSpec(
                name=name,
                description="bounded",
                input_schema={},
                capability="workspace.read",
                read_only=True,
            ),
            EmptyArguments,
            handler,
        )

    for index in range(MAX_REGISTERED_TOOLS - 1):
        item = registered(f"base_{index}")
        registry.register(
            spec=item.spec,
            input_model=item.input_model,
            handler=item.handler,
        )
    registry.replace_namespace("mcp.one", (registered("mcp.one.previous"),))

    with pytest.raises(ToolRegistryLimitError) as raised:
        registry.replace_namespace(
            "mcp.one",
            (
                registered("mcp.one.first"),
                registered("mcp.one.second"),
            ),
        )

    assert str(raised.value) == "Tool registry exceeds the 128-tool aggregate limit"
    assert registry.resolve("mcp.one.previous") is not None
    assert registry.resolve("mcp.one.first") is None
    assert len(registry.specifications()) == MAX_REGISTERED_TOOLS


def test_registry_rejects_aggregate_bytes_without_mutating_existing_tools() -> None:
    registry = echo_registry()
    oversized = RegisteredTool(
        ToolSpec(
            name="mcp.one.large",
            description="bounded",
            input_schema={
                "type": "string",
                "description": "x" * MAX_REGISTERED_TOOL_CATALOG_BYTES,
            },
            capability="mcp.invoke",
            read_only=False,
        ),
        EmptyArguments,
        handler,
    )

    with pytest.raises(ToolRegistryLimitError) as raised:
        registry.replace_namespace("mcp.one", (oversized,))

    assert str(raised.value) == (
        "Tool registry exceeds the 1 MiB aggregate catalog limit"
    )
    assert registry.resolve("echo") is not None
    assert registry.resolve("mcp.one.large") is None


def test_registry_rejects_non_utf8_contract_without_mutating_snapshot() -> None:
    registry = echo_registry()

    with pytest.raises(ToolRegistryLimitError, match="unsafe catalog contract"):
        registry.register(
            spec=ToolSpec.model_construct(
                name="unsafe",
                description="\ud800",
                input_schema={},
                capability="workspace.read",
                read_only=True,
                display_metadata={},
            ),
            input_model=EmptyArguments,
            handler=handler,
        )

    assert [spec.name for spec in registry.specifications()] == ["echo"]


@pytest.mark.parametrize("grace", [0.0, -1.0, float("inf"), float("nan")])
def test_registry_rejects_invalid_handler_cancellation_grace(grace: float) -> None:
    registry = echo_registry()

    with pytest.raises(ToolRegistryLimitError, match="invalid cancellation grace"):
        registry.register(
            spec=ToolSpec(
                name="invalid_grace",
                description="Invalid cancellation contract",
                input_schema={},
                capability="workspace.read",
                read_only=True,
            ),
            input_model=EmptyArguments,
            handler=handler,
            cancellation_grace_seconds=grace,
        )

    assert [spec.name for spec in registry.specifications()] == ["echo"]


@pytest.mark.asyncio
async def test_executor_emits_success_events(tmp_path: Path) -> None:
    context, sink, writer = execution_context(tmp_path)
    executor = ToolExecutor(echo_registry())

    result = await executor.execute(
        ToolRequest(call_id="call_1", tool_name="echo", arguments={"text": "ok"}),
        context=context,
    )

    assert result.status is ToolStatus.SUCCESS
    assert result.content == "ok"
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_COMPLETED,
    ]
    [activity] = writer.activities.values()
    assert activity.thread_id == "thread_1"
    assert activity.turn_id == "turn_1"
    assert activity.origin is ToolExecutionOrigin.AGENT
    assert activity.duration_ms == 125
    assert activity.change_set_id is None
    assert activity.input_summary == "arguments: text"
    assert activity.result_summary == "Completed"
    started, completed = sink.events
    assert started.payload.verb == "Echo"  # type: ignore[union-attr]
    assert started.payload.target is None  # type: ignore[union-attr]
    assert completed.payload.outcome == "Completed"  # type: ignore[union-attr]
    assert completed.payload.summary == "Completed"  # type: ignore[union-attr]
    assert completed.payload.duration_ms == 125  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_executor_preserves_citations_when_content_is_truncated(
    tmp_path: Path,
) -> None:
    citations = (
        Citation(
            id="S1",
            title="Primary source",
            url="https://example.com/source#section",
        ),
    )

    async def cited_handler(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        del arguments, context
        return ToolOutput(content="abcdef", citations=citations)

    context, _, _ = execution_context(tmp_path)
    result = await ToolExecutor(
        echo_registry(cited_handler),
        max_content_chars=3,
    ).execute(
        ToolRequest(call_id="call_cited", tool_name="echo", arguments={"text": "ok"}),
        context=context,
    )

    assert result.content == "abc"
    assert result.citations == citations


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_kind", ["container", "nested", "constructed"])
async def test_executor_rejects_malformed_nested_citations(
    tmp_path: Path,
    invalid_kind: str,
) -> None:
    async def malformed_handler(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        del arguments, context
        if invalid_kind == "container":
            return ToolOutput.model_construct(content="safe", citations=[])
        if invalid_kind == "nested":
            return ToolOutput.model_construct(
                content="safe",
                citations=(
                    {
                        "id": "S1",
                        "title": "Source",
                        "url": "https://example.com",
                    },
                ),
            )
        return ToolOutput.model_construct(
            content="safe",
            citations=(
                Citation.model_construct(
                    id="S01",
                    title="Source",
                    url="http://example.com",
                ),
            ),
        )

    context, sink, writer = execution_context(tmp_path)

    with pytest.raises(ToolInvariantError, match="Unexpected tool handler failure"):
        await ToolExecutor(echo_registry(malformed_handler)).execute(
            ToolRequest(
                call_id="call_malformed_citation",
                tool_name="echo",
                arguments={"text": "value"},
            ),
            context=context,
        )

    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_FAILED,
    ]
    [activity] = writer.activities.values()
    assert activity.error_code == ToolErrorCode.EXECUTION_FAILED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"text": 1},
        {"text": "ok", "unexpected": True},
    ],
)
async def test_executor_normalizes_invalid_arguments(
    tmp_path: Path,
    arguments: dict[str, JsonValue],
) -> None:
    context, sink, writer = execution_context(tmp_path)
    executor = ToolExecutor(echo_registry())

    result = await executor.execute(
        ToolRequest(call_id="call_1", tool_name="echo", arguments=arguments),
        context=context,
    )

    assert result.status is ToolStatus.ERROR
    assert result.error is not None
    assert result.error.code is ToolErrorCode.INVALID_ARGUMENTS
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_FAILED,
    ]
    assert next(iter(writer.activities.values())).error_code == "invalid_arguments"


@pytest.mark.asyncio
async def test_executor_normalizes_expected_failure(tmp_path: Path) -> None:
    async def missing(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        raise ExpectedToolFailure(
            ToolErrorCode.NOT_FOUND,
            "Path was not found.",
            retryable=True,
        )

    context, sink, writer = execution_context(tmp_path)
    executor = ToolExecutor(echo_registry(missing))

    result = await executor.execute(
        ToolRequest(call_id="call_1", tool_name="echo", arguments={"text": "x"}),
        context=context,
    )

    assert result.status is ToolStatus.ERROR
    assert result.error is not None
    assert result.error.code is ToolErrorCode.NOT_FOUND
    assert result.error.retryable is True
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_FAILED,
    ]
    assert next(iter(writer.activities.values())).result_summary == "not_found"


@pytest.mark.asyncio
async def test_executor_normalizes_timeout(tmp_path: Path) -> None:
    waiting = asyncio.Event()

    async def wait_forever(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        await waiting.wait()
        return ToolOutput(content="unreachable")

    context, sink, writer = execution_context(tmp_path)
    executor = ToolExecutor(echo_registry(wait_forever), timeout_seconds=0.01)

    result = await executor.execute(
        ToolRequest(call_id="call_1", tool_name="echo", arguments={"text": "x"}),
        context=context,
    )

    assert result.status is ToolStatus.ERROR
    assert result.error is not None
    assert result.error.code is ToolErrorCode.TIMEOUT
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_FAILED,
    ]
    assert next(iter(writer.activities.values())).error_code == "timeout"


@pytest.mark.asyncio
async def test_executor_records_cancellation_then_reraises(
    tmp_path: Path,
) -> None:
    started = asyncio.Event()
    finished = asyncio.Event()

    async def cancellable(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()
        raise AssertionError("Cancellation did not stop the handler.")

    context, sink, writer = execution_context(tmp_path)
    executor = ToolExecutor(echo_registry(cancellable), timeout_seconds=30.0)
    task = asyncio.create_task(
        executor.execute(
            ToolRequest(call_id="call_1", tool_name="echo", arguments={"text": "x"}),
            context=context,
        )
    )
    await started.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert task.done()
    assert finished.is_set()
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_CANCELLED,
    ]
    [activity] = writer.activities.values()
    assert activity.outcome == "cancelled"
    assert activity.error_code == "cancelled"


@pytest.mark.asyncio
async def test_cancellation_while_started_is_blocked_records_one_terminal(
    tmp_path: Path,
) -> None:
    context, _, writer = execution_context(tmp_path)
    sink = PreDeliveryBlockingToolStartedSink()
    context = replace(
        context,
        emitter=EventEmitter(
            session_id="session_1",
            workspace_key=context.workspace.key,
            sink=sink,
        ),
    )
    task = asyncio.create_task(
        ToolExecutor(echo_registry()).execute(
            ToolRequest(
                call_id="call_started_cancel",
                tool_name="echo",
                arguments={"text": "ok"},
            ),
            context=context,
        )
    )
    await sink.started_entered.wait()

    task.cancel("caller-started-cancel")
    with pytest.raises(asyncio.CancelledError) as raised:
        await task

    assert raised.value.args == ("caller-started-cancel",)
    assert [event.event_type for event in sink.events] == [EventType.TOOL_CANCELLED]
    [activity] = writer.activities.values()
    assert activity.outcome == "cancelled"
    assert activity.error_code == ToolErrorCode.CANCELLED.value


@pytest.mark.asyncio
async def test_executor_preserves_cancellation_when_audit_finalization_fails(
    tmp_path: Path,
) -> None:
    started = asyncio.Event()

    async def cancellable(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        del arguments, context
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("Cancellation did not stop the handler.")

    context, sink, _ = execution_context(tmp_path)
    writer = FailingActivityWriter()
    context = replace(context, activity_writer=writer)
    executor = ToolExecutor(echo_registry(cancellable), timeout_seconds=30.0)
    task = asyncio.create_task(
        executor.execute(
            ToolRequest(call_id="call_1", tool_name="echo", arguments={"text": "x"}),
            context=context,
        )
    )
    await started.wait()

    task.cancel("original cancellation")
    with pytest.raises(asyncio.CancelledError) as captured:
        await task

    assert captured.value.args == ("original cancellation",)
    assert writer.calls == 1
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_CANCELLED,
    ]


@pytest.mark.asyncio
async def test_executor_preserves_cancellation_when_terminal_delivery_fails(
    tmp_path: Path,
) -> None:
    started = asyncio.Event()

    async def cancellable(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        del arguments, context
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("Cancellation did not stop the handler.")

    context, _, writer = execution_context(tmp_path)
    sink = FailingToolTerminalSink()
    context = replace(
        context,
        emitter=EventEmitter(
            session_id="session_1",
            workspace_key=context.workspace.key,
            sink=sink,
        ),
    )
    executor = ToolExecutor(echo_registry(cancellable), timeout_seconds=30.0)
    task = asyncio.create_task(
        executor.execute(
            ToolRequest(call_id="call_1", tool_name="echo", arguments={"text": "x"}),
            context=context,
        )
    )
    await started.wait()

    task.cancel("original cancellation")
    with pytest.raises(asyncio.CancelledError) as captured:
        await task

    assert captured.value.args == ("original cancellation",)
    assert sink.terminal_attempts == 1
    assert len(writer.activities) == 1


@pytest.mark.asyncio
async def test_executor_repeated_cancel_finishes_terminalization_once(
    tmp_path: Path,
) -> None:
    started = asyncio.Event()

    async def cancellable(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        del arguments, context
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("Cancellation did not stop the handler.")

    context, _, writer = execution_context(tmp_path)
    sink = BlockingToolTerminalSink()
    context = replace(
        context,
        emitter=EventEmitter(
            session_id="session_1",
            workspace_key=context.workspace.key,
            sink=sink,
        ),
    )
    executor = ToolExecutor(echo_registry(cancellable), timeout_seconds=30.0)
    task = asyncio.create_task(
        executor.execute(
            ToolRequest(call_id="call_1", tool_name="echo", arguments={"text": "x"}),
            context=context,
        )
    )
    await started.wait()

    task.cancel("original cancellation")
    await sink.terminal_entered.wait()
    task.cancel("second cancellation")
    sink.release_terminal.set()
    with pytest.raises(asyncio.CancelledError) as captured:
        await task

    assert captured.value.args == ("original cancellation",)
    assert sink.terminal_attempts == 1
    assert [event.event_type for event in sink.events].count(
        EventType.TOOL_CANCELLED
    ) == 1
    assert len(writer.activities) == 1


@pytest.mark.asyncio
async def test_executor_bounds_cancelled_terminal_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()

    async def cancellable(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        del arguments, context
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("Cancellation did not stop the handler.")

    context, _, writer = execution_context(tmp_path)
    sink = BlockingToolTerminalSink()
    context = replace(
        context,
        emitter=EventEmitter(
            session_id="session_1",
            workspace_key=context.workspace.key,
            sink=sink,
        ),
    )
    monkeypatch.setattr(
        "awesome_agent.core.tools.executor._TERMINAL_CANCELLATION_CLEANUP_SECONDS",
        0.01,
    )
    executor = ToolExecutor(echo_registry(cancellable), timeout_seconds=30.0)
    task = asyncio.create_task(
        executor.execute(
            ToolRequest(call_id="call_1", tool_name="echo", arguments={"text": "x"}),
            context=context,
        )
    )
    await started.wait()

    task.cancel("original cancellation")
    await sink.terminal_entered.wait()
    with pytest.raises(asyncio.CancelledError) as captured:
        await asyncio.wait_for(task, timeout=1)

    assert captured.value.args == ("original cancellation",)
    assert sink.terminal_attempts == 1
    assert [event.event_type for event in sink.events].count(
        EventType.TOOL_CANCELLED
    ) == 1
    assert len(writer.activities) == 1


@pytest.mark.asyncio
async def test_executor_waits_for_cancelled_activity_before_terminal_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler_entered = asyncio.Event()

    async def cancellable(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        del arguments, context
        handler_entered.set()
        await asyncio.Event().wait()
        raise AssertionError("Cancellation did not stop the handler.")

    context, sink, _ = execution_context(tmp_path)
    writer = BlockingActivityWriter()
    context = replace(context, activity_writer=writer)
    monkeypatch.setattr(
        "awesome_agent.core.tools.executor._TERMINAL_CANCELLATION_CLEANUP_SECONDS",
        0.01,
    )
    executor = ToolExecutor(echo_registry(cancellable), timeout_seconds=30.0)
    task = asyncio.create_task(
        executor.execute(
            ToolRequest(call_id="call_1", tool_name="echo", arguments={"text": "x"}),
            context=context,
        )
    )
    await handler_entered.wait()

    task.cancel("cancel while handler runs")
    await writer.entered.wait()
    await asyncio.sleep(0.03)

    assert not task.done()
    assert [event.event_type for event in sink.events] == [EventType.TOOL_STARTED]

    writer.release.set()
    with pytest.raises(asyncio.CancelledError) as captured:
        await asyncio.wait_for(task, timeout=1)

    assert captured.value.args == ("cancel while handler runs",)
    [activity] = writer.activities.values()
    assert activity.outcome == "cancelled"
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_CANCELLED,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler_outcome", "terminal_type", "activity_outcome"),
    (
        ("success", EventType.TOOL_COMPLETED, "success"),
        ("error", EventType.TOOL_FAILED, "error"),
    ),
)
async def test_executor_finishes_handler_outcome_when_cancelled_during_terminal_emit(
    tmp_path: Path,
    handler_outcome: str,
    terminal_type: EventType,
    activity_outcome: str,
) -> None:
    handler_calls = 0

    async def completed_handler(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        nonlocal handler_calls
        del arguments, context
        handler_calls += 1
        if handler_outcome == "error":
            raise ExpectedToolFailure(ToolErrorCode.NOT_FOUND, "Missing.")
        return ToolOutput(content="ok")

    context, _, writer = execution_context(tmp_path)
    sink = PreDeliveryBlockingToolTerminalSink()
    context = replace(
        context,
        emitter=EventEmitter(
            session_id="session_1",
            workspace_key=context.workspace.key,
            sink=sink,
        ),
    )
    executor = ToolExecutor(echo_registry(completed_handler))
    task = asyncio.create_task(
        executor.execute(
            ToolRequest(call_id="call_1", tool_name="echo", arguments={"text": "x"}),
            context=context,
        )
    )
    await sink.terminal_entered.wait()

    task.cancel("cancel during terminal emit")
    await asyncio.sleep(0)
    sink.release_terminal.set()
    with pytest.raises(asyncio.CancelledError) as captured:
        await task

    assert captured.value.args == ("cancel during terminal emit",)
    assert handler_calls == 1
    assert sink.terminal_attempts == 1
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        terminal_type,
    ]
    [activity] = writer.activities.values()
    assert activity.outcome == activity_outcome


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler_outcome", "terminal_type", "activity_outcome"),
    (
        ("success", EventType.TOOL_COMPLETED, "success"),
        ("error", EventType.TOOL_FAILED, "error"),
    ),
)
async def test_executor_preserves_handler_outcome_when_cancelled_during_audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    handler_outcome: str,
    terminal_type: EventType,
    activity_outcome: str,
) -> None:
    async def completed_handler(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        del arguments, context
        if handler_outcome == "error":
            raise ExpectedToolFailure(ToolErrorCode.NOT_FOUND, "Missing.")
        return ToolOutput(content="ok")

    context, sink, _ = execution_context(tmp_path)
    writer = BlockingActivityWriter()
    context = replace(context, activity_writer=writer)
    monkeypatch.setattr(
        "awesome_agent.core.tools.executor._TERMINAL_CANCELLATION_CLEANUP_SECONDS",
        0.01,
    )
    executor = ToolExecutor(echo_registry(completed_handler))
    task = asyncio.create_task(
        executor.execute(
            ToolRequest(call_id="call_1", tool_name="echo", arguments={"text": "x"}),
            context=context,
        )
    )
    await writer.entered.wait()

    task.cancel("cancel during audit")
    await asyncio.sleep(0.03)

    assert not task.done()
    assert [event.event_type for event in sink.events] == [EventType.TOOL_STARTED]

    writer.release.set()
    with pytest.raises(asyncio.CancelledError) as captured:
        await asyncio.wait_for(task, timeout=1)

    assert captured.value.args == ("cancel during audit",)
    [activity] = writer.activities.values()
    assert activity.outcome == activity_outcome
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        terminal_type,
    ]


@pytest.mark.asyncio
async def test_executor_bounds_unresponsive_success_terminal_backend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    handler_calls = 0

    async def completed_handler(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        nonlocal handler_calls
        del arguments, context
        handler_calls += 1
        return ToolOutput(content="ok")

    context, _, writer = execution_context(tmp_path)
    sink = PreDeliveryBlockingToolTerminalSink()
    context = replace(
        context,
        emitter=EventEmitter(
            session_id="session_1",
            workspace_key=context.workspace.key,
            sink=sink,
        ),
    )
    monkeypatch.setattr(
        "awesome_agent.core.tools.executor._TERMINAL_CANCELLATION_CLEANUP_SECONDS",
        0.01,
    )
    executor = ToolExecutor(echo_registry(completed_handler))
    task = asyncio.create_task(
        executor.execute(
            ToolRequest(call_id="call_1", tool_name="echo", arguments={"text": "x"}),
            context=context,
        )
    )
    await sink.terminal_entered.wait()

    task.cancel("cancel during terminal emit")
    with pytest.raises(asyncio.CancelledError) as captured:
        await asyncio.wait_for(task, timeout=1)

    assert captured.value.args == ("cancel during terminal emit",)
    assert handler_calls == 1
    assert sink.terminal_attempts == 1
    assert [event.event_type for event in sink.events] == [EventType.TOOL_STARTED]
    [activity] = writer.activities.values()
    assert activity.outcome == "success"
    assert "terminal event delivery is uncertain" in caplog.text


@pytest.mark.asyncio
async def test_executor_does_not_swallow_audit_failure_on_normal_completion(
    tmp_path: Path,
) -> None:
    context, sink, _ = execution_context(tmp_path)
    writer = FailingActivityWriter()
    context = replace(context, activity_writer=writer)
    executor = ToolExecutor(echo_registry())

    with pytest.raises(ToolInvariantError, match="audit finalization"):
        await executor.execute(
            ToolRequest(call_id="call_1", tool_name="echo", arguments={"text": "x"}),
            context=context,
        )

    assert writer.calls == 1
    assert [event.event_type for event in sink.events] == [EventType.TOOL_STARTED]


@pytest.mark.asyncio
async def test_executor_records_safe_invariant_failure_before_reraising(
    tmp_path: Path,
) -> None:
    async def explode(
        arguments: BaseModel,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        raise RuntimeError("raw traceback secret")

    context, sink, writer = execution_context(tmp_path)
    executor = ToolExecutor(echo_registry(explode))

    with pytest.raises(ToolInvariantError):
        await executor.execute(
            ToolRequest(
                call_id="call_1",
                tool_name="echo",
                arguments={"text": "raw input secret"},
            ),
            context=context,
        )

    [activity] = writer.activities.values()
    serialized = activity.model_dump_json()
    assert activity.error_code == "execution_failed"
    assert "raw input secret" not in serialized
    assert "raw traceback secret" not in serialized
    assert [event.event_type for event in sink.events] == [
        EventType.TOOL_STARTED,
        EventType.TOOL_FAILED,
    ]


def test_execution_context_enforces_origin_turn_invariant(tmp_path: Path) -> None:
    context, _, _ = execution_context(tmp_path)

    with pytest.raises(ValueError, match="agent"):
        replace(context, turn_id=None)
    with pytest.raises(ValueError, match="direct"):
        replace(context, origin=ToolExecutionOrigin.DIRECT)

    direct = replace(
        context,
        origin=ToolExecutionOrigin.DIRECT,
        turn_id=None,
    )
    assert direct.thread_id == "thread_1"
