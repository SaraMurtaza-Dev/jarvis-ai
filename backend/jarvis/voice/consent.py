"""Separated voice consent enforcement wrapper for VoiceSessionProvider (M11 Phase 3).

Enforces both `ConsentScope.LOCAL_MICROPHONE_CAPTURE` and
`ConsentScope.SEND_AUDIO_TO_GEMINI` plus `EmergencyStopController` at the
transmission boundary before invoking any underlying voice provider.
"""

from __future__ import annotations

from collections.abc import Callable

from jarvis.safety.consent import ConsentManager, ConsentScope
from jarvis.voice.base import VoiceSessionProvider
from jarvis.voice.models import VoiceTurnRequest, VoiceTurnResult


class ConsentedVoiceProvider:
    """Wrapper around `VoiceSessionProvider` enforcing separated voice consents and stop checks."""

    def __init__(
        self,
        provider: VoiceSessionProvider,
        consent_manager: ConsentManager,
    ) -> None:
        if not isinstance(provider, VoiceSessionProvider):
            raise TypeError("provider must implement the VoiceSessionProvider protocol.")
        self._provider = provider
        self._consent = consent_manager

    @property
    def provider_name(self) -> str:
        return self._provider.provider_name

    @property
    def model_name(self) -> str:
        return self._provider.model_name

    def require_voice_consents(self, task_id: str) -> None:
        """Assert emergency stop is clear and both separated voice consents are active."""
        self._consent._emergency_stop.assert_not_triggered()
        self._consent.require_consent(task_id, ConsentScope.LOCAL_MICROPHONE_CAPTURE)
        self._consent.require_consent(task_id, ConsentScope.SEND_AUDIO_TO_GEMINI)

    def process_turn(
        self,
        request: VoiceTurnRequest,
        *,
        is_cancelled: Callable[[], bool],
    ) -> VoiceTurnResult:
        """Invoke the underlying voice provider only when both voice consents and stop checks pass."""
        self.require_voice_consents(request.task_id)
        mic_gen = self._consent.get_grant_generation(
            request.task_id, ConsentScope.LOCAL_MICROPHONE_CAPTURE
        )
        upload_gen = self._consent.get_grant_generation(
            request.task_id, ConsentScope.SEND_AUDIO_TO_GEMINI
        )
        if mic_gen is None or upload_gen is None:
            self.require_voice_consents(request.task_id)

        def _combined_cancelled() -> bool:
            if is_cancelled():
                return True
            if self._consent._emergency_stop.is_triggered:
                return True
            if mic_gen is None or not self._consent.is_grant_generation_active(
                request.task_id, ConsentScope.LOCAL_MICROPHONE_CAPTURE, mic_gen
            ):
                return True
            if upload_gen is None or not self._consent.is_grant_generation_active(
                request.task_id, ConsentScope.SEND_AUDIO_TO_GEMINI, upload_gen
            ):
                return True
            return False

        return self._provider.process_turn(request, is_cancelled=_combined_cancelled)
