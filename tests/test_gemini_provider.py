"""Unit and integration tests for Milestone 2 Gemini integration (`jarvis.model`)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import pytest
from pydantic import ValidationError

from jarvis.config import load_settings
from jarvis.mocks import MockApprovalGate, MockDesktopExecutor, MockOrchestratorLoop
from jarvis.model import (
    GeminiModelProvider,
    ModelConfigurationError,
    ModelProvider,
    ModelProviderError,
    ModelResponseValidationError,
    ModelTimeoutError,
    ProposalRequest,
    VisualContext,
)
from jarvis.schemas import ActionType, StepOutcomeStatus


@dataclass
class _FakeUsageMetadata:
    prompt_token_count: int = 120
    candidates_token_count: int = 45
    total_token_count: int = 165


@dataclass
class _FakeGeminiResponse:
    text: str | None
    usage_metadata: _FakeUsageMetadata | None = None
    response_id: str | None = "resp-fake-001"


class _FakeModelsAPI:
    def __init__(self, outcomes: list[Any]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    def generate_content(
        self,
        *,
        model: str,
        contents: Any,
        config: Any,
    ) -> Any:
        self.calls.append({"model": model, "contents": contents, "config": config})
        outcome = self._outcomes.pop(0)
        if callable(outcome):
            outcome = outcome()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class _FakeGenAIClient:
    def __init__(self, outcomes: list[Any]) -> None:
        self.models = _FakeModelsAPI(outcomes)


def _sample_request(
    *,
    step_number: int = 1,
    visual_context: VisualContext | None = None,
) -> ProposalRequest:
    return ProposalRequest(
        task_id="task-m2-001",
        task_description="Focus the Notes app and prepare to create a note.",
        step_number=step_number,
        allowed_apps=("Notes", "Finder"),
        visual_context=visual_context,
        prior_outcomes=("Step 0 initialized.",),
    )


def test_visual_context_and_proposal_request_validation() -> None:
    vc = VisualContext(
        image_bytes=b"\x89PNG\r\n\x1a\nfake",
        mime_type="image/png",
        scope_label="  Notes active window  ",
    )
    assert vc.scope_label == "Notes active window"

    req = _sample_request(visual_context=vc)
    assert req.allowed_apps == ("Notes", "Finder")

    with pytest.raises(ValidationError):
        VisualContext(image_bytes=b"", mime_type="image/png", scope_label="Notes")
    with pytest.raises(ValidationError):
        VisualContext(image_bytes=b"abc", mime_type="image/gif", scope_label="Notes")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        VisualContext(image_bytes=b"abc", mime_type="image/png", scope_label="   ")
    with pytest.raises(ValidationError):
        ProposalRequest(
            task_id="t1",
            task_description="desc",
            step_number=1,
            allowed_apps=("   ",),
        )


def test_gemini_provider_satisfies_provider_neutral_protocol() -> None:
    settings = load_settings(env_file=None)
    provider = GeminiModelProvider(settings=settings)
    assert isinstance(provider, ModelProvider)
    assert provider.provider_name == "gemini"
    assert provider.model_name == settings.jarvis_gemini_model


def test_missing_api_key_raises_model_configuration_error() -> None:
    settings = load_settings(env_file=None)
    provider = GeminiModelProvider(settings=settings)

    with pytest.raises(ModelConfigurationError, match="GEMINI_API_KEY"):
        provider.propose_action(_sample_request())


def test_gemini_text_proposal_returns_immutable_validated_proposal_and_telemetry() -> None:
    settings = load_settings(env_file=None)
    payload = json.dumps(
        {
            "action_type": "click",
            "target_app": "Notes",
            "parameters": {"region": {"x": 120, "y": 80}, "button": "left"},
            "rationale": "Click the new note button inside Notes.",
        }
    )
    fake_client = _FakeGenAIClient(
        [_FakeGeminiResponse(text=payload, usage_metadata=_FakeUsageMetadata())]
    )
    provider = GeminiModelProvider(
        settings=settings,
        client=fake_client,
        id_factory=lambda: "prop-fixed-01",
    )

    request = _sample_request(step_number=1)
    result = provider.propose_action(request)

    assert result.provider == "gemini"
    assert result.model_name == settings.jarvis_gemini_model
    assert result.latency_ms >= 0.0
    assert result.usage.prompt_tokens == 120
    assert result.usage.completion_tokens == 45
    assert result.usage.total_tokens == 165
    assert result.raw_response_id == "resp-fake-001"

    proposal = result.proposal
    assert proposal.proposal_id == "prop-fixed-01"
    assert proposal.task_id == "task-m2-001"
    assert proposal.step_number == 1
    assert proposal.action_type == ActionType.CLICK
    assert proposal.target_app == "Notes"

    # Returned proposal parameters must remain deeply immutable
    with pytest.raises(TypeError):
        proposal.parameters["region"]["x"] = 999  # type: ignore[index]

    # Verify structured JSON config and untrusted-screen prompt-injection guidance
    assert len(fake_client.models.calls) == 1
    sent_config = fake_client.models.calls[0]["config"]
    assert sent_config.response_mime_type == "application/json"
    assert "UNTRUSTED DATA" in sent_config.system_instruction


def test_gemini_multimodal_proposal_includes_scoped_image_part() -> None:
    settings = load_settings(env_file=None)
    payload = json.dumps(
        {
            "action_type": "focus_app",
            "target_app": "Notes",
            "parameters": {},
            "rationale": "Bring Notes to front based on scoped window image.",
        }
    )
    fake_client = _FakeGenAIClient([_FakeGeminiResponse(text=payload)])
    provider = GeminiModelProvider(settings=settings, client=fake_client)

    vc = VisualContext(
        image_bytes=b"\x89PNG\r\n\x1a\nwindow-crop",
        mime_type="image/png",
        scope_label="Notes main window",
    )
    result = provider.propose_action(_sample_request(visual_context=vc))

    assert result.proposal.action_type == ActionType.FOCUS_APP
    sent_contents = fake_client.models.calls[0]["contents"]
    assert len(sent_contents) == 2
    assert "Notes main window" in sent_contents[0]
    assert sent_contents[1].inline_data.mime_type == "image/png"
    assert sent_contents[1].inline_data.data == b"\x89PNG\r\n\x1a\nwindow-crop"


@pytest.mark.parametrize(
    "bad_response_text",
    [
        "",
        "not valid json {{{",
        json.dumps(
            {
                "action_type": "delete_everything",
                "target_app": "Notes",
                "parameters": {},
                "rationale": "Unsupported action.",
            }
        ),
        json.dumps(
            {
                "action_type": "type_text",
                "target_app": "Notes",
                "parameters": {"password": "leaked-password"},
                "rationale": "Attempted secret entry.",
            }
        ),
        json.dumps(
            {
                "action_type": "noop",
                "target_app": "Notes",
                "parameters": {},
                "rationale": "Extra field.",
                "override_permission": True,
            }
        ),
    ],
)
def test_malformed_or_unsafe_gemini_responses_fail_closed_without_retry(
    bad_response_text: str,
) -> None:
    settings = load_settings(env_file=None)
    fake_client = _FakeGenAIClient([_FakeGeminiResponse(text=bad_response_text)])
    provider = GeminiModelProvider(settings=settings, client=fake_client, max_retries=2)

    with pytest.raises(ModelResponseValidationError):
        provider.propose_action(_sample_request())

    # Deterministic validation errors must NOT retry
    assert len(fake_client.models.calls) == 1


def test_transient_error_retries_bounded_and_succeeds() -> None:
    settings = load_settings(env_file=None)
    good_payload = json.dumps(
        {
            "action_type": "noop",
            "target_app": "Notes",
            "parameters": {},
            "rationale": "Recovered after transient failure.",
        }
    )
    fake_client = _FakeGenAIClient(
        [
            RuntimeError("503 Service Unavailable"),
            _FakeGeminiResponse(text=good_payload),
        ]
    )
    provider = GeminiModelProvider(settings=settings, client=fake_client, max_retries=1)

    result = provider.propose_action(_sample_request())
    assert result.proposal.action_type == ActionType.NOOP
    assert len(fake_client.models.calls) == 2


def test_timeout_and_secret_redaction_in_provider_errors() -> None:
    secret_key = "AIzaSyFAKE_GEMINI_SECRET_8888"
    settings = load_settings(env_file=None, gemini_api_key=secret_key)

    timeout_client = _FakeGenAIClient(
        [
            TimeoutError(f"Timed out calling endpoint with key={secret_key}"),
            TimeoutError(f"Timed out calling endpoint with key={secret_key}"),
        ]
    )
    provider = GeminiModelProvider(settings=settings, client=timeout_client, max_retries=1)

    with pytest.raises(ModelTimeoutError) as exc_info:
        provider.propose_action(_sample_request())

    assert secret_key not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)
    assert len(timeout_client.models.calls) == 2

    generic_error_client = _FakeGenAIClient([RuntimeError(f"Auth error for {secret_key}")])
    provider_no_retry = GeminiModelProvider(
        settings=settings,
        client=generic_error_client,
        max_retries=0,
    )
    with pytest.raises(ModelProviderError) as err_info:
        provider_no_retry.propose_action(_sample_request())
    assert secret_key not in str(err_info.value)
    assert "[REDACTED]" in str(err_info.value)


def test_integration_gemini_proposal_requires_mock_approval_before_mock_execution() -> None:
    settings = load_settings(env_file=None)
    payload_step_1 = json.dumps(
        {
            "action_type": "focus_app",
            "target_app": "Notes",
            "parameters": {},
            "rationale": "Focus Notes (unapproved step 1).",
        }
    )
    payload_step_2 = json.dumps(
        {
            "action_type": "noop",
            "target_app": "Notes",
            "parameters": {},
            "rationale": "No-op step 2 (explicitly approved).",
        }
    )
    fake_client = _FakeGenAIClient(
        [
            _FakeGeminiResponse(text=payload_step_1, usage_metadata=_FakeUsageMetadata()),
            _FakeGeminiResponse(text=payload_step_2, usage_metadata=_FakeUsageMetadata()),
        ]
    )
    provider = GeminiModelProvider(settings=settings, client=fake_client)

    # Step 1: default-deny gate blocks execution even when Gemini returns a valid proposal
    gate = MockApprovalGate()
    executor = MockDesktopExecutor()
    loop = MockOrchestratorLoop(settings=settings, approval_gate=gate, executor=executor)

    rec1 = loop.run_provider_step(provider, _sample_request(step_number=1))
    assert rec1.executed is False
    assert rec1.outcome == StepOutcomeStatus.BLOCKED_UNAPPROVED
    assert rec1.step_number == 1
    assert executor.executed_proposals == []
    assert len(loop.model_results) == 1

    # Step 2: reviewer approves -> executes in MockDesktopExecutor only
    approving_gate = MockApprovalGate(reviewer=lambda p: p.action_type == ActionType.NOOP)
    loop.approval_gate = approving_gate

    rec2 = loop.run_provider_step(provider, _sample_request(step_number=2))
    assert rec2.executed is True
    assert rec2.outcome == StepOutcomeStatus.EXECUTED_MOCK
    assert rec2.step_number == 2
    assert len(executor.executed_proposals) == 1
    assert executor.executed_proposals[0].action_type == ActionType.NOOP


def test_integration_loop_blocks_malformed_model_output_and_pre_call_safety_checks() -> None:
    settings = load_settings(env_file=None)
    gate = MockApprovalGate(reviewer=lambda _: True)
    executor = MockDesktopExecutor()
    loop = MockOrchestratorLoop(settings=settings, approval_gate=gate, executor=executor)

    bad_payload = json.dumps(
        {
            "action_type": "type_text",
            "target_app": "Notes",
            "parameters": {"api_key": "secret"},
            "rationale": "Unsafe credential payload from model.",
        }
    )
    fake_client = _FakeGenAIClient([_FakeGeminiResponse(text=bad_payload)])
    provider = GeminiModelProvider(settings=settings, client=fake_client, max_retries=0)

    # 1. Step mismatch blocks BEFORE calling Gemini
    mismatch_rec = loop.run_provider_step(provider, _sample_request(step_number=4))
    assert mismatch_rec.executed is False
    assert mismatch_rec.outcome == StepOutcomeStatus.BLOCKED_STEP_MISMATCH
    assert mismatch_rec.step_number == 1
    assert len(fake_client.models.calls) == 0

    # 2. Malformed/unsafe Gemini output is blocked with BLOCKED_VALIDATION before gate/executor
    bad_rec = loop.run_provider_step(provider, _sample_request(step_number=2))
    assert bad_rec.executed is False
    assert bad_rec.outcome == StepOutcomeStatus.BLOCKED_VALIDATION
    assert bad_rec.step_number == 2
    assert gate.evaluated_proposals == []
    assert executor.executed_proposals == []

    # 3. Emergency stop blocks BEFORE calling Gemini
    loop.trigger_emergency_stop()
    stopped_rec = loop.run_provider_step(provider, _sample_request(step_number=3))
    assert stopped_rec.executed is False
    assert stopped_rec.outcome == StepOutcomeStatus.BLOCKED_EMERGENCY_STOP
    assert stopped_rec.step_number == 3
    assert len(fake_client.models.calls) == 1  # No additional Gemini call made


def test_integration_emergency_stop_during_model_call_blocks_before_gate_and_executor() -> None:
    settings = load_settings(env_file=None)
    gate = MockApprovalGate(reviewer=lambda _: True)
    executor = MockDesktopExecutor()
    loop = MockOrchestratorLoop(settings=settings, approval_gate=gate, executor=executor)

    valid_payload = json.dumps(
        {
            "action_type": "noop",
            "target_app": "Notes",
            "parameters": {},
            "rationale": "Valid proposal produced just as emergency stop fires.",
        }
    )

    def _respond_and_stop() -> _FakeGeminiResponse:
        loop.trigger_emergency_stop()
        return _FakeGeminiResponse(text=valid_payload)

    fake_client = _FakeGenAIClient([_respond_and_stop])
    provider = GeminiModelProvider(settings=settings, client=fake_client)

    rec = loop.run_provider_step(provider, _sample_request(step_number=1))
    assert rec.executed is False
    assert rec.outcome == StepOutcomeStatus.BLOCKED_EMERGENCY_STOP
    assert rec.step_number == 1
    assert gate.evaluated_proposals == []
    assert executor.executed_proposals == []
