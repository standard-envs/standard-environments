"""Named package choices from launch to private roster and retained identity."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from test_harness_route_matrix import registry_view  # noqa: F401
from test_package_regrade_provenance import _native_inputs, _store_package
from test_start_sh_picks import started  # noqa: F401
from test_team_jobs import Launch, launch, listed  # noqa: F401
from test_team_run_groups import TASK_ID, TEAM

from ge_api.db.tables import JobSubmission
from ge_api.schemas import JobSubmitRequest, RunGroupSubmitRequest
from ge_api.services import bundles, run_groups, team_submission
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import read_bundle_files
from ge_core.gcp_batch.start_sh import _restore, _write_members
from ge_core.harbor import launch_options
from ge_core.harbor.launch_options import LaunchOption
from ge_core.harbor.launcher_inputs import FrozenLauncherInputs


def test_selected_execution_identity() -> None:
    """Changing the native row alone must change the cohort fingerprint input."""
    frozen = _native_inputs(TASK_ID, "sha256:" + "a" * 64)
    job = JobSubmission(sandbox_graded_in_place=True)

    def snapshot(payload: dict[str, Any]) -> str | None:
        """Build an execution snapshot for the same ordinary roster."""
        job.harbor_job_config = {
            "agents": [{"name": "team-harness"}],
            "n_attempts": 1,
            "start_sh": payload,
        }
        return run_groups.execution_snapshot(job, package=True).package_digest

    ordinary = snapshot({})
    native = {"launcher_inputs": frozen}
    before = snapshot(native)
    assert (
        ordinary
        == "sha256:ca50e9269ce228fc8f28c44d3b8ead2cfececf8cc3721ca97b715b03aa8dba67"
    )
    assert before != ordinary
    frozen["members"]["agent1"]["values"]["model"] = "second"
    assert snapshot(native) != before
    assert snapshot({}) == ordinary


def _request(fields: list[str], **target: Any) -> dict[str, Any]:
    """Select one member and pass an original empty argument vector."""
    return {
        "task_id": str(TASK_ID),
        "agents": ["team-harness"],
        "sandbox": {"provider": "gcpbatch"},
        "start_sh": {"literal_args": True, "selected_fields": {"worker-1": fields}},
        "team_lineup": {"seats": {"worker-1": {"harness": "codex", **target}}},
    }


def test_group_intent_keeps_explicit_defaults() -> None:
    """Run again retains a choice even if it matches the ordinary model."""
    request = _request(["model"], provider_model_id="sol")
    package = request.pop("start_sh")
    task_id = request.pop("task_id")
    payload = {
        "dataset_id": str(UUID(int=9)),
        "selection": {"mode": "all"},
        "idempotency_key": "repeat",
        "run": {**request, "start_sh": {task_id: package}},
    }
    body = RunGroupSubmitRequest.model_validate(payload)
    stored = run_groups.launch_record("all", body.run)["run"]
    assert stored["start_sh"][task_id]["selected_fields"] == {"worker-1": ["model"]}
    replay = RunGroupSubmitRequest.model_validate({**payload, "run": stored})
    assert run_groups.request_intent_digest(body) == run_groups.request_intent_digest(
        replay
    )
    del package["selected_fields"]
    legacy = RunGroupSubmitRequest.model_validate(payload)
    assert (
        "selected_fields" not in legacy.run.model_dump(mode="json")["start_sh"][task_id]
    )
    assert run_groups.request_intent_digest(body) != run_groups.request_intent_digest(
        legacy
    )


@pytest.mark.parametrize("layout", ["map", "list"])
async def test_explicit_same_model_reaches_private_roster(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,  # noqa: F811
    started: Any,  # noqa: F811
    layout: str,
) -> None:
    """Change the native row and mirror, leaving an identical sibling alone."""
    storage = LocalFileStorage(tmp_path / "cas")
    if layout == "map":
        data = '{"w":{"model":"old","reasoning":"high"},"other":{"model":"old"}}'
        filename = "crew[1].json"
        location: dict[str, Any] = {}
    else:
        data = (
            '[[p.people]]\nid="other"\nmodel="old"\n'
            '[[p.people]]\nid="w"\nmodel="old"\nreasoning="high"\n'
        )
        filename = "params.toml"
        location = {"location": ["p", "people"], "name_key": "id"}
    source = "team/launcher/" + filename
    mirror = "environment/" + filename
    prepared = await _store_package(
        storage,
        tmp_path,
        task_toml='schema_version="1.4"\n[task]\nname="example/demo"\n' + TEAM.decode(),
        extra_files={source: data, mirror: data},
    )
    launch.task.archive_digest = prepared.archive_digest
    launch.task.digest = prepared.digest
    launch.services.storage = storage
    launch.session.refresh = AsyncMock()
    monkeypatch.setattr(team_submission, "read_bundle_files", read_bundle_files)
    roster = {
        **location,
        "members": {"worker-1": {"name": "w", "fields": ["model", "reasoning"]}},
    }
    bundles._register_launcher_inputs(
        launch.task, [{"path": source, "mirrors": [mirror], "rosters": [roster]}]
    )
    request = _request(["model"], provider_model_id="sol")
    config = await started(JobSubmitRequest.model_validate(request))
    launch.session.refresh.assert_awaited_once_with(
        launch.task, attribute_names=["launcher_input_declaration"]
    )
    assert "selected_fields" not in config
    assert config["args"] == [] and config["literal_args"]
    frozen = FrozenLauncherInputs.model_validate(config["launcher_inputs"])
    assert frozen.members["worker-1"].values == {"model": "sol"}
    bundle = tmp_path / "archive"
    await storage.materialise_dir(prepared.archive_digest, bundle)
    package = _restore(
        bundle, tmp_path / "private", tmp_path / "jobs", prepared.archive_digest, frozen
    )
    _write_members(package, config["members"])
    raw = (package / filename).read_bytes()
    assert raw == (package / "task" / mirror).read_bytes()
    assert (bundle / source).read_text() == (bundle / mirror).read_text() == data
    if layout == "map":
        assert json.loads(raw) == {
            "w": {"model": "sol", "reasoning": "high"},
            "other": {"model": "old"},
        }
    else:
        assert tomllib.loads(raw.decode())["p"]["people"] == [
            {"id": "other", "model": "old"},
            {"id": "w", "model": "sol", "reasoning": "high"},
        ]
    launch.session.refresh.reset_mock()
    request["start_sh"].pop("selected_fields")
    assert "launcher_inputs" not in await started(
        JobSubmitRequest.model_validate(request)
    )
    launch.session.refresh.assert_not_awaited()


@pytest.mark.parametrize(
    "field", ["model", "reasoning", "command", "credential_id", "invented"]
)
def test_marker_cannot_supply_a_value(field: str) -> None:
    """A marker cannot inject a choice missing from the target."""
    with pytest.raises(ValidationError, match="selected fields"):
        JobSubmitRequest.model_validate(_request([field]))


async def _mapped(
    tmp_path: Path,
    case: Launch,
    fields: list[str],
    *,
    team: bytes = TEAM,
    mismatch: bool = False,
) -> LocalFileStorage:
    """Bind worker-1 to w in a local package with an optional mismatched mirror."""
    storage = LocalFileStorage(tmp_path / "cas")
    source = "team/launcher/crew.json"
    mirror = "environment/crew.json"
    prepared = await _store_package(
        storage,
        tmp_path,
        task_toml='schema_version="1.4"\n[task]\nname="example/demo"\n' + team.decode(),
        extra_files={source: '{"w":{"model":"old"}}', mirror: '{"w":{}}'},
    )
    case.task.archive_digest = prepared.archive_digest
    case.task.digest = prepared.digest
    case.services.storage = storage
    case.session.refresh = AsyncMock()
    roster = {"members": {"worker-1": {"name": "w", "fields": fields}}}
    mapping = {
        "path": source,
        "rosters": [roster],
        "mirrors": [mirror] if mismatch else [],
    }
    bundles._register_launcher_inputs(case.task, [mapping])
    return storage


async def test_declared_options_and_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,  # noqa: F811
    started: Any,  # noqa: F811
) -> None:
    """Keep explicit zero and false, and omit an automatic catalog model."""
    monkeypatch.setattr(
        launch_options,
        "launch_options_for",
        lambda _: (
            LaunchOption("disable_tool_calls", "bool"),
            LaunchOption("num_retries", "int"),
        ),
    )
    monkeypatch.setattr(launch_options, "_agent_class", lambda _: object)
    fields = ["cli", "disable_tool_calls", "num_retries"]
    await _mapped(tmp_path, launch, fields)
    request = _request(
        fields,
        harness="openhands",
        provider_model_id="other",
        options={"disable_tool_calls": False, "num_retries": 0},
    )
    config = await started(JobSubmitRequest.model_validate(request))
    frozen = FrozenLauncherInputs.model_validate(config["launcher_inputs"])
    assert frozen.members["worker-1"].values == {
        "cli": "openhands",
        "disable_tool_calls": False,
        "num_retries": 0,
    }
    assert frozen.members["worker-1"].values["disable_tool_calls"] is False
    assert type(frozen.members["worker-1"].values["num_retries"]) is int
    assert frozen.option_kinds == {
        "openhands": {"disable_tool_calls": "bool", "num_retries": "int"}
    }
    launch.task.launcher_input_declaration = None
    with pytest.raises(HTTPException, match="declared native roster"):
        await started(JobSubmitRequest.model_validate(request))


@pytest.mark.parametrize(
    "change", ["archive", "task", "invalid", "mirror", "unbound", "storage", "absent"]
)
async def test_invalid_mapping_cannot_be_silently_dropped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,  # noqa: F811
    started: Any,  # noqa: F811
    change: str,
) -> None:
    """Distinguish old packages from stale declarations and transient failures."""
    from ge_api.services.task_storage import TaskStorageUnreachable

    fields = ["reasoning"] if change == "unbound" else ["model"]
    storage = await _mapped(tmp_path, launch, fields, mismatch=change == "mirror")
    declaration = launch.task.launcher_input_declaration
    assert declaration is not None
    request = JobSubmitRequest.model_validate(
        _request(["model"], provider_model_id="picked")
    )
    if change == "archive":
        declaration["archive_digest"] = "sha256:" + "c" * 64
    if change == "task":
        declaration["task_id"] = str(UUID(int=12))
    if change == "invalid":
        launch.task.launcher_input_declaration = {}
    if change == "absent":
        launch.task.launcher_input_declaration = None
        config = await started(request)
        assert config == {
            "args": [],
            "env": {},
            "literal_args": True,
            "members": {"worker-1": {"model": "picked"}},
        }
        return
    if change == "storage":
        monkeypatch.setattr(storage, "get_prefix", AsyncMock(side_effect=TimeoutError))
        monkeypatch.setattr(
            storage, "is_transient", lambda error: isinstance(error, TimeoutError)
        )
        with pytest.raises(TaskStorageUnreachable):
            await started(request)
        return
    with pytest.raises(HTTPException) as refused:
        await started(request)
    assert refused.value.status_code == 409


@pytest.mark.parametrize("fields", [[], ["model"], ["reasoning"]])
async def test_gateway_choices_keep_full_model_and_separate_login(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,  # noqa: F811
    started: Any,  # noqa: F811
    fields: list[str],
) -> None:
    """Keep the full served name and the ordinary command prefix."""
    from types import SimpleNamespace

    from test_start_sh_picks import PROXY_KEY

    launch.services.gateway_route_lifecycle = object()
    launch.services.settings.cheaperinference_byok_enabled = True
    launch.services.settings.meter = SimpleNamespace(
        runtime_base_url_for=lambda lane: "https://inference.example",
        cloud_unreachable_host=lambda lane: None,
    )
    binding = {
        "route": "byok",
        "model": "vendor/sol",
        "kind": "api_key",
        "harness": "codex",
        "effort": "low",
    }
    monkeypatch.setattr(
        team_submission,
        "_login_binding",
        AsyncMock(return_value=(binding, {"reasoning_effort": "low"})),
    )
    team = TEAM.replace(
        b"codex -m {model}", b"codex -m vendor/{model} -c effort={reasoning}", 1
    )
    await _mapped(tmp_path, launch, ["model", "reasoning"], team=team)
    names = (
        b"TEAM_SEAT_WORKER_1_URL=\nTEAM_SEAT_WORKER_1_KEY=\nTEAM_SEAT_WORKER_1_AUTH=\n"
    )
    monkeypatch.setattr(
        team_submission,
        "read_bundle_files",
        AsyncMock(return_value={"task.toml": team, ".env.example": names}),
    )
    request = _request(
        fields,
        provider_model_id="sol",
        credential_id=str(PROXY_KEY),
        options={"reasoning_effort": "low"},
    )
    if not fields:
        request["team_lineup"]["seats"]["worker-1"] = {"credential_id": str(PROXY_KEY)}
    config = await started(JobSubmitRequest.model_validate(request))
    assert config["gateway_seats"]["worker-1"]["credential_id"] == str(PROXY_KEY)
    if fields:
        assert config["members"]["worker-1"].get("model", "sol") == "sol"
        frozen = config["launcher_inputs"]
        assert str(PROXY_KEY) not in json.dumps(frozen)
        assert frozen["members"]["worker-1"]["values"] == (
            {"model": "vendor/sol"} if "model" in fields else {"reasoning": "low"}
        )
    else:
        assert "launcher_inputs" not in config
        launch.session.refresh.assert_not_awaited()
