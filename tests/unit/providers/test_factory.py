from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any, cast

import httpx
import pytest
from openai import AsyncOpenAI
from pydantic import SecretStr

from awesome_agent.config import (
    ApplicationConfig,
    BudgetConfig,
    KimiRegion,
    MemoryConfig,
    ProviderConfig,
    SecretStatus,
    SecretValues,
)
from awesome_agent.modeling import (
    ModelRequest,
    ProviderId,
    ProviderRetrying,
    SelectedModel,
    TextDelta,
    TurnCompleted,
    TurnFailed,
    UserMessage,
)
from awesome_agent.providers import managed_gateway_factory


class _TrackingClient:
    def __init__(self, name: str, closed: list[str]) -> None:
        self.name = name
        self._closed = closed
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1
        self._closed.append(self.name)


class _FailingCloseClient(_TrackingClient):
    async def close(self) -> None:
        await super().close()
        raise RuntimeError("provider cleanup failed")


def _application() -> ApplicationConfig:
    return ApplicationConfig(
        providers=ProviderConfig(),
        budgets=BudgetConfig(provider_retries=1),
        memory=MemoryConfig(),
        secret_status=SecretStatus(
            deepseek_api_key=True,
            moonshot_api_key=True,
        ),
    )


def _secrets() -> SecretValues:
    return SecretValues(
        deepseek_api_key=SecretStr("deepseek-secret"),
        moonshot_api_key=SecretStr("kimi-secret"),
    )


class _InterruptedStream(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'data: {"choices":[{"index":0,"delta":{"content":"partial"}}]}\n\n'
        raise httpx.ReadError("disconnected")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "model"),
    [("deepseek", "deepseek/deepseek-v4-flash"), ("kimi", "kimi/kimi-k2.6")],
)
@pytest.mark.parametrize(
    ("scenario", "limit"),
    [
        ("limited", 0),
        ("limited", 1),
        ("limited", 2),
        ("timeout", 2),
        ("server", 1),
        ("success", 2),
        ("interrupt", 2),
        ("cancel", 2),
        ("long_wait", 2),
    ],
)
async def test_managed_transport_attempts_follow_the_gateway_budget(
    provider: ProviderId,
    model: str,
    scenario: str,
    limit: int,
) -> None:
    attempts = 0
    waits: list[float] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if scenario == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if scenario == "interrupt":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=_InterruptedStream(),
            )
        if scenario == "success" and attempts == 3:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=(
                    b'data: {"choices":[{"index":0,"delta":{"content":"done"},'
                    b'"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
                ),
            )
        headers = (
            {"retry-after-ms": "1"}
            if scenario == "limited"
            else {"retry-after": "60" if scenario == "long_wait" else "2"}
        )
        return httpx.Response(
            503 if scenario == "server" else 429,
            headers=headers,
            json={"error": {"message": "fixture"}},
        )

    def client(**kwargs: Any) -> AsyncOpenAI:
        return AsyncOpenAI(
            **kwargs,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        )

    async def pause(delay: float) -> None:
        waits.append(delay)
        if scenario == "cancel":
            raise asyncio.CancelledError

    application = _application().model_copy(
        update={"budgets": BudgetConfig(provider_retries=limit)}
    )
    selected = SelectedModel(provider=provider, model=model)
    request = ModelRequest(
        messages=(UserMessage(content="test"),), thinking_enabled=False
    )
    async with managed_gateway_factory(
        application, _secrets(), client_factory=client
    ) as build:
        gateway = build(provider, model)
        gateway._sleeper = pause
        if scenario == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await gateway.complete(selected, request)
            assert attempts == 1 and waits == [2]
            return
        events = [event async for event in gateway.stream(selected, request)]
    announced = [event for event in events if isinstance(event, ProviderRetrying)]
    assert attempts == (1 if scenario in {"interrupt", "long_wait"} else limit + 1)
    assert attempts == 1 + len(announced) == 1 + len(waits)
    if scenario == "success":
        assert isinstance(events[-1], TurnCompleted)
        assert events[-1].turn.usage.provider_retries == 2
        assert waits == [2, 2]
    else:
        assert isinstance(events[-1], TurnFailed)
        if scenario == "interrupt":
            assert any(isinstance(event, TextDelta) for event in events)
        if scenario == "server":
            assert waits == [2]


@pytest.mark.asyncio
async def test_managed_factory_reuses_candidate_clients_and_closes_in_reverse() -> None:
    created: list[tuple[dict[str, object], _TrackingClient]] = []
    closed: list[str] = []

    def construct(**kwargs: object) -> AsyncOpenAI:
        name = "deepseek" if "deepseek" in str(kwargs["base_url"]) else "kimi"
        client = _TrackingClient(name, closed)
        created.append((dict(kwargs), client))
        return cast(AsyncOpenAI, cast(Any, client))

    async with managed_gateway_factory(
        _application(),
        _secrets(),
        client_factory=construct,
    ) as build:
        deepseek_flash = build("deepseek", "deepseek/deepseek-v4-flash")
        deepseek_pro = build("deepseek", "deepseek/deepseek-v4-pro")
        kimi = build("kimi", "kimi/kimi-k2.6")
        deepseek_clients = {
            cast(Any, provider)._client
            for gateway in (deepseek_flash, deepseek_pro)
            for provider in cast(Any, gateway)._providers.values()
        }
        kimi_client = next(iter(cast(Any, kimi)._providers.values()))._client

        assert len(deepseek_clients) == 1
        assert kimi_client not in deepseek_clients
        assert cast(Any, deepseek_flash)._retry_policy.max_retries == 1
        assert all(client.close_calls == 0 for _, client in created)

    assert [kwargs["timeout"] for kwargs, _ in created] == [60.0, 60.0]
    assert [kwargs["max_retries"] for kwargs, _ in created] == [0, 0]
    assert [str(kwargs["base_url"]) for kwargs, _ in created] == [
        "https://api.deepseek.com",
        "https://api.moonshot.cn/v1",
    ]
    assert closed == ["kimi", "deepseek"]
    assert all(client.close_calls == 1 for _, client in created)


@pytest.mark.asyncio
async def test_partial_provider_construction_failure_closes_first_client() -> None:
    closed: list[str] = []
    first = _TrackingClient("deepseek", closed)
    calls = 0

    def construct(**_: object) -> AsyncOpenAI:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("second provider construction failed")
        return cast(AsyncOpenAI, cast(Any, first))

    with pytest.raises(RuntimeError, match="second provider construction failed"):
        async with managed_gateway_factory(
            _application(),
            _secrets(),
            client_factory=construct,
        ):
            raise AssertionError("factory must not be published")

    assert first.close_calls == 1
    assert closed == ["deepseek"]


@pytest.mark.asyncio
async def test_partial_construction_preserves_primary_when_cleanup_fails() -> None:
    closed: list[str] = []
    first = _FailingCloseClient("deepseek", closed)
    calls = 0

    def construct(**_: object) -> AsyncOpenAI:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError("primary provider construction failure")
        return cast(AsyncOpenAI, cast(Any, first))

    with pytest.raises(ValueError, match="primary provider construction failure"):
        async with managed_gateway_factory(
            _application(),
            _secrets(),
            client_factory=construct,
        ):
            raise AssertionError("factory must not be published")

    assert first.close_calls == 1
    assert closed == ["deepseek"]


@pytest.mark.asyncio
async def test_unconfigured_candidate_creates_no_provider_clients() -> None:
    application = _application().model_copy(update={"secret_status": SecretStatus()})
    calls = 0

    def construct(**_: object) -> AsyncOpenAI:
        nonlocal calls
        calls += 1
        raise AssertionError("unconfigured candidate must not create a client")

    async with managed_gateway_factory(
        application,
        SecretValues(),
        client_factory=construct,
    ) as build:
        with pytest.raises(AssertionError, match="credential preflight"):
            build("deepseek", "deepseek/deepseek-v4-flash")

    assert calls == 0


@pytest.mark.asyncio
async def test_kimi_region_is_frozen_into_candidate_client() -> None:
    application = _application().model_copy(
        update={
            "providers": ProviderConfig(kimi_region=KimiRegion.GLOBAL),
            "secret_status": SecretStatus(moonshot_api_key=True),
        }
    )
    secrets = SecretValues(moonshot_api_key=SecretStr("kimi-secret"))
    captured: list[dict[str, object]] = []
    client = _TrackingClient("kimi", [])

    def construct(**kwargs: object) -> AsyncOpenAI:
        captured.append(dict(kwargs))
        return cast(AsyncOpenAI, cast(Any, client))

    async with managed_gateway_factory(
        application,
        secrets,
        client_factory=construct,
    ) as build:
        gateway = build("kimi", "kimi/kimi-k2.6")
        assert cast(Any, gateway)._retry_policy.max_retries == 1

    assert str(captured[0]["base_url"]) == "https://api.moonshot.ai/v1"
    assert client.close_calls == 1
