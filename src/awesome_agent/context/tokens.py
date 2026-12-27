from __future__ import annotations

import json
from dataclasses import dataclass
from math import ceil, floor

from pydantic import BaseModel, ConfigDict, Field

from awesome_agent.modeling import ModelMessage, ToolDefinition

OUTPUT_RESERVE_TOKENS = 32_768
SAFETY_RESERVE_FRACTION = 0.10
COMPRESSION_THRESHOLD_FRACTION = 0.80


class ContextBudgetTooSmall(ValueError):
    """The effective total cannot support both input and automatic compression."""


def _minimum_context_total() -> int:
    # Solve total = output + floor(total * safety) + minimum input.
    base = OUTPUT_RESERVE_TOKENS + ceil(1 / COMPRESSION_THRESHOLD_FRACTION)
    total = base
    while (required := base + floor(total * SAFETY_RESERVE_FRACTION)) > total:
        total = required
    return total


class ContextBudget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    effective_total: int = Field(gt=0)
    output_reserve: int = Field(ge=0)
    safety_reserve: int = Field(ge=0)
    effective_input_limit: int = Field(gt=0)
    compression_threshold: int = Field(gt=0)


def calculate_context_budget(
    configured_total: int,
    model_context_limit: int,
) -> ContextBudget:
    if configured_total <= 0 or model_context_limit <= 0:
        raise ValueError("context totals must be positive")
    effective_total = min(configured_total, model_context_limit)
    output_reserve = min(OUTPUT_RESERVE_TOKENS, effective_total)
    safety_reserve = floor(effective_total * SAFETY_RESERVE_FRACTION)
    effective_input = effective_total - output_reserve - safety_reserve
    threshold = floor(effective_input * COMPRESSION_THRESHOLD_FRACTION)
    if threshold <= 0:
        raise ContextBudgetTooSmall(
            f"A total of {effective_total} reserves {output_reserve} for output "
            f"and {safety_reserve} for safety. A positive input capacity and "
            f"compression threshold require at least {_minimum_context_total()} tokens."
        )
    return ContextBudget(
        effective_total=effective_total,
        output_reserve=output_reserve,
        safety_reserve=safety_reserve,
        effective_input_limit=effective_input,
        compression_threshold=threshold,
    )


_MESSAGE_OVERHEAD = 8
_STRUCTURAL = "{}[]():,;\n\t"
_JSON_ESCAPES = {
    char: len(json.dumps(char)) - 2 for char in (*map(chr, range(32)), '"', chr(92))
}


def _estimate(length: int, encoded: int, structural: int) -> int:
    divisor = 2 if structural * 5 >= length else 3
    return (encoded + divisor - 1) // divisor


def estimate_text(text: str) -> int:
    return _estimate(
        len(text),
        len(text.encode("utf-8")),
        sum(text.count(char) for char in _STRUCTURAL),
    )


def estimate_messages(messages: tuple[ModelMessage | ToolDefinition, ...]) -> int:
    return sum(
        estimate_text(message.model_dump_json()) + _MESSAGE_OVERHEAD
        for message in messages
    )


@dataclass(frozen=True, slots=True)
class MessageSize:
    """Incremental JSON costs for extending message content without rescanning it."""

    length: int
    encoded: int
    structural: int

    @classmethod
    def measure(cls, message: ModelMessage) -> MessageSize:
        raw = message.model_dump_json()
        return cls(
            len(raw),
            len(raw.encode("utf-8")),
            sum(raw.count(char) for char in _STRUCTURAL),
        )

    def append(self, content: str) -> MessageSize:
        extra = json.dumps(content, ensure_ascii=False)[1:-1]
        return MessageSize(
            self.length + len(extra),
            self.encoded + len(extra.encode("utf-8")),
            self.structural + sum(extra.count(char) for char in _STRUCTURAL),
        )

    @property
    def tokens(self) -> int:
        return _MESSAGE_OVERHEAD + _estimate(self.length, self.encoded, self.structural)

    def fitting_prefix(self, line: str, limit: int) -> int:
        """Find a character boundary in one overlong line, including JSON escapes."""
        chars, encoded, structural = self.length, self.encoded, self.structural
        available = limit - _MESSAGE_OVERHEAD
        best = 0
        for offset, char in enumerate(line, 1):
            escaped = _JSON_ESCAPES.get(char)
            if escaped:
                chars += escaped
                encoded += escaped
            else:
                chars += 1
                encoded += len(char.encode("utf-8"))
                structural += char in _STRUCTURAL
            if encoded > 3 * available:
                break
            if _estimate(chars, encoded, structural) <= available:
                best = offset
        return best

    def can_still_fit(self, limit: int) -> bool:
        # Density can change the divisor. Only the byte lower bound is monotonic.
        return self.encoded <= 3 * (limit - _MESSAGE_OVERHEAD)
