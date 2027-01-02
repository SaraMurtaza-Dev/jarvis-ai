"""Safe, Pydantic-validated configuration loader for JARVIS AI (Milestone 1)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

EnvironmentName = Literal["development", "testing", "production"]
LogLevelName = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class JarvisSettings(BaseSettings):
    """Validated runtime settings loaded from environment variables or `.env`.

    Secrets use `SecretStr` and are redacted in diagnostic summaries so API keys
    are never exposed in logs or string representations.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="forbid",
        frozen=True,
        case_sensitive=False,
    )

    jarvis_env: EnvironmentName = "development"
    jarvis_log_level: LogLevelName = "INFO"

    # Optional in M1 because live Gemini calls are deferred to M2.
    gemini_api_key: SecretStr | None = None
    jarvis_gemini_model: str = Field(default="gemini-3.5-flash-lite", min_length=1)

    # ADR-005: Only Level 1 (per-action approval) is permitted in Milestone 1.
    jarvis_autonomy_level: int = Field(default=1, ge=1, le=1)

    jarvis_allowed_apps: Annotated[tuple[str, ...], NoDecode] = (
        "Finder",
        "Notes",
        "TextEdit",
        "Calculator",
    )

    jarvis_max_steps: int = Field(default=10, ge=1, le=100)
    jarvis_step_timeout_seconds: int = Field(default=30, ge=1, le=300)
    jarvis_task_timeout_seconds: int = Field(default=300, ge=1, le=3600)
    jarvis_approval_timeout_seconds: int = Field(default=60, ge=5, le=600)
    jarvis_max_actions_per_minute: int = Field(default=20, ge=1, le=120)

    jarvis_sqlite_db_path: Path = Path("data/jarvis.db")
    jarvis_audit_retention_days: int = Field(default=30, ge=1, le=365)
    jarvis_screenshot_dir: Path = Path("data/screenshots")
    jarvis_screenshot_retention_seconds: int = Field(default=300, ge=0, le=86400)

    jarvis_api_host: str = "127.0.0.1"
    jarvis_api_port: int = Field(default=8765, ge=1024, le=65535)
    jarvis_api_token: SecretStr | None = None

    jarvis_voice_live_enabled: bool = False
    jarvis_voice_live_model: str = Field(
        default="gemini-2.5-flash-native-audio-preview-12-2025",
        min_length=1,
    )
    jarvis_voice_max_turns_per_session: int = Field(default=20, ge=1, le=100)
    jarvis_voice_max_audio_bytes_per_session: int = Field(
        default=10_000_000,
        ge=65_536,
        le=50_000_000,
    )
    jarvis_voice_connect_timeout_seconds: int = Field(default=10, ge=1, le=30)

    @field_validator("jarvis_log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("jarvis_env", mode="before")
    @classmethod
    def _normalize_env(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("gemini_api_key", "jarvis_api_token", mode="before")
    @classmethod
    def _empty_key_to_none(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("jarvis_api_host")
    @classmethod
    def _validate_loopback_api_host(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if cleaned not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError(
                "jarvis_api_host must be a loopback address ('127.0.0.1', 'localhost', or '::1')."
            )
        return cleaned

    @field_validator("jarvis_gemini_model", "jarvis_voice_live_model")
    @classmethod
    def _validate_model_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Model name must not be blank.")
        return cleaned

    @field_validator("jarvis_allowed_apps", mode="before")
    @classmethod
    def _parse_allowed_apps(cls, value: Any) -> tuple[str, ...]:
        if isinstance(value, str):
            items = [part.strip() for part in value.split(",") if part.strip()]
        elif isinstance(value, (list, tuple, set)):
            items = [str(part).strip() for part in value if str(part).strip()]
        else:
            raise ValueError("jarvis_allowed_apps must be a comma-separated string or sequence.")
        if not items:
            raise ValueError("jarvis_allowed_apps must contain at least one application.")
        # Preserve order while deduplicating.
        return tuple(dict.fromkeys(items))

    @field_validator("jarvis_sqlite_db_path", "jarvis_screenshot_dir")
    @classmethod
    def _validate_safe_local_path(cls, value: Path) -> Path:
        if not str(value).strip():
            raise ValueError("Configured storage path must not be empty.")
        if ".." in value.parts:
            raise ValueError("Parent directory traversal ('..') is not allowed in local paths.")
        return value

    def has_gemini_api_key(self) -> bool:
        """Return True when a non-empty Gemini API key is configured."""
        return self.gemini_api_key is not None and bool(
            self.gemini_api_key.get_secret_value().strip()
        )

    def has_api_token(self) -> bool:
        """Return True when a non-empty local API token is configured."""
        return self.jarvis_api_token is not None and bool(
            self.jarvis_api_token.get_secret_value().strip()
        )

    def redacted_summary(self) -> dict[str, Any]:
        """Return a log-safe dictionary representation with secrets masked."""
        return {
            "jarvis_env": self.jarvis_env,
            "jarvis_log_level": self.jarvis_log_level,
            "gemini_api_key": "[REDACTED]" if self.has_gemini_api_key() else None,
            "jarvis_gemini_model": self.jarvis_gemini_model,
            "jarvis_autonomy_level": self.jarvis_autonomy_level,
            "jarvis_allowed_apps": list(self.jarvis_allowed_apps),
            "jarvis_max_steps": self.jarvis_max_steps,
            "jarvis_step_timeout_seconds": self.jarvis_step_timeout_seconds,
            "jarvis_task_timeout_seconds": self.jarvis_task_timeout_seconds,
            "jarvis_approval_timeout_seconds": self.jarvis_approval_timeout_seconds,
            "jarvis_max_actions_per_minute": self.jarvis_max_actions_per_minute,
            "jarvis_sqlite_db_path": str(self.jarvis_sqlite_db_path),
            "jarvis_audit_retention_days": self.jarvis_audit_retention_days,
            "jarvis_screenshot_dir": str(self.jarvis_screenshot_dir),
            "jarvis_screenshot_retention_seconds": self.jarvis_screenshot_retention_seconds,
            "jarvis_api_host": self.jarvis_api_host,
            "jarvis_api_port": self.jarvis_api_port,
            "jarvis_api_token": "[REDACTED]" if self.has_api_token() else None,
            "jarvis_voice_live_enabled": self.jarvis_voice_live_enabled,
            "jarvis_voice_live_model": self.jarvis_voice_live_model,
            "jarvis_voice_max_turns_per_session": self.jarvis_voice_max_turns_per_session,
            "jarvis_voice_max_audio_bytes_per_session": self.jarvis_voice_max_audio_bytes_per_session,
            "jarvis_voice_connect_timeout_seconds": self.jarvis_voice_connect_timeout_seconds,
        }


def load_settings(env_file: str | Path | None = ".env", **overrides: Any) -> JarvisSettings:
    """Load and validate `JarvisSettings`, optionally targeting a specific `.env` path."""
    if env_file is None:
        return JarvisSettings(_env_file=None, **overrides)
    return JarvisSettings(_env_file=env_file, **overrides)
