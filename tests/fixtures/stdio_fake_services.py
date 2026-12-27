from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import openai

from awesome_agent.application.composition import compose_local_application
from awesome_agent.config import CredentialValidation, CredentialValidationStatus
from awesome_agent.modeling import (
    AssistantMessage,
    GatewayEvent,
    ModelGateway,
    ModelRequest,
    ModelTurn,
    RetryPolicy,
    SelectedModel,
    StopReason,
    TextDelta,
    ToolCall,
    TurnCompleted,
)
from awesome_agent.protocol.stdio import (
    JsonLineWriter,
    ProtocolEventSink,
    serve_stdio,
)
from awesome_agent.providers.deepseek import DeepSeekProvider
from awesome_agent.providers.kimi import KimiProvider


class FakeCredentialValidator:
    async def validate(
        self, provider: str, api_key: object, **_: object
    ) -> CredentialValidation:
        del provider
        raw = api_key.get_secret_value()  # type: ignore[attr-defined]
        if raw == "invalid-test-key":
            return CredentialValidation(
                status=CredentialValidationStatus.INVALID,
                code="credential_rejected",
            )
        if raw == "unverified-test-key":
            return CredentialValidation(
                status=CredentialValidationStatus.UNVERIFIED,
                code="provider_unreachable",
            )
        return CredentialValidation(
            status=CredentialValidationStatus.VALID,
            code="credential_valid",
        )


class _Stdout:
    async def write(self, data: bytes) -> None:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()


class FakeGateway:
    def __init__(self, provider: str, model: str) -> None:
        self.provider = provider
        self.model = model
        self.calls = 0

    async def stream(
        self,
        selected: SelectedModel,
        request: ModelRequest,
    ) -> AsyncIterator[GatewayEvent]:
        self.calls += 1
        supplied = "\n".join(message.content for message in request.messages)
        if "wait forever" in supplied:
            await asyncio.sleep(3_600)
        if "use tool" in supplied and self.calls == 1:
            calls = [
                ToolCall(
                    call_id="call_read",
                    name="read_file",
                    arguments_json='{"path":"sample.txt"}',
                )
            ]
            if "create an audited change" in supplied:
                calls.append(
                    ToolCall(
                        call_id="call_write",
                        name="write_file",
                        arguments_json='{"path":"agent-created.txt","content":"tested"}',
                    )
                )
            yield TurnCompleted(
                turn=ModelTurn(
                    provider=selected.provider,
                    model=selected.model,
                    assistant=AssistantMessage(tool_calls=tuple(calls)),
                    stop_reason=StopReason.TOOL_CALLS,
                )
            )
            return
        yield TextDelta(text="fixture done")
        yield TurnCompleted(
            turn=ModelTurn(
                provider=selected.provider,
                model=selected.model,
                assistant=AssistantMessage(content="fixture done"),
                stop_reason=StopReason.COMPLETED,
            )
        )

    async def complete(
        self,
        selected: SelectedModel,
        request: ModelRequest,
    ) -> ModelTurn:
        completed = [
            event.turn
            async for event in self.stream(selected, request)
            if isinstance(event, TurnCompleted)
        ]
        return completed[0]


def _stream_gateway(provider: str, model: str, scenario: str) -> ModelGateway:
    """Run the production adapter against a local replacement for the SDK stream."""

    async def chunks() -> AsyncIterator[object]:
        if scenario != "early":
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content="fixture done" if scenario == "ok" else "partial"
                        ),
                        finish_reason="stop" if scenario == "ok" else None,
                    )
                ]
            )
        if scenario in {"early", "late"}:
            raise openai.APITimeoutError(
                request=httpx.Request("POST", "https://example.invalid")
            )

    client = cast(
        Any,
        SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=AsyncMock(return_value=chunks()))
            )
        ),
    )
    adapter = (
        KimiProvider(api_key="fake-key", model=model, client=client)
        if provider == "kimi"
        else DeepSeekProvider(api_key="fake-key", model=model, client=client)
    )
    return ModelGateway(
        {adapter.provider_id: adapter},
        retry_policy=RetryPolicy(max_retries=0),
        sleeper=asyncio.sleep,
    )


async def run() -> None:
    provider = os.environ.get("AWESOME_FAKE_PROVIDER", "deepseek")
    print("fixture core log", file=sys.stderr, flush=True)
    home = Path(os.environ["AWESOME_HOME"])
    workspace = Path(os.environ["AWESOME_WORKSPACE"])
    writer = JsonLineWriter(_Stdout())

    def gateway_factory(selected_provider: str, selected_model: str) -> object:
        if scenario := os.environ.get("AWESOME_FAKE_STREAM"):
            if provider != selected_provider:
                raise AssertionError("Wrong fixture provider")
            return _stream_gateway(selected_provider, selected_model, scenario)
        return cast(object, FakeGateway(selected_provider, selected_model))

    secret_name = "DEEPSEEK_API_KEY" if provider == "deepseek" else "MOONSHOT_API_KEY"
    credential_flow = os.environ.get("AWESOME_FAKE_CREDENTIAL_FLOW") == "1"
    facade = await compose_local_application(
        home=home,
        workspace=workspace,
        event_sink=ProtocolEventSink(writer),
        environ={} if credential_flow else {secret_name: "fake-key"},
        gateway_factory=cast(Any, gateway_factory),
        credential_validator=FakeCredentialValidator() if credential_flow else None,
    )
    await serve_stdio(facade, writer=writer)


if __name__ == "__main__":
    asyncio.run(run())
