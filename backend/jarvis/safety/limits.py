"""Step, task wall-clock time, and sliding-window rate limiters (Milestone 4)."""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel, ConfigDict

from jarvis.config import JarvisSettings


def _utc_now() -> datetime:
    return datetime.now(UTC)


class LimitCheckResult(BaseModel):
    """Immutable outcome of a step, task-time, or rate limit check."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed: bool
    limit_type: str | None = None
    reason: str = ""


class ExecutionLimiter:
    """Thread-safe limiter enforcing step budgets, task wall-clock timeouts, and action rates."""

    def __init__(
        self,
        *,
        max_steps: int,
        task_timeout_seconds: int,
        max_actions_per_minute: int,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if max_steps < 1:
            raise ValueError("max_steps must be >= 1.")
        if task_timeout_seconds < 1:
            raise ValueError("task_timeout_seconds must be >= 1.")
        if max_actions_per_minute < 1:
            raise ValueError("max_actions_per_minute must be >= 1.")

        self._max_steps = max_steps
        self._task_timeout_seconds = task_timeout_seconds
        self._max_actions_per_minute = max_actions_per_minute
        self._clock = clock
        self._lock = threading.Lock()
        self._started_at: datetime = clock()
        self._steps_used: int = 0
        self._action_timestamps: deque[datetime] = deque()

    @classmethod
    def from_settings(
        cls,
        settings: JarvisSettings,
        *,
        clock: Callable[[], datetime] = _utc_now,
    ) -> ExecutionLimiter:
        """Instantiate an `ExecutionLimiter` configured from `JarvisSettings`."""
        return cls(
            max_steps=settings.jarvis_max_steps,
            task_timeout_seconds=settings.jarvis_task_timeout_seconds,
            max_actions_per_minute=settings.jarvis_max_actions_per_minute,
            clock=clock,
        )

    @property
    def steps_used(self) -> int:
        with self._lock:
            return self._steps_used

    def _prune_window_locked(self, now: datetime) -> None:
        cutoff = now - timedelta(seconds=60)
        while self._action_timestamps and self._action_timestamps[0] <= cutoff:
            self._action_timestamps.popleft()

    def check_limits(self, *, now: datetime | None = None) -> LimitCheckResult:
        """Check whether another step/action is permitted under step, time, and rate limits."""
        current = now or self._clock()
        with self._lock:
            elapsed = (current - self._started_at).total_seconds()
            if elapsed >= self._task_timeout_seconds:
                return LimitCheckResult(
                    allowed=False,
                    limit_type="task_timeout",
                    reason=(
                        f"Task wall-clock timeout ({self._task_timeout_seconds}s) exceeded "
                        f"(elapsed={elapsed:.1f}s)."
                    ),
                )

            if self._steps_used >= self._max_steps:
                return LimitCheckResult(
                    allowed=False,
                    limit_type="step_limit",
                    reason=f"Maximum step budget ({self._max_steps}) reached.",
                )

            self._prune_window_locked(current)
            if len(self._action_timestamps) >= self._max_actions_per_minute:
                return LimitCheckResult(
                    allowed=False,
                    limit_type="rate_limit",
                    reason=(
                        f"Action rate limit ({self._max_actions_per_minute}/min) reached."
                    ),
                )

            return LimitCheckResult(allowed=True)

    def record_step(self) -> int:
        """Increment step counter and return the updated step count."""
        with self._lock:
            self._steps_used += 1
            return self._steps_used

    def record_action(self, *, now: datetime | None = None) -> None:
        """Record an executed action timestamp inside the sliding 60-second rate window."""
        current = now or self._clock()
        with self._lock:
            self._prune_window_locked(current)
            self._action_timestamps.append(current)
