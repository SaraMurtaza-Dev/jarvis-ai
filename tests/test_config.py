"""Unit tests for the Milestone 1 Pydantic configuration loader (`jarvis.config`)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from jarvis.config import JarvisSettings, load_settings

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_default_settings_are_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "JARVIS_ENV",
        "JARVIS_LOG_LEVEL",
        "GEMINI_API_KEY",
        "JARVIS_GEMINI_MODEL",
        "JARVIS_AUTONOMY_LEVEL",
        "JARVIS_ALLOWED_APPS",
        "JARVIS_MAX_STEPS",
    ):
        monkeypatch.delenv(var, raising=False)

    settings = load_settings(env_file=None)
    assert settings.jarvis_env == "development"
    assert settings.jarvis_log_level == "INFO"
    assert settings.jarvis_autonomy_level == 1
    assert settings.gemini_api_key is None
    assert settings.has_gemini_api_key() is False
    assert settings.jarvis_allowed_apps == ("Finder", "Notes", "TextEdit", "Calculator")
    assert settings.jarvis_max_steps == 10
    assert settings.redacted_summary()["gemini_api_key"] is None


def test_env_example_template_loads_cleanly_without_real_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    env_example = REPO_ROOT / ".env.example"
    assert env_example.is_file()

    settings = load_settings(env_file=env_example)
    assert settings.jarvis_autonomy_level == 1
    assert settings.has_gemini_api_key() is False


def test_load_settings_from_custom_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    custom_env = tmp_path / ".env.test"
    custom_env.write_text(
        "\n".join(
            [
                "JARVIS_ENV=testing",
                "JARVIS_LOG_LEVEL=debug",
                "GEMINI_API_KEY=super-secret-test-token-12345",
                "JARVIS_AUTONOMY_LEVEL=1",
                "JARVIS_ALLOWED_APPS=Notes, Calculator, Notes, TextEdit",
                "JARVIS_MAX_STEPS=5",
            ]
        ),
        encoding="utf-8",
    )

    settings = load_settings(env_file=custom_env)
    assert settings.jarvis_env == "testing"
    assert settings.jarvis_log_level == "DEBUG"
    assert settings.has_gemini_api_key() is True
    assert settings.jarvis_allowed_apps == ("Notes", "Calculator", "TextEdit")
    assert settings.jarvis_max_steps == 5


def test_secret_api_key_is_redacted_in_repr_str_and_summary() -> None:
    raw_secret = "AIzaSyFAKE_SECRET_DO_NOT_LEAK_999"
    settings = load_settings(env_file=None, gemini_api_key=raw_secret)

    assert settings.has_gemini_api_key() is True
    assert raw_secret not in repr(settings)
    assert raw_secret not in str(settings)

    summary = settings.redacted_summary()
    assert summary["gemini_api_key"] == "[REDACTED]"
    assert raw_secret not in str(summary)


@pytest.mark.parametrize(
    "invalid_kwargs",
    [
        {"jarvis_autonomy_level": 2},
        {"jarvis_max_steps": 0},
        {"jarvis_max_steps": 101},
        {"jarvis_step_timeout_seconds": 0},
        {"jarvis_approval_timeout_seconds": 2},
        {"jarvis_allowed_apps": " , "},
        {"jarvis_gemini_model": "   "},
        {"jarvis_sqlite_db_path": Path("../outside/jarvis.db")},
        {"jarvis_screenshot_dir": Path("data/../../outside")},
        {"unexpected_extra_setting": "not-allowed"},
    ],
)
def test_invalid_configuration_values_raise_validation_error(
    invalid_kwargs: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        JarvisSettings(_env_file=None, **invalid_kwargs)  # type: ignore[arg-type]
