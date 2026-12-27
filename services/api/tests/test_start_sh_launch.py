"""Launching a team package from its own `start.sh`: who may, where, what is kept."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from test_gcpbatch_graded_in_place import SELECTION, STEPS, _serve, _settings
from test_gcpbatch_graded_in_place import TASK_TOML as SEPARATE_TOML

from ge_api.routers import jobs as jobs_router
from ge_api.schemas import JobSubmitRequest, SandboxSelection, StartShLaunchRequest
from ge_api.services import jobs as jobs_service
from ge_api.services import sandbox, team_submission
from ge_api.services.jobs import (
    JobSubmissionRefused,
    sandbox_columns,
    submit_task_job,
)
from ge_api.services.runs import runs_team
from ge_api.services.sandbox import resolve_sandbox
from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.config import MeterSettings
from ge_core.gcp_batch.manifest import GRADED_IN_PLACE
from ge_core.gcp_batch.start_sh import literal_start_sh_args
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

START_SH = {"team/launcher/start.sh": "#!/bin/sh\n"}
#: An image an ordinary gcpbatch launch refuses: a build from an unapproved source.
UNAPPROVED = {
    "environment/Dockerfile": "FROM registry.example/unapproved:1\n",
    "environment/docker-compose.yaml": "services:\n  main:\n    privileged: true\n",
}
#: Its verifier is separate, so an ordinary launch grades it on a second machine.
TASK_TOML = SEPARATE_TOML.read_text()
SHARED_TOML = 'version = "1.0"\n'


async def _resolve(selection: SandboxSelection | None) -> tuple[str, dict[str, object]]:
    """The lane and kwargs a start.sh launch of the served bundle records."""
    return await resolve_sandbox(
        selection,
        settings=_settings(),
        storage=object(),
        task=SimpleNamespace(task_id=None, archive_digest="sha256:a", org="o"),
        session=AsyncMock(),
        start_sh=True,
    )


async def test_images_our_grader_cannot_take_leave_the_grading_to_the_launcher(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """The launch is not refused: it builds on the run's machine and grades there."""
    _serve(monkeypatch, tmp_path, TASK_TOML, START_SH | UNAPPROVED)
    environment, kwargs = await _resolve(SELECTION)
    assert environment == "gcpbatch"
    assert kwargs[GRADED_IN_PLACE] is True
    assert "images" not in kwargs


async def test_a_task_our_grader_can_grade_freezes_that_graders_images(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Its verifier is separate and its images are mapped, as ordinary launches ask."""
    _serve(monkeypatch, tmp_path, TASK_TOML, START_SH)
    ordinary = await resolve_sandbox(
        SELECTION,
        settings=_settings(),
        storage=object(),
        task=SimpleNamespace(task_id=None, archive_digest="sha256:a", org="o"),
        session=AsyncMock(),
    )
    _, kwargs = await _resolve(SELECTION)
    assert GRADED_IN_PLACE not in kwargs
    assert kwargs["images"] == ordinary[1]["images"] != {}
    # The launcher still gets the room it starts its own containers in.
    assert kwargs["disk_gb"] == 100


@pytest.mark.parametrize("placement", ["site", "fallback", "in place"])
async def test_package_group_charges_the_existing_image_ledger(
    monkeypatch: pytest.MonkeyPatch, tmp_path, placement: str
) -> None:
    """Both package tasks contribute to one group ledger and keep their placement."""
    reference = "fixture-image:1"
    toml = (
        'version = "1.0"\n[environment]\ndocker_image="fixture-image:1"\n'
        '[verifier]\nenvironment_mode="separate"\n'
    )
    _serve(
        monkeypatch,
        tmp_path,
        toml if placement != "in place" else SHARED_TOML,
        START_SH,
    )
    if placement == "fallback":
        monkeypatch.setattr(
            sandbox, "registry_image_map", AsyncMock(return_value=({}, [reference]))
        )
    charges = []
    real_charge = sandbox._GroupImageBudget.charge

    def measure(ledger, work, references):
        """Retain the ledger that receives each completed task's measured cost."""
        real_charge(ledger, work, references)
        charges.append(ledger)

    monkeypatch.setattr(sandbox._GroupImageBudget, "charge", measure)
    results = await sandbox.resolve_run_group_sandboxes(
        SELECTION,
        settings=_settings(),
        storage=object(),
        tasks=[
            SimpleNamespace(task_id=None, archive_digest=f"sha256:{name}", org=name)
            for name in ("first", "second")
        ],
        session=AsyncMock(),
        start_sh=True,
    )

    for lane, kwargs in results:
        assert lane == "gcpbatch"
        assert bool(kwargs.get(GRADED_IN_PLACE)) is (placement != "site")
        assert ("images" in kwargs) is (placement == "site")
    assert len(charges) == 2 and charges[0] is charges[1]
    ledger = charges[0]
    if placement == "in place":
        assert ledger.work == ledger.bytes == 0 and not ledger.refs
    else:
        assert ledger.work > 0 and ledger.bytes > len(reference.encode())
        assert reference in ledger.refs
        if placement == "site":
            assert results[0][1]["images"][reference] in ledger.refs


async def test_package_group_stops_after_the_image_ledger_refuses(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """A group ledger refusal stops admission before opening the next package."""
    _serve(monkeypatch, tmp_path, TASK_TOML, START_SH)
    opened = Mock(wraps=sandbox.admission_view)
    monkeypatch.setattr(sandbox, "admission_view", opened)
    refuse = Mock(side_effect=JobSubmissionRefused("fixture group ledger refusal"))
    monkeypatch.setattr(sandbox._GroupImageBudget, "charge_task", refuse)

    with pytest.raises(JobSubmissionRefused, match="fixture group ledger refusal"):
        await sandbox.resolve_run_group_sandboxes(
            SELECTION,
            settings=_settings(),
            storage=object(),
            tasks=[
                SimpleNamespace(task_id=None, archive_digest=f"sha256:{name}", org=name)
                for name in ("first", "second")
            ],
            session=AsyncMock(),
            start_sh=True,
        )

    assert [invocation.args[1] for invocation in opened.call_args_list] == [
        "sha256:first",
        "sha256:first",
    ]
    refuse.assert_called_once()


@pytest.mark.parametrize("task_toml", [TASK_TOML + STEPS, SHARED_TOML])
async def test_a_task_harbor_cannot_regrade_is_graded_by_its_launcher(
    monkeypatch: pytest.MonkeyPatch, tmp_path, task_toml: str
) -> None:
    """Steps and a shared verifier need the machine the agents ran on."""
    _serve(monkeypatch, tmp_path, task_toml, START_SH)
    _, kwargs = await _resolve(SELECTION)
    assert kwargs[GRADED_IN_PLACE] is True
    assert "images" not in kwargs


@pytest.mark.parametrize(
    ("start_sh", "asked", "stored"),
    [(True, None, "STANDARD"), (True, "SPOT", "SPOT"), (False, None, None)],
)
async def test_a_launcher_gets_a_machine_that_is_never_rerun_unless_spot_is_asked(
    monkeypatch: pytest.MonkeyPatch, tmp_path, start_sh, asked, stored
) -> None:
    """Batch reruns a preempted SPOT task, which would pay for the whole team twice; an
    ordinary launch still stores nothing and takes the deployment's own default."""
    _serve(monkeypatch, tmp_path, TASK_TOML, START_SH)
    settings = _settings()
    settings.gcpbatch.provisioning_model = "SPOT"
    _, kwargs = await resolve_sandbox(
        SELECTION.model_copy(update={"provisioning_model": asked}),
        settings=settings,
        storage=object(),
        task=SimpleNamespace(task_id=None, archive_digest="sha256:a", org="o"),
        session=AsyncMock(),
        start_sh=start_sh,
    )
    assert sandbox_columns(kwargs)["sandbox_provisioning_model"] == stored


def _sized(size: str) -> str:
    """A task.toml whose environment declares *size*."""
    return f'version = "1.0"\n[environment]\n{size}\n'


@pytest.mark.parametrize(
    ("start_sh", "size", "asked", "machine", "disk"),
    [
        (True, "cpus = 2\nmemory_mb = 4096", {}, "e2-custom-8-16384", 100),
        (True, "", {}, "e2-custom-8-16384", 100),
        (
            True,
            "cpus = 2\nmemory_mb = 4096",
            {"machine_type": "e2-standard-4", "disk_gb": 60},
            "e2-standard-4",
            60,
        ),
        # More CPUs, or more memory alone, never gets fewer of the other than 8 and 16.
        (True, "cpus = 12\nmemory_mb = 4096", {}, "n2-standard-16", 100),
        (True, "cpus = 2\nmemory_mb = 40960", {}, "n2-highmem-8", 100),
        # Its GPU shape sets the machine, so no CPU type is named beside it.
        (True, 'gpus = 1\ngpu_types = ["T4"]', {}, None, 100),
        (False, "cpus = 2\nmemory_mb = 4096", {}, None, None),
    ],
)
async def test_a_launcher_that_names_no_machine_gets_room_for_what_it_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path, start_sh, size, asked, machine, disk
) -> None:
    """task.toml sizes the task's containers and not the launcher's agents, so it can
    raise the machine and never lower it; a named one and an ordinary launch stay."""
    _serve(monkeypatch, tmp_path, _sized(size), START_SH)
    _, kwargs = await resolve_sandbox(
        SELECTION.model_copy(update=asked),
        settings=_settings(),
        storage=object(),
        task=SimpleNamespace(task_id=None, archive_digest="sha256:a", org="o"),
        session=AsyncMock(),
        start_sh=start_sh,
    )
    columns = sandbox_columns(kwargs)
    assert columns["sandbox_machine_type"] == machine
    assert columns["sandbox_disk_gib"] == disk


async def test_a_version_without_a_start_sh_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Refused at submit, before a machine starts for nothing."""
    _serve(monkeypatch, tmp_path, TASK_TOML)
    with pytest.raises(JobSubmissionRefused, match=r"no start\.sh"):
        await _resolve(SELECTION)


@pytest.mark.parametrize("selection", [None, SandboxSelection(provider="docker")])
async def test_only_gcpbatch_runs_a_start_sh(
    monkeypatch: pytest.MonkeyPatch, tmp_path, selection: SandboxSelection | None
) -> None:
    """No other lane gives the launcher a machine of its own."""
    _serve(monkeypatch, tmp_path, TASK_TOML, START_SH)
    with pytest.raises(JobSubmissionRefused, match="gcpbatch only"):
        await _resolve(selection)


def _body(**changes: object) -> JobSubmitRequest:
    """A start.sh launch request."""
    return JobSubmitRequest.model_validate(
        {
            "task_id": str(uuid4()),
            "agents": ["team-harness"],
            "sandbox": {"provider": "gcpbatch"},
            "start_sh": {"args": ["--preflight"]},
        }
        | changes
    )


@pytest.mark.parametrize(
    ("user", "admin", "allowed"),
    [("author", False, True), ("other", False, False), ("boss", True, False)],
)
async def test_only_the_person_who_added_the_version_may_launch_it(
    monkeypatch: pytest.MonkeyPatch, user: str, admin: bool, allowed: bool
) -> None:
    """The launcher drives the machine's Docker, so not even an admin may."""
    subject = SimpleNamespace(
        task_id=uuid4(), archive_digest="sha256:a", contributor_id="author"
    )
    reached = AsyncMock(side_effect=JobSubmissionRefused("reached the sandbox"))
    monkeypatch.setattr(
        jobs_router, "_submitted_subject", AsyncMock(return_value=subject)
    )
    monkeypatch.setattr(jobs_router, "refresh_missing_picks", AsyncMock())
    monkeypatch.setattr(jobs_router, "ModelAdmission", Mock(return_value=AsyncMock()))
    monkeypatch.setattr(jobs_router, "launch_overlay_record", AsyncMock())
    monkeypatch.setattr(
        jobs_router, "CredentialPreflight", Mock(return_value=AsyncMock())
    )
    monkeypatch.setattr(jobs_router, "freeze_launch_versions", AsyncMock())
    monkeypatch.setattr(jobs_router, "resolve_sandbox", reached)
    with pytest.raises(HTTPException) as refused:
        await jobs_router.create_job(
            principal=Principal(
                user_id=user, role=Role.ADMIN if admin else Role.CONTRIBUTOR
            ),
            session=AsyncMock(),
            services=Mock(),
            settings=Mock(),
            catalogs=Mock(),
            harness_registry=Mock(),
            body=_body(),
            image_publisher=Mock(),
            image_liveness=Mock(),
        )
    assert refused.value.status_code == 409
    if allowed:
        assert refused.value.detail == "reached the sandbox"
        assert reached.await_args.kwargs["start_sh"] is True
    else:
        assert "only the person who added" in refused.value.detail
        reached.assert_not_awaited()


async def test_the_route_stores_what_the_grading_choice_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The judge of the ordinary fields reaches the choice and the job's own rows."""
    login, task = uuid4(), SimpleNamespace(archive_digest="a", contributor_id="author")
    judge = {"REWARDKIT_JUDGE": "claude-code"}
    chosen = AsyncMock(return_value=({"args": [], "env": {"X": 1}}, {"images": {}}))
    submitted = AsyncMock(side_effect=JobSubmissionRefused("submitted"))
    for name, value in {
        "_submitted_subject": AsyncMock(return_value=task),
        "refresh_missing_picks": AsyncMock(),
        "ModelAdmission": Mock(return_value=AsyncMock()),
        "launch_overlay_record": AsyncMock(),
        "CredentialPreflight": Mock(return_value=AsyncMock()),
        "freeze_launch_versions": AsyncMock(),
        "resolve_sandbox": AsyncMock(return_value=("gcpbatch", {"images": {"a": "b"}})),
        "remote_lane_reasons": AsyncMock(return_value=[]),
        "read_task_continuation": AsyncMock(),
        "gateway_when_reachable": Mock(),
        "may_spend_owner_keys": Mock(),
        "submit_task_job": submitted,
    }.items():
        monkeypatch.setattr(jobs_router, name, value)
    monkeypatch.setattr(team_submission, "start_sh_grading", chosen)
    services = Mock()
    services.settings.runner.lane_refusal.return_value = None
    with pytest.raises(HTTPException, match="submitted"):
        await jobs_router.create_job(
            principal=Principal(user_id="author", role=Role.CONTRIBUTOR),
            session=AsyncMock(),
            services=services,
            settings=Mock(),
            catalogs=Mock(),
            harness_registry=Mock(),
            body=_body(start_sh={}, env=judge, judge_credential_id=str(login)),
            image_publisher=Mock(),
            image_liveness=Mock(),
        )
    assert chosen.await_args.args[2:] == (
        task,
        {"args": [], "env": {}},
        {"images": {"a": "b"}},
    )
    assert chosen.await_args.kwargs == {
        "judge": judge,
        "judge_credential_id": login,
        "user_id": "author",
    }
    job = submitted.await_args.kwargs
    assert job["start_sh"] == {"args": [], "env": {"X": 1}}
    assert job["environment_kwargs"] == {"images": {}}
    assert (job["env"], job["judge_credential_id"]) == (judge, login)


@pytest.mark.parametrize(
    "changes",
    [
        {"agents": ["oracle"]},
        {"n_attempts": 2},
        {"models": ["m"]},
        {"credential_id": str(uuid4())},
        {"start_sh": {"args": [], "shell": "x"}},
        {"start_sh": {"args": None}},
        {"start_sh": {"args": [], "literal_args": None}},
    ],
)
def test_the_request_refuses_what_a_launcher_would_ignore(
    changes: dict[str, object],
) -> None:
    """A model, a key or a second round would be dropped without a word."""
    with pytest.raises(ValidationError):
        _body(**changes)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({}, {"args": [], "env": {}}),
        ({"args": []}, {"args": [], "env": {}}),
        ({"args": [], "literal_args": False}, {"args": [], "env": {}}),
        (
            {"args": [], "literal_args": True},
            {"args": [], "literal_args": True, "env": {}},
        ),
        (
            {"args": ["--group", "one two", "", "λ"]},
            {"args": ["--group", "one two", "", "λ"], "env": {}},
        ),
    ],
    ids=[
        "omitted",
        "old-empty-client",
        "false-and-empty",
        "true-and-empty",
        "nonempty",
    ],
)
def test_start_sh_request_serialization_keeps_false_out_and_keeps_true(
    payload: dict[str, object], expected: dict[str, object]
) -> None:
    """Default/false `literal_args` is omitted; `literal_args=True` is kept."""
    req = StartShLaunchRequest.model_validate(payload)
    assert req.model_dump() == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"args": []}, {"args": [], "env": {}}),
        (
            {"args": [], "literal_args": True},
            {"args": [], "literal_args": True, "env": {}},
        ),
    ],
    ids=["old-empty-client", "true-and-empty"],
)
async def test_the_route_forwards_start_sh_literal_args_to_grading(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, object],
    expected: dict[str, object],
) -> None:
    """Old `args: []` omits `literal_args`; opt-in `literal_args: True` forwards it."""
    task = SimpleNamespace(archive_digest="a", contributor_id="author")
    chosen = AsyncMock(return_value=(expected, {}))
    submitted = AsyncMock(side_effect=JobSubmissionRefused("submitted"))
    for name, value in {
        "_submitted_subject": AsyncMock(return_value=task),
        "refresh_missing_picks": AsyncMock(),
        "ModelAdmission": Mock(return_value=AsyncMock()),
        "launch_overlay_record": AsyncMock(),
        "CredentialPreflight": Mock(return_value=AsyncMock()),
        "freeze_launch_versions": AsyncMock(),
        "resolve_sandbox": AsyncMock(return_value=("gcpbatch", {"images": {"a": "b"}})),
        "remote_lane_reasons": AsyncMock(return_value=[]),
        "read_task_continuation": AsyncMock(),
        "gateway_when_reachable": Mock(),
        "may_spend_owner_keys": Mock(),
        "submit_task_job": submitted,
    }.items():
        monkeypatch.setattr(jobs_router, name, value)
    monkeypatch.setattr(team_submission, "start_sh_grading", chosen)
    services = Mock()
    services.settings.runner.lane_refusal.return_value = None
    with pytest.raises(HTTPException, match="submitted"):
        await jobs_router.create_job(
            principal=Principal(user_id="author", role=Role.CONTRIBUTOR),
            session=AsyncMock(),
            services=services,
            settings=Mock(),
            catalogs=Mock(),
            harness_registry=Mock(),
            body=_body(start_sh=payload),
            image_publisher=Mock(),
            image_liveness=Mock(),
        )
    assert chosen.await_args.args[3] == expected


def test_the_request_takes_a_judge_as_an_ordinary_launch_does() -> None:
    """Our own grader sees both, so neither is dropped."""
    login = uuid4()
    body = _body(judge_credential_id=str(login), env={"REWARDKIT_JUDGE": "claude-code"})
    assert body.judge_credential_id == login
    assert body.env.as_mapping() == {"REWARDKIT_JUDGE": "claude-code"}


def test_a_request_with_picked_names_dumps_as_the_job_rows_json() -> None:
    """The submit stores `model_dump()` in a JSON column, which holds no UUID object."""
    env = {
        "KEY": {"credential": str(uuid4()), "part": "address"},
        "JUDGE": {"value": "claude-code"},
    }
    body = _body(start_sh={"env": env})
    assert body.start_sh is not None
    assert json.loads(json.dumps(body.start_sh.model_dump())) == {
        "args": [],
        "env": env,
    }


@pytest.mark.parametrize(
    "start_sh",
    [{"args": ["--preflight"]}, {"args": [], "env": {}, "literal_args": True}, None],
)
async def test_the_job_keeps_the_arguments_only_when_asked(
    start_sh: dict[str, object] | None,
) -> None:
    """The stored config carries the key for the run's machine; off by default."""
    session = SimpleNamespace(
        get=AsyncMock(return_value=None),
        scalar=AsyncMock(return_value=None),
        scalars=AsyncMock(return_value=[]),
        execute=AsyncMock(return_value=SimpleNamespace()),
        add=Mock(),
        flush=AsyncMock(return_value=None),
    )
    task = SimpleNamespace(
        task_id=uuid4(),
        archive_digest="sha256:" + "a" * 64,
        digest="sha256:" + "b" * 64,
        org="dev",
    )
    job = await submit_task_job(
        session,  # type: ignore[arg-type]
        task,  # type: ignore[arg-type]
        meter=NoopCostMeter(MeterSettings(default_max_job_usd=10.0)),
        model_catalogs=(),
        agents=["team-harness"],
        submitted_by="author",
        environment="gcpbatch",
        may_spend_owner_keys=False,
        start_sh=start_sh,
    )
    assert job.harbor_job_config.get("start_sh") == start_sh
    assert job.harbor_job_config["agents"] == [{"name": "team-harness"}]


@pytest.mark.parametrize(
    ("stored_start_sh", "in_place", "expected_literal"),
    [
        ({"args": [], "env": {}}, False, None),
        ({"args": [], "env": {}, "literal_args": True}, True, []),
        ({"args": ["--preflight"], "env": {}}, True, ["--preflight"]),
    ],
    ids=["legacy-omitted", "explicit-empty", "nonempty"],
)
async def test_retry_agent_job_preserves_legacy_and_explicit_start_sh_args(
    monkeypatch: pytest.MonkeyPatch,
    stored_start_sh: dict[str, object],
    in_place: bool,
    expected_literal: list[str] | None,
) -> None:
    """Retrying a failed start.sh job keeps legacy default and literal arg modes."""
    source = MagicMock()
    source.job_id = UUID(int=2)
    source.kind = jobs_service.HARBOR_RUN_KIND
    source.submitted_by = "alice"
    source.organization_id = UUID(int=1)
    source.purged_at = None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_retryable = True
    source.retry_of_trial_id = None
    source.task_id = UUID(int=3)
    source.model_route = None
    source.gateway_route = None
    source.environment = "gcpbatch"
    source.credentials = []
    source.env = []
    source.sandbox_gpus = []
    source.sandbox_graded_in_place = in_place
    source.harbor_job_config = {
        "agents": [{"name": "team-harness"}],
        "start_sh": stored_start_sh,
    }
    session = MagicMock()
    session.get = AsyncMock(return_value=None)
    task = SimpleNamespace(task_id=source.task_id, contributor_id="alice")
    session.scalar = AsyncMock(side_effect=[False, source, None, task, UUID(int=1)])
    session.flush = AsyncMock()
    constructor = MagicMock(return_value=SimpleNamespace(job_id=UUID(int=4)))

    async def images(*_args: object) -> tuple[list[object], dict[str, object]]:
        """Replace the row constructor after SELECT statements are built."""
        monkeypatch.setattr(jobs_service, "JobSubmission", constructor)
        return [], {}

    monkeypatch.setattr(
        jobs_service, "select_credentials_for_job", AsyncMock(return_value={})
    )
    monkeypatch.setattr(jobs_service, "runnable_to", lambda _principal: True)
    monkeypatch.setattr(
        jobs_service, "validate_models_for_selected_credential", AsyncMock()
    )
    monkeypatch.setattr(
        jobs_service, "_lock_retry_scope_and_refuse_active", AsyncMock()
    )
    monkeypatch.setattr(jobs_service, "enforce_ceiling", AsyncMock())
    monkeypatch.setattr(
        jobs_service, "_retry_gateway_route", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(jobs_service, "replacement_images", images)
    monkeypatch.setattr(
        jobs_service, "admit_launch", AsyncMock(return_value=UUID(int=1))
    )

    await jobs_service.retry_agent_job(
        session,
        source.job_id,
        meter=MagicMock(),
        principal=SimpleNamespace(user_id="alice"),
        may_spend_owner_keys=False,
    )
    cloned = constructor.call_args.kwargs["harbor_job_config"]["start_sh"]
    assert cloned == stored_start_sh
    assert constructor.call_args.kwargs["sandbox_graded_in_place"] is in_place
    assert literal_start_sh_args(cloned) == expected_literal


def test_only_a_lineup_of_ours_makes_a_team_run() -> None:
    """Both jobs name `team-harness`; the launcher's has no lineup row to look for."""
    ours = {"agents": [{"name": "team-harness"}]}
    assert runs_team(ours)
    assert not runs_team(ours | {"start_sh": {"args": []}})
    assert not runs_team(ours | {"start_sh": {"args": [], "literal_args": True}})
