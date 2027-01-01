"""Loopback Host enforcement and constant-time local API token authentication (M9)."""

from __future__ import annotations

import hmac
import secrets
from dataclasses import dataclass

from jarvis.config import JarvisSettings

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


def _extract_hostname(host_header: str) -> str | None:
    """Parse hostname from an HTTP Host header, handling IPv6 brackets and optional port."""
    cleaned = host_header.strip().lower()
    if not cleaned:
        return None
    if cleaned.startswith("["):
        end_bracket = cleaned.find("]")
        if end_bracket == -1:
            return None
        host = cleaned[1:end_bracket]
        remainder = cleaned[end_bracket + 1 :]
        if remainder:
            if not remainder.startswith(":") or not remainder[1:].isdigit():
                return None
        return host
    if ":" in cleaned:
        host, port = cleaned.rsplit(":", 1)
        if not port.isdigit():
            return None
        return host
    return cleaned


def is_loopback_host(host_header: str | None, *, allow_test_host: bool = False) -> bool:
    """Return True iff the Host header targets local loopback (or testserver in test mode)."""
    if host_header is None:
        return False
    hostname = _extract_hostname(host_header)
    if hostname is None:
        return False
    if hostname in _LOOPBACK_HOSTS:
        return True
    if allow_test_host and hostname == "testserver":
        return True
    return False


def extract_presented_token(
    x_jarvis_token: str | None,
    authorization: str | None,
) -> str | None:
    """Extract a presented API token from `X-Jarvis-Token` or `Authorization: Bearer ...`."""
    if x_jarvis_token is not None and x_jarvis_token.strip():
        return x_jarvis_token.strip()
    if authorization is not None:
        parts = authorization.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            return parts[1].strip()
    return None


def verify_api_token(presented: str | None, expected: str) -> bool:
    """Constant-time token comparison using `hmac.compare_digest`."""
    if not presented or not expected:
        return False
    return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))


@dataclass(frozen=True)
class LocalApiAuthConfig:
    """Resolved local API authentication and host-check configuration."""

    token: str
    allow_test_host: bool = False

    @classmethod
    def resolve(
        cls,
        *,
        settings: JarvisSettings,
        api_token: str | None = None,
        allow_test_host: bool = False,
    ) -> LocalApiAuthConfig:
        if api_token is not None:
            cleaned = api_token.strip()
            if not cleaned:
                raise ValueError("Explicit api_token must not be blank.")
            return cls(token=cleaned, allow_test_host=allow_test_host)

        if settings.has_api_token() and settings.jarvis_api_token is not None:
            return cls(
                token=settings.jarvis_api_token.get_secret_value().strip(),
                allow_test_host=allow_test_host,
            )

        return cls(token=secrets.token_urlsafe(32), allow_test_host=allow_test_host)
