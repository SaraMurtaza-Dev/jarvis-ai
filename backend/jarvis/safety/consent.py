"""Explicit, separated consent enforcement for local screen capture vs. Gemini visual upload (M4).

Mandatory separation (M4 Requirement #7):
- `ConsentScope.LOCAL_SCREEN_CAPTURE`: authorizes local macOS screen capture (`M3`).
- `ConsentScope.SEND_VISUAL_TO_GEMINI`: authorizes transmitting captured images to Gemini (`M2`).

Granting one scope NEVER implies or grants the other. Both scopes are bound to
`(session_id, task_id)` and automatically invalidated if emergency stop latches.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from jarvis.model.base import (
    ModelProposalResult,
    ModelProvider,
    ProposalRequest,
)
from jarvis.perception.capture import (
    CapturedFrame,
    CaptureRegion,
    ScreenCapturer,
    SupportedImageMimeType,
)
from jarvis.safety.emergency import EmergencyStopController


def _utc_now() -> datetime:
    return datetime.now(UTC)


class ConsentScope(StrEnum):
    """Distinct, non-overlapping consent scopes for visual/audio perception and cloud inference."""

    LOCAL_SCREEN_CAPTURE = "local_screen_capture"
    SEND_VISUAL_TO_GEMINI = "send_visual_to_gemini"
    LOCAL_MICROPHONE_CAPTURE = "local_microphone_capture"
    SEND_AUDIO_TO_GEMINI = "send_audio_to_gemini"


class ConsentError(PermissionError):
    """Base error raised when required user consent has not been granted."""


class LocalScreenConsentError(ConsentError):
    """Raised when local screen capture is attempted without explicit local-capture consent."""


class VisualTransmissionConsentError(ConsentError):
    """Raised when sending visual data to Gemini is attempted without explicit transmission consent."""


class LocalMicrophoneConsentError(ConsentError):
    """Raised when local microphone capture is attempted without explicit microphone consent."""


class AudioTransmissionConsentError(ConsentError):
    """Raised when sending audio data to Gemini is attempted without explicit audio-upload consent."""


class ConsentRecord(BaseModel):
    """Immutable audit record of a consent grant or revocation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    scope: ConsentScope
    granted: bool
    granted_by: str = Field(min_length=1)
    decided_at: datetime = Field(default_factory=_utc_now)


class ConsentManager:
    """Thread-safe manager tracking separate local-capture and visual-transmission consents."""

    def __init__(
        self,
        emergency_stop: EmergencyStopController,
        *,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._emergency_stop = emergency_stop
        self._clock = clock
        self._lock = threading.Lock()
        self._generation = 0
        self._grants: dict[tuple[str, str, ConsentScope], ConsentRecord] = {}
        self._grant_generations: dict[tuple[str, str, ConsentScope], int] = {}
        self.history: list[ConsentRecord] = []

    @property
    def session_id(self) -> str:
        return self._emergency_stop.session_id

    def grant(
        self,
        task_id: str,
        scope: ConsentScope,
        *,
        granted_by: str = "user",
    ) -> ConsentRecord:
        """Explicitly grant `scope` for `(session_id, task_id)`."""
        self._emergency_stop.assert_not_triggered()
        cleaned_task = task_id.strip()
        if not cleaned_task:
            raise ValueError("task_id must not be blank.")
        record = ConsentRecord(
            session_id=self.session_id,
            task_id=cleaned_task,
            scope=scope,
            granted=True,
            granted_by=granted_by.strip() or "user",
            decided_at=self._clock(),
        )
        with self._lock:
            self._generation += 1
            key = (self.session_id, cleaned_task, scope)
            self._grants[key] = record
            self._grant_generations[key] = self._generation
            self.history.append(record)
        return record

    def revoke(
        self,
        task_id: str,
        scope: ConsentScope,
        *,
        revoked_by: str = "user",
    ) -> ConsentRecord:
        """Revoke `scope` for `(session_id, task_id)`."""
        cleaned_task = task_id.strip()
        record = ConsentRecord(
            session_id=self.session_id,
            task_id=cleaned_task,
            scope=scope,
            granted=False,
            granted_by=revoked_by.strip() or "user",
            decided_at=self._clock(),
        )
        with self._lock:
            key = (self.session_id, cleaned_task, scope)
            self._grants.pop(key, None)
            self._grant_generations.pop(key, None)
            self.history.append(record)
        return record

    def has_consent(self, task_id: str, scope: ConsentScope) -> bool:
        """Return True strictly when `scope` is granted for `(session_id, task_id)` and not stopped."""
        if self._emergency_stop.is_triggered:
            return False
        with self._lock:
            record = self._grants.get((self.session_id, task_id.strip(), scope))
            return record is not None and record.granted

    def get_grant_generation(self, task_id: str, scope: ConsentScope) -> int | None:
        """Return the monotonic grant generation for `(session_id, task_id, scope)` if active."""
        if self._emergency_stop.is_triggered:
            return None
        with self._lock:
            key = (self.session_id, task_id.strip(), scope)
            record = self._grants.get(key)
            if record is None or not record.granted:
                return None
            return self._grant_generations.get(key)

    def is_grant_generation_active(
        self,
        task_id: str,
        scope: ConsentScope,
        expected_generation: int,
    ) -> bool:
        """Return True strictly if the exact grant generation is still active (ABA-safe)."""
        if self._emergency_stop.is_triggered:
            return False
        with self._lock:
            key = (self.session_id, task_id.strip(), scope)
            record = self._grants.get(key)
            if record is None or not record.granted:
                return False
            return self._grant_generations.get(key) == expected_generation

    def require_consent(self, task_id: str, scope: ConsentScope) -> None:
        """Assert that `scope` is explicitly granted for `(session_id, task_id)`."""
        self._emergency_stop.assert_not_triggered()
        if self.has_consent(task_id, scope):
            return
        if scope == ConsentScope.LOCAL_SCREEN_CAPTURE:
            raise LocalScreenConsentError(
                f"Explicit user consent ({scope.value}) is required before local screen capture "
                f"for task '{task_id}' in session '{self.session_id}'."
            )
        if scope == ConsentScope.SEND_VISUAL_TO_GEMINI:
            raise VisualTransmissionConsentError(
                f"Explicit user consent ({scope.value}) is required before sending visual data "
                f"to Gemini for task '{task_id}' in session '{self.session_id}'."
            )
        if scope == ConsentScope.LOCAL_MICROPHONE_CAPTURE:
            raise LocalMicrophoneConsentError(
                f"Explicit user consent ({scope.value}) is required before local microphone "
                f"capture for task '{task_id}' in session '{self.session_id}'."
            )
        raise AudioTransmissionConsentError(
            f"Explicit user consent ({scope.value}) is required before sending audio data "
            f"to Gemini for task '{task_id}' in session '{self.session_id}'."
        )


class ConsentedScreenCapturer:
    """Wrapper around `ScreenCapturer` that enforces `LOCAL_SCREEN_CAPTURE` consent and stop checks."""

    def __init__(
        self,
        capturer: ScreenCapturer,
        consent_manager: ConsentManager,
    ) -> None:
        self._capturer = capturer
        self._consent = consent_manager

    def require_local_consent(self, task_id: str) -> None:
        """Assert `LOCAL_SCREEN_CAPTURE` consent without invoking the underlying capturer."""
        self._consent.require_consent(task_id, ConsentScope.LOCAL_SCREEN_CAPTURE)

    def capture(
        self,
        task_id: str,
        scope_label: str,
        *,
        monitor_index: int = 1,
        region: CaptureRegion | None = None,
        mime_type: SupportedImageMimeType = "image/png",
        max_dimension: int | None = None,
        persist: bool = False,
    ) -> CapturedFrame:
        """Capture a local screen frame only when `LOCAL_SCREEN_CAPTURE` consent is active."""
        self._consent.require_consent(task_id, ConsentScope.LOCAL_SCREEN_CAPTURE)
        return self._capturer.capture(
            scope_label,
            monitor_index=monitor_index,
            region=region,
            mime_type=mime_type,
            max_dimension=max_dimension,
            persist=persist,
        )


class ConsentedModelProvider:
    """Wrapper around `ModelProvider` enforcing `SEND_VISUAL_TO_GEMINI` consent on visual requests."""

    def __init__(
        self,
        provider: ModelProvider,
        consent_manager: ConsentManager,
    ) -> None:
        self._provider = provider
        self._consent = consent_manager

    @property
    def provider_name(self) -> str:
        return self._provider.provider_name

    @property
    def model_name(self) -> str:
        return self._provider.model_name

    def propose_action(self, request: ProposalRequest) -> ModelProposalResult:
        """Invoke `provider` only if emergency stop is clear and visual upload consent is granted."""
        self._consent._emergency_stop.assert_not_triggered()
        if request.visual_context is not None:
            self._consent.require_consent(request.task_id, ConsentScope.SEND_VISUAL_TO_GEMINI)
        return self._provider.propose_action(request)
