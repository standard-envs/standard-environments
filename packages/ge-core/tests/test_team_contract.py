"""Frozen hosted team attempts and their public runner descriptors."""

import json
import subprocess
import sys
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from ge_cli_core.team import Experiment
from ge_core.harbor.team_contract import (
    TeamExecutionContract,
    authored_workflow,
    is_team_harness_contract,
    team_execution_contracts,
)
from ge_core.harbor.team_environment import is_team_job_config
from ge_core.ports.runner import JobSpec


@pytest.mark.parametrize(
    "agents", [["a"], ["a", "b"], ["team-agent"], ["team-agent", "a"]]
)
def test_legacy_jobs_omit_team_execution(agents: list[str]) -> None:
    """Omit the descriptor from legacy jobs even when explicitly null."""
    config = {"agents": [{"name": name} for name in agents]}
    job = JobSpec(job_id=UUID(int=1), harbor_job_config=config)
    assert "team_execution" in JobSpec.model_fields
    assert job.team_execution is None
    assert "team_execution" not in job.model_dump()
    explicit = JobSpec.model_validate({**job.model_dump(), "team_execution": None})
    payload = json.loads(explicit.model_dump_json())
    assert "team_execution" not in payload
    assert payload["harbor_job_config"] == config


def _team() -> dict[str, Any]:
    """Keep a script, a deferred seat and a sparse communication policy."""
    return {
        "members": [
            {"name": "lead", "cli": "a", "command": "x {model}", "model": "old"},
            {"name": "watch", "cli": "script", "command": "observe"},
            {"name": "left", "cli": "b", "model": "new", "start": "on_message"},
            {"name": "right", "cli": "c", "role": "reviewer"},
        ],
        "can_message": {"lead": ["left"], "left": []},
        "ends_when": ["lead"],
    }


def _contracts(team: dict[str, Any], **choices: Any) -> list[TeamExecutionContract]:
    """Build each selected attempt against one synthetic package version."""
    return list(
        team_execution_contracts(
            team,
            Experiment.model_validate(choices),
            contract_id=UUID(int=42),
            task_digest="sha256:" + "a" * 64,
            package_fingerprint="b" * 64,
        )
    )


def test_frozen_commands_keep_the_cli_digest_and_exclude_the_judge() -> None:
    """Compare with pre-contract CLI hashes for authored and credential-only seats."""
    team = {"members": _team()["members"][:2]}
    (authored,) = _contracts(team)
    seats = {"lead": {"credential_id": str(UUID(int=1))}}
    (bound,) = _contracts(team, seats=seats)
    (judged,) = _contracts(
        team,
        seats=seats,
        judge={"env": {"REWARDKIT_JUDGE": "codex"}, "credential_id": str(UUID(int=2))},
    )
    assert authored.lineup_digest == (
        "sha256:17bb2d987ade48dcff326a76c7db350b904be84f4dad7eb507314d2971c50529"
    )
    assert bound.lineup_digest == (
        "sha256:52ebcc80b73bfc96bb9507bebe25dbdbafa3c9d5745bd93a754df72a41e2943c"
    )
    assert bound.can_message is None
    assert bound.seats == authored.seats
    assert bound.seats["lead"].command == "x {model}"
    assert bound.seats["watch"].command == "observe"
    assert bound.descriptor() == judged.descriptor()
    assert bound.descriptor() != authored.descriptor()


def test_catalog_target_discards_old_command_and_private_options() -> None:
    """A replacement gets its own runtime and no inherited command template."""
    (contract,) = _contracts(
        _team(),
        seats={
            "lead": {
                "harness": "alternate",
                "provider_model_id": "other",
                "options": {"reasoning_effort": "high", "max_turns": 7},
                "credential_id": str(UUID(int=1)),
            }
        },
    )
    lead = contract.seats["lead"]
    assert (lead.cli, lead.command, lead.model, lead.reasoning) == (
        "alternate",
        None,
        "other",
        "high",
    )
    spec = JobSpec(
        job_id=UUID(int=3), harbor_job_config={}, team_execution=contract.descriptor()
    )
    payload = spec.model_dump_json()
    assert json.loads(payload)["team_execution"]["contract_id"] == str(UUID(int=42))
    descriptor_json = json.dumps(json.loads(payload)["team_execution"])
    for private in (
        "observe",
        "credential",
        str(UUID(int=1)),
        "max_turns",
        "alternate",
    ):
        assert private not in descriptor_json
    assert JobSpec.model_validate_json(payload).team_execution == contract.descriptor()


def test_mixed_and_linked_targets_keep_authored_rules() -> None:
    """Runtime replacements retain the named seat's workflow and scripted members."""
    team = _team()
    choices = {
        "mixed": [{"left": "lead"}],
        "axes": [{"seats": ["left", "right"], "choices": ["left", "lead"]}],
    }
    contracts = _contracts(team, **choices)
    assert [(c.seats["left"].cli, c.seats["right"].cli) for c in contracts] == [
        ("a", "c"),
        ("b", "b"),
        ("a", "a"),
    ]
    for contract in contracts:
        assert contract.seats["left"].start == "on_message"
        assert contract.seats["right"].role == "reviewer"
        assert contract.seats["watch"].cli == "script"
        assert contract.ends_when == ("lead",)
        assert contract.can_message == {"lead": ("left",), "left": ()}
    assert contracts[0].seats["left"].command == "x {model}"
    assert contracts[1].seats["left"].command is None


def test_freeze_detaches_nested_inputs_and_binds_contact_rules() -> None:
    """Source mutation and key order cannot rewrite a frozen attempt."""
    team = _team()
    (contract,) = _contracts(team)
    before = contract.canonical_bytes()
    team["members"].reverse()
    (reordered,) = _contracts(team)
    assert reordered.canonical_bytes() == before
    del team["can_message"]["left"]
    (changed,) = _contracts(team)
    assert changed.lineup_digest == contract.lineup_digest
    assert changed.descriptor().contract_digest != contract.descriptor().contract_digest
    team["members"][0]["cli"] = "altered"
    team["can_message"]["lead"].clear()
    assert contract.canonical_bytes() == before
    assert contract.can_message is not None
    with pytest.raises(TypeError):
        contract.seats["lead"] = contract.seats["watch"]  # type: ignore[index]
    with pytest.raises(TypeError):
        contract.can_message["left"] = ("lead",)  # type: ignore[index]
    with pytest.raises(ValueError):
        contract.seats["lead"].command = "altered"


def test_verify_requires_the_trusted_roster_and_digest() -> None:
    """A valid JSON payload can still describe a different operator or attempt."""
    (contract,) = _contracts(_team())
    descriptor = contract.descriptor()
    raw = contract.canonical_bytes()
    assert TeamExecutionContract.verify(raw, descriptor) == contract
    assert json.loads(raw)["can_message"] == {"lead": ["left"], "left": []}
    for field, value in (
        ("contract_id", str(UUID(int=99))),
        ("task_digest", "sha256:" + "c" * 64),
        ("lineup_digest", "sha256:" + "d" * 64),
        ("package_fingerprint", "e" * 64),
    ):
        with pytest.raises(ValueError):
            TeamExecutionContract.verify(
                json.dumps({**json.loads(raw), field: value}).encode(), descriptor
            )
    missing = json.loads(raw)
    del missing["seats"]["watch"]
    with pytest.raises(ValueError):
        TeamExecutionContract.verify(json.dumps(missing).encode(), descriptor)
    with pytest.raises(ValueError):
        TeamExecutionContract.verify(raw.replace(b"observe", b"changed"), descriptor)


def test_a_terminal_for_the_agents_is_refused_by_name() -> None:
    """A launch names the withdrawn field, and the same team without it still passes."""
    with pytest.raises(ValidationError) as refused:
        authored_workflow(_team() | {"terminal": ["/opt/pane"]})
    assert [error["loc"] for error in refused.value.errors()] == [("terminal",)]
    assert authored_workflow(_team())["ends_when"] == ["lead"]


@pytest.mark.parametrize(
    "field", ["host_hooks", "launcher", "import_path", "image", "dockerfile", "mounts"]
)
@pytest.mark.parametrize("member", [True, False])
def test_reject_host_or_container_overrides(field: str, member: bool) -> None:
    """An override cannot hide behind a catalog choice that strips runtime keys."""
    team = _team()
    target = team["members"][0] if member else team
    target[field] = "override"
    with pytest.raises(ValueError):
        _contracts(team, seats={"lead": {"harness": "alternate"}})


@pytest.mark.parametrize(
    "change",
    [
        {"members": []},
        {"members": [{"name": "lead", "cli": "a"}] * 2},
        {"members": [{"name": "lead", "cli": "a"}]},
        {"can_message": {"missing": []}},
        {"can_message": {"lead": ["missing"]}},
        {"ends_when": ["missing"]},
    ],
)
def test_roster_must_cover_the_workflow(change: dict[str, Any]) -> None:
    """Neither contact nor termination rules may refer to an absent seat."""
    with pytest.raises(ValueError):
        _contracts(_team() | change)


def test_immutable_build_and_verifier_policy() -> None:
    """Operator contracts have one fixed build and a separate verifier."""
    (contract,) = _contracts(_team())
    data = json.loads(contract.canonical_bytes())
    assert data["build"] == {
        "platform": "linux/amd64",
        "dockerfile": "environment/Dockerfile",
        "context": "environment",
    }
    assert data["isolated_verifier"] is True
    mutations: tuple[dict[str, object], ...] = (
        {"schema_version": 2},
        {"schema_version": True},
        {"harness": "team-agent"},
        {"isolated_verifier": False},
        {"host_hooks": []},
        {"mounts": []},
        {"import_path": "example:main"},
        {"build": {**data["build"], "platform": "linux/arm64"}},
        {"build": {**data["build"], "context": "/"}},
        {"build": {**data["build"], "image": "external"}},
        {"task_digest": "a" * 64},
        {"package_fingerprint": "invalid"},
        {"seats": {}},
    )
    for invalid in mutations:
        with pytest.raises(ValueError):
            TeamExecutionContract.model_validate_json(json.dumps(data | invalid))


def test_typed_descriptor_is_distinct_from_bespoke() -> None:
    """A raw Harbor config, tag or descriptor dict cannot opt into execution."""
    (contract,) = _contracts(_team())
    legacy = {"agents": [{"name": "team-agent"}]}
    tagged = {"agents": [{"name": "team-harness"}]}
    assert is_team_job_config(legacy)
    assert not is_team_job_config(tagged)
    assert is_team_harness_contract(contract)
    assert is_team_harness_contract(contract.descriptor())
    for other in (legacy, tagged, None, contract.descriptor().model_dump()):
        assert not is_team_harness_contract(other)
    with pytest.raises(ValueError):
        JobSpec.model_validate(
            {
                "job_id": UUID(int=1),
                "harbor_job_config": {},
                "team_execution": contract.descriptor().model_dump() | {"env": {}},
            }
        )


def test_contract_can_be_imported_before_the_runner() -> None:
    """The offline builder must work without the test suite preloading domain models."""
    subprocess.run(
        [sys.executable, "-I", "-c", "import ge_core.harbor.team_contract"],
        check=True,
    )


def test_team_contract_accepts_member_labels_and_rejects_non_string_values() -> None:
    """Accept flat trimmed string labels on members and reject malformed entries."""
    team = _team()
    team["members"][0]["labels"] = {" rung ": " HIGH ", "team_role": "builder"}
    validated = authored_workflow(team)
    assert validated["members"][0]["labels"] == {
        "rung": "HIGH",
        "team_role": "builder",
    }
    assert "labels" not in validated["members"][1]

    (contract,) = _contracts(team)
    assert contract.seats["lead"].labels == {"rung": "HIGH", "team_role": "builder"}
    assert contract.seats["watch"].labels == {}
    dumped_seats = json.loads(contract.canonical_bytes())["seats"]
    assert dumped_seats["lead"]["labels"] == {"rung": "HIGH", "team_role": "builder"}
    assert "labels" not in dumped_seats["watch"]
    with pytest.raises(TypeError):
        contract.seats["lead"].labels["rung"] = "LOW"  # type: ignore[index]

    # Labels must not alter lineup_digest compared to the unlabeled team.
    (plain,) = _contracts(_team())
    assert contract.lineup_digest == plain.lineup_digest

    invalid_labels: tuple[object, ...] = (
        {"rung": 1},
        {"rung": True},
        {"rung": None},
        {"rung": ["HIGH"]},
        {"rung": {"nested": "x"}},
        {"": "HIGH"},
        {"   ": "HIGH"},
        {"rung": ""},
        {"rung": "   "},
        {"bad\x00key": "HIGH"},
        {"rung": "HIGH\x00"},
        {"rung": "HIGH", " rung ": "LOW"},
        ["rung=HIGH"],
        "HIGH",
        None,
    )
    for bad in invalid_labels:
        broken = _team()
        broken["members"][0]["labels"] = bad
        with pytest.raises(ValidationError):
            authored_workflow(broken)
