"""Unit tests for Pydantic action proposal and approval contracts (`jarvis.schemas`)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from jarvis.schemas import ActionProposal, ActionType


def test_valid_action_proposal_is_immutable_and_fingerprinted() -> None:
    proposal = ActionProposal(
        proposal_id="prop-0001",
        task_id="task-001",
        step_number=1,
        action_type=ActionType.CLICK,
        target_app="  Notes  ",
        parameters={"x": 240, "y": 180},
        rationale="  Click the new note button.  ",
    )

    assert proposal.target_app == "Notes"
    assert proposal.rationale == "Click the new note button."
    assert len(proposal.payload_fingerprint()) == 64

    # Identical payload fields produce identical SHA-256 fingerprints regardless of key order.
    equivalent = ActionProposal(
        proposal_id="prop-0001",
        task_id="task-001",
        step_number=1,
        action_type=ActionType.CLICK,
        target_app="Notes",
        parameters={"y": 180, "x": 240},
        rationale="Different rationale text does not alter action payload.",
    )
    assert proposal.payload_fingerprint() == equivalent.payload_fingerprint()

    with pytest.raises(ValidationError):
        proposal.target_app = "Terminal"  # type: ignore[misc]


@pytest.mark.parametrize(
    "bad_payload",
    [
        {
            "proposal_id": "",
            "task_id": "task-1",
            "step_number": 1,
            "action_type": "noop",
            "target_app": "Finder",
            "rationale": "Valid rationale",
        },
        {
            "proposal_id": "p-1",
            "task_id": "task-1",
            "step_number": 0,
            "action_type": "noop",
            "target_app": "Finder",
            "rationale": "Invalid step number",
        },
        {
            "proposal_id": "p-1",
            "task_id": "task-1",
            "step_number": 1,
            "action_type": "delete_disk",
            "target_app": "Finder",
            "rationale": "Unsupported action type",
        },
        {
            "proposal_id": "p-1",
            "task_id": "task-1",
            "step_number": 1,
            "action_type": "noop",
            "target_app": "   ",
            "rationale": "Blank target app",
        },
        {
            "proposal_id": "p-1",
            "task_id": "task-1",
            "step_number": 1,
            "action_type": "noop",
            "target_app": "Finder",
            "rationale": "Valid",
            "undeclared_field": True,
        },
    ],
)
def test_malformed_proposals_raise_validation_error(bad_payload: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ActionProposal.model_validate(bad_payload)


@pytest.mark.parametrize(
    "forbidden_key",
    [
        "password",
        "user_password",
        "API_KEY",
        "auth_token",
        "client_secret",
        "login_credential",
        "unlock_pin",
    ],
)
def test_credential_and_secret_parameters_are_blocked(forbidden_key: str) -> None:
    with pytest.raises(ValidationError, match="prohibited by safety policy"):
        ActionProposal(
            proposal_id="prop-sec",
            task_id="task-sec",
            step_number=1,
            action_type=ActionType.TYPE_TEXT,
            target_app="Notes",
            parameters={forbidden_key: "value"},
            rationale="Attempted credential parameter.",
        )
