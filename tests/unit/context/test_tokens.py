import pytest

from awesome_agent.context import (
    OUTPUT_RESERVE_TOKENS,
    ContextBudget,
    calculate_context_budget,
    estimate_messages,
    estimate_text,
)
from awesome_agent.context.tokens import MessageSize
from awesome_agent.modeling import SystemMessage, UserMessage


def test_default_256k_budget_uses_one_integer_rounding_rule() -> None:
    budget = calculate_context_budget(262_144, 262_144)

    assert budget == ContextBudget(
        effective_total=262_144,
        output_reserve=32_768,
        safety_reserve=26_214,
        effective_input_limit=203_162,
        compression_threshold=162_529,
    )


def test_model_limit_and_user_reduction_take_the_minimum() -> None:
    assert calculate_context_budget(262_144, 128_000).effective_total == 128_000
    assert calculate_context_budget(64_000, 128_000).effective_total == 64_000
    assert calculate_context_budget(128_000, 128_000).safety_reserve == 12_800


def test_too_small_total_is_rejected() -> None:
    with pytest.raises(ValueError, match="positive input"):
        calculate_context_budget(OUTPUT_RESERVE_TOKENS, OUTPUT_RESERVE_TOKENS)


@pytest.mark.parametrize("total", [1, 32768, 36407, 36408, 36409, 36410])
@pytest.mark.parametrize("source", ["configured", "model"])
def test_unusable_budget_identifies_allocation_and_minimum(
    total: int, source: str
) -> None:
    with pytest.raises(ValueError, match="positive input") as caught:
        calculate_context_budget(
            total if source == "configured" else 262144,
            total if source == "model" else 262144,
        )
    message = str(caught.value)
    assert str(total) in message and "36411" in message and "threshold" in message


def test_smallest_usable_budget_has_positive_threshold() -> None:
    budget = calculate_context_budget(36411, 262144)
    assert budget.effective_input_limit == 2
    assert budget.compression_threshold == 1


def test_estimator_is_deterministic_conservative_and_monotonic() -> None:
    prose = "hello world"
    non_ascii = "你好世界"
    code = '{"items": [1, 2, 3], "enabled": true}'

    assert estimate_text(prose) == estimate_text(prose)
    assert estimate_text(non_ascii) >= len(non_ascii)
    assert estimate_text(code) >= estimate_text("items 1 2 3 enabled true")
    assert estimate_text(prose + " appended") >= estimate_text(prose)
    assert estimate_text("x") >= 1
    assert estimate_text("") == 0


def test_incremental_estimate_matches_json_with_escaping_and_density_changes() -> None:
    content = "prefix"
    size = MessageSize.measure(UserMessage(content=content))
    lowered = False
    for extra in (
        '{"密钥":1}' * 40,
        *("a" * 10 for _ in range(70)),
        '\\"\r\n\t😀\x00',
        "{}[]" * 12,
    ):
        before = size.tokens
        content += extra
        size = size.append(extra)
        assert size.tokens == estimate_messages((UserMessage(content=content),))
        lowered |= size.tokens < before
    assert lowered


@pytest.mark.parametrize(
    "line",
    [
        'foo"\x00\t中😀\\' * 9,
        "{}[]:" * 10 + "x" * 220,
        "\x01\x02\x03\u2028\n\f\r\b" * 6,
    ],
)
def test_incremental_character_cut_matches_full_serialization(line: str) -> None:
    size = MessageSize.measure(UserMessage(content="base"))
    costs = [
        estimate_messages((UserMessage(content="base" + line[:i]),))
        for i in range(len(line) + 1)
    ]
    for limit in range(min(costs) - 1, max(costs) + 1):
        expected = max((i for i, cost in enumerate(costs) if cost <= limit), default=0)
        assert size.fitting_prefix(line, limit) == expected


def test_message_estimate_includes_structural_overhead() -> None:
    messages = (
        SystemMessage(content="policy"),
        UserMessage(content="inspect"),
    )

    assert estimate_messages(messages) > sum(
        estimate_text(message.content) for message in messages
    )
