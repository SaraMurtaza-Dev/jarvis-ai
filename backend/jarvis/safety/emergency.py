"""Thread-safe, latched emergency stop controller (Milestone 4).

Once triggered, an `EmergencyStopController` remains permanently latched for its
`session_id`—it cannot be reset or unlatched in-place. Resuming work requires
creating a new explicitly authorized session via `start_new_session(...)`.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime


def _utc_now() -> datetime:
    return datetime.now(UTC)


_SESSION_REGISTRY_LOCK = threading.Lock()
_ISSUED_SESSION_IDS: set[str] = set()


class EmergencyStopController:
    """Session-scoped, permanently latchable emergency stop mechanism."""

    def __init__(
        self,
        *,
        session_id: str | None = None,
        authorized_by: str = "user",
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        cleaned_auth = authorized_by.strip()
        if not cleaned_auth:
            raise ValueError("authorized_by must not be blank.")
        cleaned_session = (
            session_id.strip() if session_id is not None else f"sess-{uuid.uuid4().hex[:12]}"
        )
        if not cleaned_session:
            raise ValueError("session_id must not be blank.")

        self._session_id = cleaned_session
        self._authorized_by = cleaned_auth
        self._clock = clock
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._reason: str | None = None
        self._triggered_at: datetime | None = None
        with _SESSION_REGISTRY_LOCK:
            _ISSUED_SESSION_IDS.add(cleaned_session)

    @property
    def session_id(self) -> str:
        """Unique identifier for the authorized session bound to this controller."""
        return self._session_id

    @property
    def authorized_by(self) -> str:
        """Principal who explicitly authorized this session."""
        return self._authorized_by

    @property
    def is_triggered(self) -> bool:
        """Return True if emergency stop has been latched for this session."""
        return self._event.is_set()

    @property
    def reason(self) -> str | None:
        """Reason recorded when emergency stop was triggered, if any."""
        with self._lock:
            return self._reason

    @property
    def triggered_at(self) -> datetime | None:
        """UTC timestamp when emergency stop was latched, if triggered."""
        with self._lock:
            return self._triggered_at

    def trigger(self, reason: str = "Emergency stop triggered by user.") -> None:
        """Latch emergency stop permanently for this session (idempotent)."""
        with self._lock:
            if not self._event.is_set():
                self._reason = reason.strip() or "Emergency stop triggered."
                self._triggered_at = self._clock()
                self._event.set()

    def wait_until_triggered(self, timeout: float | None = None) -> bool:
        """Block up to `timeout` seconds until emergency stop is latched."""
        return self._event.wait(timeout=timeout)

    def assert_not_triggered(self) -> None:
        """Raise `PermissionError` if emergency stop is latched."""
        if self.is_triggered:
            raise PermissionError(
                f"Emergency stop is latched for session '{self._session_id}': {self.reason}"
            )

    @classmethod
    def start_new_session(
        cls,
        *,
        authorized_by: str,
        explicit_authorization: bool = False,
        session_id: str | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> EmergencyStopController:
        """Create a fresh, unlatched controller only when explicitly authorized and session_id is unused."""
        if not explicit_authorization:
            raise PermissionError(
                "Starting a new session after emergency stop requires explicit_authorization=True."
            )
        if session_id is not None:
            cleaned = session_id.strip()
            with _SESSION_REGISTRY_LOCK:
                if cleaned in _ISSUED_SESSION_IDS:
                    raise ValueError(
                        f"session_id '{cleaned}' has already been used; "
                        "session-ID reuse is prohibited."
                    )
        return cls(session_id=session_id, authorized_by=authorized_by, clock=clock)
