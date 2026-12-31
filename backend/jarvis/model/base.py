"""Provider-neutral model contracts and interfaces (ADR-001, ADR-002).

Model providers may ONLY return Pydantic-validated `ActionProposal` candidates
wrapped in `ModelProposalResult`. They have no access to approval gates,
permission engines, or desktop executors.
"""

from __future__ import annotations

from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator

from jarvis.schemas import ActionProposal

SupportedImageMimeType = Literal["image/png", "image/jpeg", "image/webp"]
MAX_VISUAL_CONTEXT_BYTES = 10 * 1024 * 1024  # 10 MiB safety cap


class ModelProviderError(Exception):
    """Base error for model provider failures."""


class ModelConfigurationError(ModelProviderError):
    """Raised when required provider configuration (such as an API key) is missing or invalid."""


class ModelTimeoutError(ModelProviderError):
    """Raised when a model provider request exceeds its configured timeout."""


class ModelResponseValidationError(ModelProviderError):
    """Raised when a model response cannot be parsed into a valid `ActionProposal`."""


class VisualContext(BaseModel):
    """Task-scoped visual input passed to a multimodal model provider.

    Per Blueprint v2.1 and ADR-007, screen images sent to Gemini must be limited
    strictly to the visual context required for the active task. Screen capture
    itself is deferred to Milestone 3.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    image_bytes: bytes = Field(min_length=1, max_length=MAX_VISUAL_CONTEXT_BYTES)
    mime_type: SupportedImageMimeType = "image/png"
    scope_label: str = Field(min_length=1)

    @field_validator("scope_label")
    @classmethod
    def _validate_scope_label(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("scope_label must not be blank.")
        return cleaned


class ProposalRequest(BaseModel):
    """Immutable, provider-neutral input requesting a single candidate action proposal."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1)
    task_description: str = Field(min_length=1)
    step_number: int = Field(ge=1, le=1000)
    allowed_apps: tuple[str, ...] = Field(min_length=1)
    visual_context: VisualContext | None = None
    prior_outcomes: tuple[str, ...] = ()

    @field_validator("task_id", "task_description")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank or whitespace-only.")
        return cleaned

    @field_validator("allowed_apps")
    @classmethod
    def _validate_allowed_apps(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(dict.fromkeys(app.strip() for app in value if app.strip()))
        if not cleaned:
            raise ValueError("allowed_apps must include at least one non-empty app name.")
        return cleaned


class TokenUsage(BaseModel):
    """Empirical token usage reported by a model provider call."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)


class ModelProposalResult(BaseModel):
    """Validated action proposal alongside empirical latency and token telemetry."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    proposal: ActionProposal
    provider: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    latency_ms: float = Field(ge=0.0)
    usage: TokenUsage = Field(default_factory=TokenUsage)
    raw_response_id: str | None = None


@runtime_checkable
class ModelProvider(Protocol):
    """Provider-neutral contract for generating structured `ActionProposal` candidates."""

    @property
    def provider_name(self) -> str:
        """Stable identifier for the underlying provider (e.g., 'gemini')."""
        ...

    @property
    def model_name(self) -> str:
        """Configured model identifier used for inference."""
        ...

    def propose_action(self, request: ProposalRequest) -> ModelProposalResult:
        """Generate and validate a single `ActionProposal` for `request`."""
        ...
