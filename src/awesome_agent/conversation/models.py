from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from typing import Literal, NamedTuple, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from awesome_agent.config.models import BudgetConfig
from awesome_agent.core.citations import Citation, CitationAllocator

_MAX_JSON_SAFE_INTEGER = 9_007_199_254_740_991


class ThreadEntryKind(StrEnum):
    USER_MESSAGE = "user_message"
    ASSISTANT_MESSAGE = "assistant_message"
    DIRECT_COMMAND = "direct_command"


class ThreadTitleSource(StrEnum):
    AUTOMATIC = "automatic"
    MANUAL = "manual"


class TurnStatus(StrEnum):
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RecoveryCandidate(NamedTuple):
    thread_id: str
    turn_id: str
    status: TurnStatus


class ToolActivityOrigin(StrEnum):
    AGENT = "agent"
    DIRECT = "direct"


class ToolActivityOutcome(StrEnum):
    SUCCESS = "success"
    ERROR = "error"
    CANCELLED = "cancelled"


class ThreadLineage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    kind: Literal["fork", "retry"]
    source_thread_id: str = Field(min_length=1, max_length=128)
    source_turn_id: str = Field(min_length=1, max_length=128)


class UsageSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    input_tokens: int = Field(default=0, ge=0, le=_MAX_JSON_SAFE_INTEGER)
    output_tokens: int = Field(default=0, ge=0, le=_MAX_JSON_SAFE_INTEGER)
    reasoning_tokens: int = Field(default=0, ge=0, le=_MAX_JSON_SAFE_INTEGER)
    cache_read_tokens: int = Field(default=0, ge=0, le=_MAX_JSON_SAFE_INTEGER)
    cache_write_tokens: int = Field(default=0, ge=0, le=_MAX_JSON_SAFE_INTEGER)
    model_calls: int = Field(default=0, ge=0, le=_MAX_JSON_SAFE_INTEGER)
    tool_calls: int = Field(default=0, ge=0, le=_MAX_JSON_SAFE_INTEGER)
    provider_retries: int = Field(default=0, ge=0, le=_MAX_JSON_SAFE_INTEGER)
    compressions: int = Field(default=0, ge=0, le=_MAX_JSON_SAFE_INTEGER)
    web_requests: int = Field(default=0, ge=0, le=_MAX_JSON_SAFE_INTEGER)
    active_execution_seconds: float = Field(default=0.0, ge=0.0)

    def with_web_reservations(self, reserved: int) -> UsageSummary:
        if reserved <= self.web_requests:
            return self
        return self.model_copy(update={"web_requests": reserved})

    def __add__(self, other: UsageSummary) -> UsageSummary:
        return UsageSummary(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
            model_calls=self.model_calls + other.model_calls,
            tool_calls=self.tool_calls + other.tool_calls,
            provider_retries=self.provider_retries + other.provider_retries,
            compressions=self.compressions + other.compressions,
            web_requests=self.web_requests + other.web_requests,
            active_execution_seconds=(
                self.active_execution_seconds + other.active_execution_seconds
            ),
        )


class Thread(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=128)
    workspace_key: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=500)
    title_source: ThreadTitleSource = ThreadTitleSource.AUTOMATIC
    current_model: str | None = Field(default=None, max_length=200)
    thinking_enabled: bool = True
    skill_mode: str = Field(default="auto", min_length=1, max_length=64)
    lineage: ThreadLineage | None = None
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def validate_aware_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamps must include a timezone")
        return value

    @model_serializer(mode="wrap")
    def serialize_with_nullable_lineage(
        self,
        handler: SerializerFunctionWrapHandler,
        info: SerializationInfo,
    ) -> object:
        serialized = handler(self)
        if (
            isinstance(serialized, dict)
            and "lineage" not in serialized
            and _serialization_includes_field(info.include, "lineage")
            and not _serialization_excludes_field(info.exclude, "lineage")
        ):
            serialized["lineage"] = None
        return serialized


class AssistantEntryMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    citations: tuple[Citation, ...] = Field(default=(), strict=False, max_length=128)

    @model_validator(mode="after")
    def validate_citation_sequence(self) -> Self:
        CitationAllocator(self.citations)
        return self


class ThreadEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=128)
    thread_id: str = Field(min_length=1, max_length=128)
    sequence: int = Field(ge=1, le=_MAX_JSON_SAFE_INTEGER)
    kind: ThreadEntryKind
    content: str = Field(max_length=200_000)
    client_message_id: str | None = Field(
        default=None,
        pattern=r"^client_[A-Za-z0-9_-]+$",
        max_length=128,
    )
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    created_at: datetime

    @model_validator(mode="before")
    @classmethod
    def normalize_assistant_metadata(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        kind = value.get("kind")
        if kind not in {
            ThreadEntryKind.ASSISTANT_MESSAGE,
            ThreadEntryKind.ASSISTANT_MESSAGE.value,
        }:
            return value
        normalized = dict(value)
        normalized["metadata"] = AssistantEntryMetadata.model_validate(
            value.get("metadata", {})
        ).model_dump(mode="json")
        return normalized

    @model_validator(mode="after")
    def validate_direct_command_bound(self) -> Self:
        if self.kind is ThreadEntryKind.USER_MESSAGE:
            if self.client_message_id is None:
                raise ValueError("user_message requires client_message_id")
        elif self.client_message_id is not None:
            raise ValueError("client_message_id is only valid for user_message")
        if self.kind is ThreadEntryKind.DIRECT_COMMAND and len(self.content) > 30_000:
            raise ValueError("direct_command content exceeds 30000 characters")
        return self


class Turn(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=128)
    thread_id: str = Field(min_length=1, max_length=128)
    checkpoint_key: str = Field(min_length=1, max_length=128)
    status: TurnStatus
    provider: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=200)
    thinking_enabled: bool = False
    skill_mode: str = Field(default="auto", min_length=1, max_length=64)
    budgets: BudgetConfig
    user_entry_id: str = Field(min_length=1, max_length=128)
    assistant_entry_id: str | None = Field(default=None, max_length=128)
    usage: UsageSummary = Field(default_factory=UsageSummary)
    termination_reason: str | None = Field(default=None, max_length=128)
    error_code: str | None = Field(default=None, max_length=128)
    context_manifest: tuple[dict[str, JsonValue], ...] = ()
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None

    @model_validator(mode="after")
    def validate_identity_and_terminal_shape(self) -> Self:
        if self.checkpoint_key != self.id:
            raise ValueError("checkpoint_key must equal the Turn id")
        if self.status is TurnStatus.IN_PROGRESS:
            if self.completed_at is not None:
                raise ValueError("in-progress Turn cannot have completed_at")
            if self.assistant_entry_id is not None:
                raise ValueError("in-progress Turn cannot have assistant_entry_id")
            if self.error_code is not None:
                raise ValueError("in-progress Turn cannot have error_code")
            return self
        if self.completed_at is None:
            raise ValueError("terminal Turn requires completed_at")
        if self.status is TurnStatus.COMPLETED:
            if self.assistant_entry_id is None:
                raise ValueError("completed Turn requires assistant_entry_id")
            if self.error_code is not None:
                raise ValueError("completed Turn cannot have error_code")
        if self.status is TurnStatus.FAILED and self.error_code is None:
            raise ValueError("failed Turn requires error_code")
        return self


class ThreadSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    thread_id: str = Field(min_length=1, max_length=128)
    content: str = Field(max_length=200_000)
    content_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    covered_entry_sequence: int = Field(ge=0, le=_MAX_JSON_SAFE_INTEGER)
    covered_turn_count: int = Field(ge=0, le=_MAX_JSON_SAFE_INTEGER)
    estimated_tokens: int = Field(ge=0, le=_MAX_JSON_SAFE_INTEGER)
    provider: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=200)
    updated_at: datetime


class ToolActivity(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=128)
    thread_id: str = Field(min_length=1, max_length=128)
    turn_id: str | None = Field(default=None, max_length=128)
    operation_id: str = Field(min_length=1, max_length=128)
    call_id: str = Field(min_length=1, max_length=128)
    sequence: int = Field(ge=1, le=_MAX_JSON_SAFE_INTEGER)
    origin: ToolActivityOrigin
    tool_name: str = Field(min_length=1, max_length=200)
    outcome: ToolActivityOutcome
    input_summary: str = Field(default="", max_length=2_000)
    result_summary: str = Field(default="", max_length=4_000)
    error_code: str | None = Field(default=None, max_length=128)
    duration_ms: int = Field(ge=0, le=_MAX_JSON_SAFE_INTEGER)
    change_set_id: str | None = Field(default=None, max_length=128)
    created_at: datetime

    @model_validator(mode="after")
    def validate_origin_turn(self) -> Self:
        if self.origin is ToolActivityOrigin.AGENT and self.turn_id is None:
            raise ValueError("agent ToolActivity requires turn_id")
        if self.origin is ToolActivityOrigin.DIRECT and self.turn_id is not None:
            raise ValueError("direct ToolActivity forbids turn_id")
        return self


class ThreadView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    thread: Thread
    entries: tuple[ThreadEntry, ...] = ()
    turns: tuple[Turn, ...] = ()
    summary: ThreadSummary | None = None
    tool_activities: tuple[ToolActivity, ...] = ()


class ThreadListPage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    threads: tuple[Thread, ...] = ()
    has_more: bool = False


class ThreadPage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    view: ThreadView
    has_more: bool = False
    next_before_sequence: int | None = Field(
        default=None,
        ge=1,
        le=_MAX_JSON_SAFE_INTEGER,
    )


def _serialization_excludes_field(exclude: object, field: str) -> bool:
    if isinstance(exclude, set):
        return field in exclude
    if isinstance(exclude, dict):
        return field in exclude
    return False


def _serialization_includes_field(include: object, field: str) -> bool:
    if include is None:
        return True
    if isinstance(include, set):
        return field in include
    if isinstance(include, dict):
        return field in include
    return True
