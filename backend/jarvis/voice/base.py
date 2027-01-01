"""Provider-neutral VoiceSessionProvider protocol and typed voice errors (M11 Phase 3)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, runtime_checkable

from jarvis.voice.models import VoiceReasonCode, VoiceTurnRequest, VoiceTurnResult


class VoiceError(Exception):
    """Base error for bounded voice sessions (messages are always redacted)."""

    def __init__(
        self,
        message: str,
        *,
        reason_code: VoiceReasonCode = VoiceReasonCode.PROVIDER_ERROR,
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code


class VoiceStateError(VoiceError):
    """Raised on invalid voice session state transitions or active session conflicts."""

    def __init__(
        self,
        message: str,
        *,
        reason_code: VoiceReasonCode = VoiceReasonCode.INVALID_STATE_TRANSITION,
    ) -> None:
        super().__init__(message, reason_code=reason_code)


class VoiceTimeoutError(VoiceError):
    """Raised when a voice turn or voice session exceeds its monotonic deadline."""

    def __init__(
        self,
        message: str,
        *,
        reason_code: VoiceReasonCode = VoiceReasonCode.TURN_TIMEOUT,
    ) -> None:
        super().__init__(message, reason_code=reason_code)


class VoiceProviderError(VoiceError):
    """Raised when the underlying voice provider fails during turn processing."""

    def __init__(
        self,
        message: str,
        *,
        reason_code: VoiceReasonCode = VoiceReasonCode.PROVIDER_ERROR,
    ) -> None:
        super().__init__(message, reason_code=reason_code)


class VoiceUnavailableError(VoiceError):
    """Raised when no voice provider is available or the worker slot is saturated."""

    def __init__(
        self,
        message: str,
        *,
        reason_code: VoiceReasonCode = VoiceReasonCode.PROVIDER_UNAVAILABLE,
    ) -> None:
        super().__init__(message, reason_code=reason_code)


@runtime_checkable
class VoiceSessionProvider(Protocol):
    """Provider-neutral contract for processing a single bounded voice turn."""

    @property
    def provider_name(self) -> str: ...

    @property
    def model_name(self) -> str: ...

    def process_turn(
        self,
        request: VoiceTurnRequest,
        *,
        is_cancelled: Callable[[], bool],
    ) -> VoiceTurnResult: ...
