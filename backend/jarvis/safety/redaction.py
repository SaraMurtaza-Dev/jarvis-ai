"""Deterministic sensitive-data redaction for prompts, audit logs, and errors (Milestone 4)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from jarvis.config import JarvisSettings
from jarvis.schemas import FORBIDDEN_PARAMETER_SUBSTRINGS

REDACTED_PLACEHOLDER = "[REDACTED]"

_SENSITIVE_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Google / Gemini API keys (AIza... and AQ....)
    re.compile(r"\bAIza[0-9A-Za-z\-_]{16,}\b"),
    re.compile(r"\bAQ\.[0-9A-Za-z\-_]{20,}\b"),
    # Common bearer / token / key prefixes
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    # Key=value inline credential assignments
    re.compile(
        r"(?i)\b(password|passcode|secret|api[_-]?key|token|credential|pin)\s*[:=]\s*[^\s,;\"']+"
    ),
    # US SSN pattern
    re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    # Payment card-like 13-19 digit runs (allowing spaces or hyphens)
    re.compile(r"\b(?:\d[ -]?){13,19}\b"),
)


class SensitiveDataRedactor:
    """Scrubs registered secrets and common credential/PII patterns from text and mappings."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        self._secrets: list[str] = [s for s in secrets if isinstance(s, str) and s.strip()]

    @classmethod
    def from_settings(
        cls,
        settings: JarvisSettings,
        *,
        extra_secrets: Iterable[str] = (),
    ) -> SensitiveDataRedactor:
        """Build a redactor pre-populated with any secret configured in `JarvisSettings`."""
        secrets = list(extra_secrets)
        if settings.has_gemini_api_key() and settings.gemini_api_key is not None:
            secrets.append(settings.gemini_api_key.get_secret_value())
        return cls(secrets=secrets)

    def register_secret(self, secret: str) -> None:
        """Register an additional literal secret string to redact."""
        if secret and secret.strip() and secret not in self._secrets:
            self._secrets.append(secret)

    def redact_text(self, text: str) -> str:
        """Return `text` with all registered secrets and sensitive patterns replaced."""
        result = text
        for secret in self._secrets:
            if secret in result:
                result = result.replace(secret, REDACTED_PLACEHOLDER)
        for pattern in _SENSITIVE_VALUE_PATTERNS:
            result = pattern.sub(REDACTED_PLACEHOLDER, result)
        return result

    @staticmethod
    def _is_sensitive_key(key: str) -> bool:
        lowered = key.strip().lower()
        return any(token in lowered for token in FORBIDDEN_PARAMETER_SUBSTRINGS)

    def redact_value(self, value: Any) -> Any:
        """Recursively redact strings, mappings, and sequences."""
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, Mapping):
            return self.redact_mapping(value)
        if isinstance(value, (list, tuple)):
            return [self.redact_value(item) for item in value]
        return value

    def redact_mapping(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """Return a plain dict copy of `data` with sensitive keys and values redacted."""
        redacted: dict[str, Any] = {}
        for key, value in data.items():
            key_str = str(key)
            if self._is_sensitive_key(key_str):
                redacted[key_str] = REDACTED_PLACEHOLDER
            else:
                redacted[key_str] = self.redact_value(value)
        return redacted
