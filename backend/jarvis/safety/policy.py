"""Independent, deterministic default-deny permission engine (Milestone 4).

Design invariants (Blueprint v2.1 / ADR-002 / ADR-004 / ADR-005):
- Strictly separated from model output: evaluates only immutable `ActionProposal`
  objects against static policy rules and user-defined task allowlists.
- Treats `click` and `type_text` as higher-risk (`ELEVATED`) actions requiring
  stricter explicit user confirmation.
- Hard-denies suspected credential-entry proposals (password managers, credential
  terminology in rationales/values, secret-shaped tokens) rather than relying
  solely on log redaction.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict

from jarvis.config import JarvisSettings
from jarvis.safety.emergency import EmergencyStopController
from jarvis.schemas import ActionProposal, ActionType

BLOCKED_SENSITIVE_APPS: frozenset[str] = frozenset(
    {
        "terminal",
        "iterm",
        "iterm2",
        "system settings",
        "system preferences",
        "keychain access",
        "1password",
        "bitwarden",
        "lastpass",
        "dashlane",
        "keepassxc",
        "passwords",
        "mail",
        "messages",
    }
)

_CREDENTIAL_TEXT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(password|passcode|passphrase|pin\s*code|secret\s*key)\b"),
    re.compile(r"(?i)\b(api[_ -]?key|access[_ -]?token|auth[_ -]?token|private[_ -]?key)\b"),
    re.compile(r"(?i)\b(one[- ]time\s+code|otp|2fa|mfa|verification\s+code)\b"),
    re.compile(r"(?i)\b(credit\s*card|cvv|cvc|ssn|social\s+security)\b"),
    re.compile(r"\bAIza[0-9A-Za-z\-_]{16,}\b"),
    re.compile(r"\bAQ\.[0-9A-Za-z\-_]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*"),
    re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    re.compile(r"\b(?:\d[ -]?){13,19}\b"),
)


class ActionRiskTier(StrEnum):
    """Risk classification for candidate desktop actions."""

    LOW = "low"
    ELEVATED = "elevated"
    PROHIBITED = "prohibited"


def classify_action_risk(action_type: ActionType) -> ActionRiskTier:
    """Classify `click` and `type_text` as higher-risk (`ELEVATED`); others as `LOW`."""
    if action_type in (ActionType.CLICK, ActionType.TYPE_TEXT):
        return ActionRiskTier.ELEVATED
    if action_type in (
        ActionType.NOOP,
        ActionType.WAIT,
        ActionType.COMPLETE,
        ActionType.FOCUS_APP,
    ):
        return ActionRiskTier.LOW
    return ActionRiskTier.PROHIBITED


class PolicyEvaluation(BaseModel):
    """Immutable deterministic result produced by `PermissionEngine.evaluate(...)`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed: bool
    risk_tier: ActionRiskTier
    requires_elevated_confirmation: bool = False
    denial_code: str | None = None
    reason: str = ""


class PermissionEngine:
    """Independent default-deny policy evaluator for `ActionProposal` candidates."""

    def __init__(
        self,
        settings: JarvisSettings,
        *,
        task_allowed_apps: Iterable[str],
        emergency_stop: EmergencyStopController,
        allow_elevated_actions: bool = True,
    ) -> None:
        self._settings = settings
        self._emergency_stop = emergency_stop
        self._allow_elevated_actions = allow_elevated_actions

        config_apps = {app.strip().lower() for app in settings.jarvis_allowed_apps if app.strip()}
        task_apps = {app.strip().lower() for app in task_allowed_apps if app.strip()}
        # Effective allowlist is strictly the intersection minus prohibited sensitive apps.
        self._effective_allowed_apps: frozenset[str] = frozenset(
            (config_apps & task_apps) - BLOCKED_SENSITIVE_APPS
        )

    @property
    def effective_allowed_apps(self) -> frozenset[str]:
        """Normalized lowercase set of applications permitted for this task."""
        return self._effective_allowed_apps

    @classmethod
    def _contains_suspected_credential(cls, value: Any) -> bool:
        if isinstance(value, str):
            return any(pattern.search(value) for pattern in _CREDENTIAL_TEXT_PATTERNS)
        if isinstance(value, Mapping):
            return any(
                cls._contains_suspected_credential(k) or cls._contains_suspected_credential(v)
                for k, v in value.items()
            )
        if isinstance(value, (list, tuple)):
            return any(cls._contains_suspected_credential(item) for item in value)
        return False

    def evaluate(self, proposal: ActionProposal) -> PolicyEvaluation:
        """Deterministically evaluate `proposal` under default-deny rules."""
        if not isinstance(proposal, ActionProposal):
            raise TypeError("PermissionEngine.evaluate requires a validated ActionProposal.")

        risk_tier = classify_action_risk(proposal.action_type)

        if self._emergency_stop.is_triggered:
            return PolicyEvaluation(
                allowed=False,
                risk_tier=risk_tier,
                denial_code="emergency_stop",
                reason="Denied: emergency stop is latched for this session.",
            )

        if risk_tier == ActionRiskTier.PROHIBITED:
            return PolicyEvaluation(
                allowed=False,
                risk_tier=risk_tier,
                denial_code="prohibited_action",
                reason=f"Denied: action_type '{proposal.action_type.value}' is prohibited.",
            )

        normalized_app = proposal.target_app.strip().lower()
        if normalized_app in BLOCKED_SENSITIVE_APPS:
            return PolicyEvaluation(
                allowed=False,
                risk_tier=ActionRiskTier.PROHIBITED,
                denial_code="prohibited_app",
                reason=f"Denied: target_app '{proposal.target_app}' is blocked by MVP safety policy.",
            )

        if normalized_app not in self._effective_allowed_apps:
            return PolicyEvaluation(
                allowed=False,
                risk_tier=risk_tier,
                denial_code="app_not_allowlisted",
                reason=(
                    f"Denied: target_app '{proposal.target_app}' is outside the allowed "
                    "application scope."
                ),
            )

        # Hard-deny suspected credential entry rather than relying solely on redaction.
        if self._contains_suspected_credential(proposal.rationale) or (
            self._contains_suspected_credential(proposal.parameters)
        ):
            return PolicyEvaluation(
                allowed=False,
                risk_tier=ActionRiskTier.PROHIBITED,
                denial_code="suspected_credential_entry",
                reason=(
                    "Denied: proposal appears to involve password, secret, token, or "
                    "credential entry."
                ),
            )

        if risk_tier == ActionRiskTier.ELEVATED and not self._allow_elevated_actions:
            return PolicyEvaluation(
                allowed=False,
                risk_tier=risk_tier,
                denial_code="elevated_action_disabled",
                reason=(
                    f"Denied: higher-risk action '{proposal.action_type.value}' is disabled "
                    "by current policy."
                ),
            )

        return PolicyEvaluation(
            allowed=True,
            risk_tier=risk_tier,
            requires_elevated_confirmation=(risk_tier == ActionRiskTier.ELEVATED),
            reason=(
                f"Permitted for explicit human approval (risk_tier={risk_tier.value}, "
                f"target_app='{proposal.target_app}')."
            ),
        )
