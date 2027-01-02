"""Concrete Gemini Live voice provider adapter and cumulative quota tracker (M11 Phase 5A).

Implements `VoiceSessionProvider` behind the official `google-genai 1.75.0` Live API
(`client.aio.live.connect`, `AsyncSession.send_realtime_input`, `AsyncSession.receive`,
`AsyncSession.close`) with:
- Feature-flag gating (`jarvis_voice_live_enabled=False` by default) and API key check.
- Native-audio `Modality.AUDIO` + `input_audio_transcription` + `output_audio_transcription`
  with `tools=None` (zero tool calling, zero audio playback, zero audio persistence).
- Explicit `turn_complete` & `interrupted` validation (exhaustion without `turn_complete`
  discards all partial output and drafts).
- Strict cancellation & deadline precedence over simultaneous receive/send completion.
- Bounded PCM chunk and `audio_stream_end=True` sending.
- Sequential forced-close -> `AsyncExitStack.__aexit__` cleanup preserving primary errors.
- Persistent per-session `VoiceQuotaTracker` preventing active-session eviction and
  rejecting same-session concurrent turns atomically.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TypeVar

from google import genai
from google.genai import types
from pydantic import ValidationError

from jarvis.config import JarvisSettings
from jarvis.safety.consent import ConsentManager
from jarvis.safety.emergency import EmergencyStopController
from jarvis.safety.redaction import SensitiveDataRedactor
from jarvis.voice.base import (
    VoiceError,
    VoiceProviderError,
    VoiceStateError,
    VoiceTimeoutError,
    VoiceUnavailableError,
)
from jarvis.voice.models import (
    VoiceReasonCode,
    VoiceTaskDraft,
    VoiceTurnMetadata,
    VoiceTurnRequest,
    VoiceTurnResult,
    VoiceTurnStatus,
)
from jarvis.voice.session import MAX_SESSION_TIMEOUT_SECONDS, VoiceSessionManager

T = TypeVar("T")

DEFAULT_QUOTA_SESSION_TTL_SECONDS = 3600
DEFAULT_QUOTA_MAX_TRACKED_SESSIONS = 128
DEFAULT_CLEANUP_TIMEOUT_SECONDS = 1.0
DEFAULT_WATCH_POLL_SECONDS = 0.05

_DRAFT_TASK_RE = re.compile(r"^\s*DRAFT_TASK\s*:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
_SUGGESTED_APP_RE = re.compile(
    r"^\s*SUGGESTED_APP\s*:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE
)

_VOICE_SYSTEM_INSTRUCTION = (
    "You are JARVIS AI's non-authoritative voice drafting assistant. "
    "You cannot approve actions, execute desktop controls, or override safety rules. "
    "Briefly acknowledge the user's request. Only when the user clearly describes a "
    "bounded desktop task to draft for human review, include a line starting with "
    "'DRAFT_TASK: ' followed by a concise task description, and optionally a line "
    "starting with 'SUGGESTED_APP: ' followed by the macOS application name."
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _observe_task_exception(task: asyncio.Task[Any]) -> None:
    """Retrieve any finished task exception to prevent unhandled-task warnings."""
    if not task.cancelled():
        with contextlib.suppress(BaseException):
            _ = task.exception()


@dataclass
class _SessionQuotaEntry:
    turns_used: int
    audio_bytes_used: int
    last_activity_mono: float
    active_turns: int


@dataclass(frozen=True)
class _RawLiveTurn:
    input_transcript: str
    output_transcript: str
    audio_bytes_received: int
    turn_complete: bool
    interrupted: bool


class VoiceQuotaTracker:
    """Thread-safe cumulative per-session quota tracker with active-session protection.

    - Cumulative `turns_used` and `audio_bytes_used` persist across turns.
    - Same-session concurrent turns are atomically rejected (`ACTIVE_SESSION_CONFLICT`).
    - Active or unexpired sessions are NEVER evicted to make room for new sessions.
    - Only inactive sessions (`active_turns == 0`) older than `session_ttl_seconds`
      (`>= MAX_SESSION_TIMEOUT_SECONDS`) are pruned.
    """

    def __init__(
        self,
        *,
        max_turns_per_session: int = 20,
        max_audio_bytes_per_session: int = 10_000_000,
        max_tracked_sessions: int = DEFAULT_QUOTA_MAX_TRACKED_SESSIONS,
        session_ttl_seconds: int = DEFAULT_QUOTA_SESSION_TTL_SECONDS,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if type(max_turns_per_session) is not int or max_turns_per_session < 1:
            raise ValueError("max_turns_per_session must be an integer >= 1.")
        if type(max_audio_bytes_per_session) is not int or max_audio_bytes_per_session < 1:
            raise ValueError("max_audio_bytes_per_session must be an integer >= 1.")
        if type(max_tracked_sessions) is not int or max_tracked_sessions < 1:
            raise ValueError("max_tracked_sessions must be an integer >= 1.")
        if (
            type(session_ttl_seconds) is not int
            or session_ttl_seconds < MAX_SESSION_TIMEOUT_SECONDS
        ):
            raise ValueError(
                f"session_ttl_seconds must be an integer >= {MAX_SESSION_TIMEOUT_SECONDS}."
            )

        self._max_turns = max_turns_per_session
        self._max_audio_bytes = max_audio_bytes_per_session
        self._max_tracked_sessions = max_tracked_sessions
        self._session_ttl_seconds = session_ttl_seconds
        self._monotonic = monotonic_clock
        self._lock = threading.Lock()
        self._sessions: OrderedDict[str, _SessionQuotaEntry] = OrderedDict()

    def _prune_expired_locked(self, now: float) -> None:
        expired_keys = [
            sid
            for sid, entry in self._sessions.items()
            if entry.active_turns == 0
            and (now - entry.last_activity_mono) >= self._session_ttl_seconds
        ]
        for sid in expired_keys:
            self._sessions.pop(sid, None)

    def try_consume(self, session_id: str, audio_bytes: int) -> None:
        """Atomically reserve one turn and `audio_bytes` for `session_id` or fail closed."""
        cleaned = session_id.strip()
        if not cleaned:
            raise ValueError("session_id must not be blank.")
        if type(audio_bytes) is not int or audio_bytes < 0:
            raise ValueError("audio_bytes must be a non-negative integer.")

        now = self._monotonic()
        with self._lock:
            self._prune_expired_locked(now)
            existing = self._sessions.get(cleaned)
            if existing is not None:
                if existing.active_turns > 0:
                    raise VoiceStateError(
                        f"A voice turn is already active for session '{cleaned}'.",
                        reason_code=VoiceReasonCode.ACTIVE_SESSION_CONFLICT,
                    )
                if existing.turns_used + 1 > self._max_turns:
                    raise VoiceUnavailableError(
                        f"Voice session turn quota ({self._max_turns}) exceeded.",
                        reason_code=VoiceReasonCode.PROVIDER_UNAVAILABLE,
                    )
                if existing.audio_bytes_used + audio_bytes > self._max_audio_bytes:
                    raise VoiceUnavailableError(
                        f"Voice session audio byte quota ({self._max_audio_bytes}) exceeded.",
                        reason_code=VoiceReasonCode.PROVIDER_UNAVAILABLE,
                    )
                existing.turns_used += 1
                existing.audio_bytes_used += audio_bytes
                existing.active_turns = 1
                existing.last_activity_mono = now
                self._sessions.move_to_end(cleaned)
                return

            if len(self._sessions) >= self._max_tracked_sessions:
                raise VoiceUnavailableError(
                    "Voice quota tracker capacity exhausted with active/unexpired sessions.",
                    reason_code=VoiceReasonCode.PROVIDER_UNAVAILABLE,
                )
            if 1 > self._max_turns or audio_bytes > self._max_audio_bytes:
                raise VoiceUnavailableError(
                    "Voice turn exceeds configured per-session quota.",
                    reason_code=VoiceReasonCode.PROVIDER_UNAVAILABLE,
                )
            self._sessions[cleaned] = _SessionQuotaEntry(
                turns_used=1,
                audio_bytes_used=audio_bytes,
                last_activity_mono=now,
                active_turns=1,
            )

    def release_turn(self, session_id: str) -> None:
        """Mark the active turn for `session_id` finished while preserving cumulative totals."""
        cleaned = session_id.strip()
        now = self._monotonic()
        with self._lock:
            entry = self._sessions.get(cleaned)
            if entry is not None:
                entry.active_turns = max(0, entry.active_turns - 1)
                entry.last_activity_mono = now

    def get_usage(self, session_id: str) -> tuple[int, int, int] | None:
        """Return `(turns_used, audio_bytes_used, active_turns)` for diagnostics/tests."""
        with self._lock:
            entry = self._sessions.get(session_id.strip())
            if entry is None:
                return None
            return (entry.turns_used, entry.audio_bytes_used, entry.active_turns)


def parse_voice_task_draft(
    output_transcription: str,
    *,
    session_id: str,
    task_id: str,
    redactor: SensitiveDataRedactor,
    created_at: datetime,
) -> VoiceTaskDraft | None:
    """Extract and strictly validate a non-authoritative `VoiceTaskDraft` from untrusted text.

    Returns `None` fail-closed whenever `DRAFT_TASK:` is absent, blank, malformed,
    or fails `VoiceTaskDraft` Pydantic validation.
    """
    if not output_transcription or not output_transcription.strip():
        return None
    scrubbed = redactor.redact_text(output_transcription)
    draft_match = _DRAFT_TASK_RE.search(scrubbed)
    if draft_match is None:
        return None
    description = draft_match.group(1).strip()
    if not description:
        return None

    app_match = _SUGGESTED_APP_RE.search(scrubbed)
    suggested_app = app_match.group(1).strip() if app_match is not None else None
    if suggested_app == "":
        suggested_app = None

    try:
        return VoiceTaskDraft(
            draft_id=f"draft-{uuid.uuid4().hex[:12]}",
            session_id=session_id,
            task_id=task_id,
            redacted_task_description=description,
            suggested_app=suggested_app,
            requires_human_review=True,
            created_at=created_at,
        )
    except ValidationError:
        return None


class GeminiLiveVoiceProvider:
    """Concrete Gemini Live `VoiceSessionProvider` adapter using `google-genai 1.75.0`."""

    def __init__(
        self,
        *,
        settings: JarvisSettings,
        redactor: SensitiveDataRedactor | None = None,
        quota_tracker: VoiceQuotaTracker | None = None,
        session_factory: Callable[
            [str, types.LiveConnectConfig], AbstractAsyncContextManager[Any]
        ]
        | None = None,
        clock: Callable[[], datetime] = _utc_now,
        monotonic_clock: Callable[[], float] = time.monotonic,
        cleanup_timeout_seconds: float = DEFAULT_CLEANUP_TIMEOUT_SECONDS,
        watch_poll_seconds: float = DEFAULT_WATCH_POLL_SECONDS,
    ) -> None:
        if cleanup_timeout_seconds <= 0:
            raise ValueError("cleanup_timeout_seconds must be > 0.")
        if watch_poll_seconds <= 0:
            raise ValueError("watch_poll_seconds must be > 0.")

        self._settings = settings
        self._redactor = redactor or SensitiveDataRedactor.from_settings(settings)
        self._quota = quota_tracker or VoiceQuotaTracker(
            max_turns_per_session=settings.jarvis_voice_max_turns_per_session,
            max_audio_bytes_per_session=settings.jarvis_voice_max_audio_bytes_per_session,
            monotonic_clock=monotonic_clock,
        )
        self._session_factory = session_factory
        self._clock = clock
        self._monotonic = monotonic_clock
        self._cleanup_timeout_seconds = cleanup_timeout_seconds
        self._watch_poll_seconds = watch_poll_seconds

    @property
    def provider_name(self) -> str:
        return "gemini-live"

    @property
    def model_name(self) -> str:
        return self._settings.jarvis_voice_live_model

    @property
    def quota_tracker(self) -> VoiceQuotaTracker:
        return self._quota

    def _build_live_config(self) -> types.LiveConnectConfig:
        return types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            tools=None,
            system_instruction=types.Content(
                parts=[types.Part(text=_VOICE_SYSTEM_INSTRUCTION)]
            ),
        )

    def _open_live_context(
        self,
        model: str,
        config: types.LiveConnectConfig,
    ) -> AbstractAsyncContextManager[Any]:
        if self._session_factory is not None:
            return self._session_factory(model, config)
        api_key = self._settings.gemini_api_key
        if api_key is None or not api_key.get_secret_value().strip():
            raise VoiceUnavailableError(
                "GEMINI_API_KEY is required for Gemini Live voice.",
                reason_code=VoiceReasonCode.PROVIDER_UNAVAILABLE,
            )
        client = genai.Client(api_key=api_key.get_secret_value())
        return client.aio.live.connect(model=model, config=config)

    async def _watch_stop_or_deadline(
        self,
        is_cancelled: Callable[[], bool],
        deadline_mono: float,
    ) -> str:
        while True:
            if is_cancelled():
                return "cancelled"
            if self._monotonic() >= deadline_mono:
                return "timeout"
            await asyncio.sleep(self._watch_poll_seconds)

    async def _await_bounded_op(
        self,
        coro: Awaitable[T],
        *,
        force_close_once: Callable[[], Awaitable[None]],
        is_cancelled: Callable[[], bool],
        deadline_mono: float,
        op_name: str,
    ) -> T:
        if is_cancelled():
            if inspect.iscoroutine(coro):
                coro.close()
            raise VoiceProviderError(
                f"Voice turn cancelled before {op_name}.",
                reason_code=VoiceReasonCode.USER_CANCELLED,
            )
        if self._monotonic() >= deadline_mono:
            if inspect.iscoroutine(coro):
                coro.close()
            raise VoiceTimeoutError(
                f"Gemini Live turn exceeded deadline before {op_name}.",
                reason_code=VoiceReasonCode.TURN_TIMEOUT,
            )

        op_task: asyncio.Task[T] = asyncio.create_task(coro)  # type: ignore[arg-type]
        op_task.add_done_callback(_observe_task_exception)
        watch_task = asyncio.create_task(
            self._watch_stop_or_deadline(is_cancelled, deadline_mono)
        )
        watch_task.add_done_callback(_observe_task_exception)

        try:
            done, _ = await asyncio.wait(
                {op_task, watch_task},
                return_when=asyncio.FIRST_COMPLETED,
            )

            # Strictly prioritize cancellation & deadline, even on simultaneous completion.
            if is_cancelled():
                if not op_task.done():
                    op_task.cancel()
                    await force_close_once()
                    await asyncio.wait({op_task}, timeout=self._cleanup_timeout_seconds)
                raise VoiceProviderError(
                    f"Voice turn cancelled during {op_name}.",
                    reason_code=VoiceReasonCode.USER_CANCELLED,
                )

            if self._monotonic() >= deadline_mono or (
                watch_task in done and watch_task.result() == "timeout"
            ):
                if not op_task.done():
                    op_task.cancel()
                    await force_close_once()
                    await asyncio.wait({op_task}, timeout=self._cleanup_timeout_seconds)
                raise VoiceTimeoutError(
                    f"Gemini Live turn exceeded deadline during {op_name}.",
                    reason_code=VoiceReasonCode.TURN_TIMEOUT,
                )

            if watch_task in done:
                if not op_task.done():
                    op_task.cancel()
                    await force_close_once()
                    await asyncio.wait({op_task}, timeout=self._cleanup_timeout_seconds)
                raise VoiceProviderError(
                    f"Voice turn cancelled during {op_name}.",
                    reason_code=VoiceReasonCode.USER_CANCELLED,
                )

            watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watch_task
            return op_task.result()
        finally:
            if not watch_task.done():
                watch_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await watch_task
            if not op_task.done():
                op_task.cancel()
                await asyncio.wait({op_task}, timeout=self._cleanup_timeout_seconds)

    async def _run_turn(
        self,
        request: VoiceTurnRequest,
        *,
        is_cancelled: Callable[[], bool],
        started_at: datetime,
        t0: float,
    ) -> VoiceTurnResult:
        deadline_mono = t0 + float(request.max_turn_seconds)
        connect_deadline = min(
            deadline_mono,
            t0 + float(self._settings.jarvis_voice_connect_timeout_seconds),
        )
        config = self._build_live_config()
        live_ctx = self._open_live_context(self.model_name, config)

        stack = contextlib.AsyncExitStack()
        session: Any = None
        close_task: asyncio.Task[None] | None = None
        primary_exc: BaseException | None = None
        exc_info: tuple[Any, Any, Any] = (None, None, None)

        async def _force_close_once() -> None:
            nonlocal close_task
            if session is None:
                return
            if close_task is None:
                close_task = asyncio.create_task(session.close())
                close_task.add_done_callback(_observe_task_exception)
            if not close_task.done():
                _, pending = await asyncio.wait(
                    {close_task},
                    timeout=self._cleanup_timeout_seconds,
                )
                if close_task in pending:
                    close_task.cancel()

        try:
            # 1. Bounded connection entry handling partial handshake & same-tick yield race.
            enter_task = asyncio.create_task(stack.enter_async_context(live_ctx))
            enter_task.add_done_callback(_observe_task_exception)
            enter_watch = asyncio.create_task(
                self._watch_stop_or_deadline(is_cancelled, connect_deadline)
            )
            enter_watch.add_done_callback(_observe_task_exception)
            try:
                done, _ = await asyncio.wait(
                    {enter_task, enter_watch},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if is_cancelled():
                    if not enter_task.done():
                        enter_task.cancel()
                        await asyncio.wait(
                            {enter_task}, timeout=self._cleanup_timeout_seconds
                        )
                    raise VoiceProviderError(
                        "Voice turn cancelled during Gemini Live connection.",
                        reason_code=VoiceReasonCode.USER_CANCELLED,
                    )
                if self._monotonic() >= connect_deadline or (
                    enter_watch in done and enter_watch.result() == "timeout"
                ):
                    if not enter_task.done():
                        enter_task.cancel()
                        await asyncio.wait(
                            {enter_task}, timeout=self._cleanup_timeout_seconds
                        )
                    raise VoiceTimeoutError(
                        "Gemini Live connection timed out.",
                        reason_code=VoiceReasonCode.TURN_TIMEOUT,
                    )
                if enter_watch in done:
                    if not enter_task.done():
                        enter_task.cancel()
                        await asyncio.wait(
                            {enter_task}, timeout=self._cleanup_timeout_seconds
                        )
                    raise VoiceProviderError(
                        "Voice turn cancelled during Gemini Live connection.",
                        reason_code=VoiceReasonCode.USER_CANCELLED,
                    )
                session = enter_task.result()
            finally:
                if not enter_watch.done():
                    enter_watch.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await enter_watch

            # 2. Bounded PCM chunk streaming + end-of-audio marker.
            for idx, chunk in enumerate(request.audio_chunks):
                await self._await_bounded_op(
                    session.send_realtime_input(
                        audio=types.Blob(
                            data=chunk.pcm_bytes,
                            mime_type=f"audio/pcm;rate={chunk.audio_format.sample_rate_hz}",
                        )
                    ),
                    force_close_once=_force_close_once,
                    is_cancelled=is_cancelled,
                    deadline_mono=deadline_mono,
                    op_name=f"audio chunk {idx}",
                )

            await self._await_bounded_op(
                session.send_realtime_input(audio_stream_end=True),
                force_close_once=_force_close_once,
                is_cancelled=is_cancelled,
                deadline_mono=deadline_mono,
                op_name="audio_stream_end",
            )

            # 3. Single bounded receive_task iterating public session.receive().
            async def _consume_turn() -> _RawLiveTurn:
                in_parts: list[str] = []
                out_parts: list[str] = []
                audio_rx = 0
                turn_complete_observed = False
                interrupted_observed = False

                async for msg in session.receive():
                    sc = getattr(msg, "server_content", None)
                    if sc is None:
                        continue
                    in_tr = getattr(sc, "input_transcription", None)
                    if in_tr is not None and getattr(in_tr, "text", None):
                        in_parts.append(in_tr.text)
                    out_tr = getattr(sc, "output_transcription", None)
                    if out_tr is not None and getattr(out_tr, "text", None):
                        out_parts.append(out_tr.text)
                    model_turn = getattr(sc, "model_turn", None)
                    parts = getattr(model_turn, "parts", None) if model_turn is not None else None
                    if parts:
                        for part in parts:
                            inline = getattr(part, "inline_data", None)
                            data = getattr(inline, "data", None) if inline is not None else None
                            if data:
                                # Count received audio bytes for telemetry and immediately discard.
                                audio_rx += len(data)
                    if getattr(sc, "interrupted", False):
                        interrupted_observed = True
                    if getattr(sc, "turn_complete", False):
                        turn_complete_observed = True
                        break

                return _RawLiveTurn(
                    input_transcript="".join(in_parts),
                    output_transcript="".join(out_parts),
                    audio_bytes_received=audio_rx,
                    turn_complete=turn_complete_observed,
                    interrupted=interrupted_observed,
                )

            raw_turn = await self._await_bounded_op(
                _consume_turn(),
                force_close_once=_force_close_once,
                is_cancelled=is_cancelled,
                deadline_mono=deadline_mono,
                op_name="receive",
            )

            # 4. Strict completion, interruption, cancellation, and deadline checks.
            if is_cancelled():
                raise VoiceProviderError(
                    "Voice turn cancelled before response acceptance.",
                    reason_code=VoiceReasonCode.USER_CANCELLED,
                )
            if self._monotonic() >= deadline_mono:
                raise VoiceTimeoutError(
                    "Gemini Live turn exceeded deadline before response acceptance.",
                    reason_code=VoiceReasonCode.TURN_TIMEOUT,
                )
            if raw_turn.interrupted or not raw_turn.turn_complete:
                raise VoiceProviderError(
                    "Gemini Live turn ended without turn_complete confirmation.",
                    reason_code=VoiceReasonCode.PROVIDER_ERROR,
                )

            finished_at = self._clock()
            latency_ms = max(0.0, (self._monotonic() - t0) * 1000.0)
            redacted_in = self._redactor.redact_text(raw_turn.input_transcript)
            redacted_out = self._redactor.redact_text(raw_turn.output_transcript)
            draft = parse_voice_task_draft(
                raw_turn.output_transcript,
                session_id=request.session_id,
                task_id=request.task_id,
                redactor=self._redactor,
                created_at=finished_at,
            )

            metadata = VoiceTurnMetadata(
                turn_id=request.turn_id,
                session_id=request.session_id,
                task_id=request.task_id,
                status=VoiceTurnStatus.COMPLETED,
                reason_code=VoiceReasonCode.TURN_COMPLETED,
                provider_name=self.provider_name,
                model_name=self.model_name,
                audio_bytes_sent=request.total_audio_bytes,
                audio_bytes_received=raw_turn.audio_bytes_received,
                duration_ms=request.audio_duration_seconds * 1000.0,
                latency_ms=latency_ms,
                draft_created=draft is not None,
                error_message=None,
                started_at=started_at,
                finished_at=finished_at,
            )
            result = VoiceTurnResult(
                metadata=metadata,
                redacted_user_transcript=redacted_in,
                redacted_assistant_reply=redacted_out,
                task_draft=draft,
            )
        except BaseException as exc:  # noqa: BLE001
            primary_exc = exc
            exc_info = (type(exc), exc, exc.__traceback__)
            raise
        finally:
            # Sequential cleanup: NEVER run stack.__aexit__ concurrently with close_task.
            if close_task is not None and not close_task.done():
                close_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, BaseException):
                    await close_task
            try:
                await stack.__aexit__(*exc_info)
            except BaseException as exit_exc:  # noqa: BLE001
                if primary_exc is None:
                    scrubbed_exit = self._redactor.redact_text(
                        f"Gemini Live session cleanup failed: {exit_exc}"
                    )
                    raise VoiceProviderError(
                        scrubbed_exit,
                        reason_code=VoiceReasonCode.PROVIDER_ERROR,
                    ) from None

        return result

    def process_turn(
        self,
        request: VoiceTurnRequest,
        *,
        is_cancelled: Callable[[], bool],
    ) -> VoiceTurnResult:
        """Process a single bounded voice turn through Gemini Live (fail-closed)."""
        if not self._settings.jarvis_voice_live_enabled:
            raise VoiceUnavailableError(
                "Gemini Live voice provider is disabled (JARVIS_VOICE_LIVE_ENABLED=false).",
                reason_code=VoiceReasonCode.PROVIDER_UNAVAILABLE,
            )
        if self._session_factory is None and not self._settings.has_gemini_api_key():
            raise VoiceUnavailableError(
                "GEMINI_API_KEY is not configured for Gemini Live voice.",
                reason_code=VoiceReasonCode.PROVIDER_UNAVAILABLE,
            )
        if is_cancelled():
            raise VoiceProviderError(
                "Voice turn cancelled before starting.",
                reason_code=VoiceReasonCode.USER_CANCELLED,
            )

        self._quota.try_consume(request.session_id, request.total_audio_bytes)
        started_at = self._clock()
        t0 = self._monotonic()
        detached_error: VoiceError | None = None

        try:
            return asyncio.run(
                self._run_turn(
                    request,
                    is_cancelled=is_cancelled,
                    started_at=started_at,
                    t0=t0,
                )
            )
        except VoiceError as exc:
            detached_error = type(exc)(
                self._redactor.redact_text(str(exc)),
                reason_code=exc.reason_code,
            )
        except BaseException as exc:  # noqa: BLE001
            detached_error = VoiceProviderError(
                self._redactor.redact_text(f"Gemini Live provider error: {exc}"),
                reason_code=VoiceReasonCode.PROVIDER_ERROR,
            )
        finally:
            self._quota.release_turn(request.session_id)

        assert detached_error is not None
        raise detached_error


def _build_gemini_live_voice_manager(
    *,
    settings: JarvisSettings,
    redactor: SensitiveDataRedactor | None = None,
    emergency_stop: EmergencyStopController | None = None,
    consent_manager: ConsentManager | None = None,
    quota_tracker: VoiceQuotaTracker | None = None,
    session_factory: Callable[
        [str, types.LiveConnectConfig], AbstractAsyncContextManager[Any]
    ]
    | None = None,
    clock: Callable[[], datetime] = _utc_now,
    monotonic_clock: Callable[[], float] = time.monotonic,
    cleanup_timeout_seconds: float = DEFAULT_CLEANUP_TIMEOUT_SECONDS,
    watch_poll_seconds: float = DEFAULT_WATCH_POLL_SECONDS,
) -> VoiceSessionManager:
    """Internal fail-closed factory wiring `GeminiLiveVoiceProvider` into `VoiceSessionManager`."""
    if not settings.jarvis_voice_live_enabled:
        raise VoiceUnavailableError(
            "Gemini Live voice provider is disabled (JARVIS_VOICE_LIVE_ENABLED=false).",
            reason_code=VoiceReasonCode.PROVIDER_UNAVAILABLE,
        )
    if session_factory is None and not settings.has_gemini_api_key():
        raise VoiceUnavailableError(
            "GEMINI_API_KEY is required when JARVIS_VOICE_LIVE_ENABLED=true.",
            reason_code=VoiceReasonCode.PROVIDER_UNAVAILABLE,
        )

    resolved_redactor = redactor or SensitiveDataRedactor.from_settings(settings)
    resolved_stop = emergency_stop or EmergencyStopController(clock=clock)
    resolved_consent = consent_manager or ConsentManager(resolved_stop, clock=clock)
    provider = GeminiLiveVoiceProvider(
        settings=settings,
        redactor=resolved_redactor,
        quota_tracker=quota_tracker,
        session_factory=session_factory,
        clock=clock,
        monotonic_clock=monotonic_clock,
        cleanup_timeout_seconds=cleanup_timeout_seconds,
        watch_poll_seconds=watch_poll_seconds,
    )
    return VoiceSessionManager(
        provider=provider,
        consent_manager=resolved_consent,
        emergency_stop=resolved_stop,
        redactor=resolved_redactor,
        clock=clock,
        monotonic_clock=monotonic_clock,
    )
