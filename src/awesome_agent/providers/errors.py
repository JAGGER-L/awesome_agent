from __future__ import annotations

import math
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import openai

from awesome_agent.modeling.errors import (
    AuthenticationModelError,
    ConnectionModelError,
    ContextLengthModelError,
    InvalidRequestModelError,
    ModelProviderError,
    ProviderProtocolError,
    RateLimitModelError,
    TimeoutModelError,
    TransientModelError,
)
from awesome_agent.modeling.turns import ProviderId


def _retry_after(error: openai.APIStatusError) -> float | None:
    """Retain only a finite delay, never provider response text or headers."""
    headers = error.response.headers
    for name, scale in (("retry-after", 1.0), ("retry-after-ms", 0.001)):
        value = headers.get(name)
        if not value or len(value) > 128:
            continue
        try:
            seconds = float(value) * scale
        except ValueError:
            if name != "retry-after":
                continue
            try:
                deadline = parsedate_to_datetime(value)
                if deadline.tzinfo is None:
                    continue
                seconds = (deadline - datetime.now(UTC)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                continue
        if math.isfinite(seconds) and seconds >= 0:
            return seconds
    return None


def classify_openai_error(
    error: Exception,
    *,
    provider: ProviderId,
) -> ModelProviderError:
    status_code = getattr(error, "status_code", None)
    lowered = str(error).casefold()
    if isinstance(error, openai.APITimeoutError):
        return TimeoutModelError(
            "Provider request timed out.",
            provider=provider,
        )
    if isinstance(error, openai.APIConnectionError):
        return ConnectionModelError(
            "Provider connection failed.",
            provider=provider,
        )
    if isinstance(error, openai.AuthenticationError):
        return AuthenticationModelError(
            "Provider authentication failed.",
            provider=provider,
            status_code=status_code,
        )
    if isinstance(error, openai.RateLimitError):
        return RateLimitModelError(
            "Provider rate limit exceeded.",
            retry_after_seconds=_retry_after(error),
            provider=provider,
            status_code=status_code,
        )
    if isinstance(error, openai.BadRequestError):
        if "context" in lowered and ("length" in lowered or "token" in lowered):
            return ContextLengthModelError(
                "Provider context limit exceeded.",
                provider=provider,
                status_code=status_code,
            )
        return InvalidRequestModelError(
            "Provider rejected the request.",
            provider=provider,
            status_code=status_code,
        )
    if isinstance(error, openai.APIStatusError) and status_code is not None:
        if status_code >= 500:
            return TransientModelError(
                "Provider service is temporarily unavailable.",
                retry_after_seconds=_retry_after(error),
                provider=provider,
                status_code=status_code,
            )
        return InvalidRequestModelError(
            "Provider rejected the request.",
            provider=provider,
            status_code=status_code,
        )
    return ProviderProtocolError(
        "Provider returned an unexpected response.",
        provider=provider,
        status_code=status_code,
    )
