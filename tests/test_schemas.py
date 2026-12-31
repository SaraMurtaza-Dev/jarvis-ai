"""Unit tests for Pydantic action proposal and approval contracts (`jarvis.schemas`)."""

from __future__ import annotations

import json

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


def test_action_proposal_parameters_are_deeply_immutable_and_isolated() -> None:
    source_nested_list = ["cmd", "c"]
    source_nested_dict = {"x": 10, "y": 20, "keys": source_nested_list}
    source_params = {"region": source_nested_dict, "clicks": 1}

    proposal = ActionProposal(
        proposal_id="prop-deep-01",
        task_id="task-deep",
        step_number=1,
        action_type=ActionType.CLICK,
        target_app="Notes",
        parameters=source_params,
        rationale="Click inside a nested region definition.",
    )
    original_fingerprint = proposal.payload_fingerprint()

    # 1. Direct mutation of top-level parameters fails
    with pytest.raises(TypeError):
        proposal.parameters["clicks"] = 99  # type: ignore[index]

    # 2. Direct mutation of nested mapping fails
    with pytest.raises(TypeError):
        proposal.parameters["region"]["x"] = 999  # type: ignore[index]

    # 3. Nested lists are frozen into immutable tuples
    assert isinstance(proposal.parameters["region"]["keys"], tuple)  # type: ignore[index]
    assert proposal.parameters["region"]["keys"] == ("cmd", "c")  # type: ignore[index]

    # 4. Mutating caller's original containers does not mutate the proposal or its fingerprint
    source_params["clicks"] = 42
    source_nested_dict["x"] = 777
    source_nested_list.append("v")

    assert proposal.parameters["clicks"] == 1
    assert proposal.parameters["region"]["x"] == 10  # type: ignore[index]
    assert proposal.parameters["region"]["keys"] == ("cmd", "c")  # type: ignore[index]
    assert proposal.payload_fingerprint() == original_fingerprint

    # 5. Serialization to dict and JSON remains clean
    dumped = proposal.model_dump()
    assert dumped["parameters"] == {"region": {"x": 10, "y": 20, "keys": ["cmd", "c"]}, "clicks": 1}
    parsed_json = json.loads(proposal.model_dump_json())
    assert parsed_json["parameters"] == dumped["parameters"]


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


def test_nested_credential_parameters_are_also_blocked() -> None:
    with pytest.raises(ValidationError, match="prohibited by safety policy"):
        ActionProposal(
            proposal_id="prop-nested-sec",
            task_id="task-sec",
            step_number=1,
            action_type=ActionType.TYPE_TEXT,
            target_app="Notes",
            parameters={"form": {"user_password": "secret-value"}},
            rationale="Nested credential parameter should be rejected.",
        )
