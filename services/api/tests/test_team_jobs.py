"""`POST /jobs` runs one team lineup of one task, and its failed job runs it again."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from test_team_run_groups import (
    ALICE,
    GRID,
    JUDGE_KEY,
    LEAD_KEY,
    TASK_ID,
    TEAM,
    WORKER_KEY,
    Recorder,
    RetrySession,
    _columns,
)

from ge_api.db.tables import (
    JobSeatCredential,
    JobSubmission,
    JobTeamLineup,
    JobTeamSeat,
    Task,
)
from ge_api.routers import jobs as router
from ge_api.schemas import JobSubmitRequest
from ge_api.services import jobs as jobs_service
from ge_api.services import run_group_lanes, team_submission
from ge_api.services.credentials import CredentialNotFound, CredentialUnusable
from ge_core.models.credential import CredentialRole
from ge_core.ports.meter import SpendRefused
from ge_core.ports.runner import RunStatus

ORGANIZATION = UUID(int=31)
JUDGE = "openrouter/anthropic/claude-sonnet-4.5"
KEYS = {"lead": str(LEAD_KEY), "worker-1": str(WORKER_KEY)}
SELF_HOSTED = "sh-0a1b2c3d-qwen2.5-7b-instruct"


def _body(lineup: dict[str, Any] | None = None, **fields: Any) -> JobSubmitRequest:
    """One team launch of one task, with the authored lineup unless told otherwise."""
    return JobSubmitRequest.model_validate(
        {
            "task_id": str(TASK_ID),
            "team_lineup": lineup or {"authored": True},
            "sandbox": {"provider": "gcpbatch"},
            "env": {"REWARDKIT_JUDGE": JUDGE},
            "judge_credential_id": str(JUDGE_KEY),
            **fields,
        }
    )


class Launch:
    """The route `POST /jobs` with a recording session and nothing outside it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Turn the lane flag on and stand in for storage, keys, prices and the lane."""
        digest = "sha256:" + "a" * 64
        self.task = Task(
            task_id=TASK_ID, digest=digest, archive_digest=digest, org="o", name="n"
        )
        self.session: Any = Recorder()
        self.session.scalar = AsyncMock(return_value=self.task)
        self.admission: Any = AsyncMock(return_value={})
        self.admission.select = AsyncMock(
            return_value={
                CredentialRole.JUDGE: SimpleNamespace(credential_id=JUDGE_KEY)
            }
        )
        self.preflight = AsyncMock()
        self.services: Any = SimpleNamespace(
            settings=SimpleNamespace(
                harness_versions_enabled=False,
                cheaperinference_byok_enabled=False,
                is_local_environment=False,
                secrets=SimpleNamespace(live_probe=False),
                runner=SimpleNamespace(
                    environment=SimpleNamespace(value="gke"),
                    lane_refusal=lambda _lane: None,
                ),
            ),
            storage=MagicMock(),
            secrets=MagicMock(),
            meter=MagicMock(),
            gateway_route_lifecycle=None,
        )
        monkeypatch.setattr(
            run_group_lanes,
            "EXECUTION_LANES",
            tuple(
                replace(lane, supports_team_harness=True)
                for lane in run_group_lanes.EXECUTION_LANES
            ),
        )
        prime = SimpleNamespace(prime=AsyncMock(return_value=self.admission))
        for name, value in {
            "ModelAdmission": lambda: prime,
            "CredentialPreflight": lambda *_, **__: self.preflight,
            "resolve_sandbox": AsyncMock(return_value=("gcpbatch", {})),
            "remote_lane_reasons": AsyncMock(return_value=[]),
            "read_task_continuation": AsyncMock(return_value=None),
            "_read": AsyncMock(side_effect=lambda _session, job, _principal: job),
        }.items():
            monkeypatch.setattr(router, name, value)
        self.ceiling: Any = AsyncMock()
        for name, value in {
            "read_bundle_files": AsyncMock(return_value={"task.toml": TEAM}),
            "require_judge_key": MagicMock(),
            "assert_usable_for_run": AsyncMock(),
            # Neither authored CLI has a key kind here; loading the roster is slow.
            "credential_requirements_for_agents": lambda agents: [None for _ in agents],
            "enforce_ceiling": self.ceiling,
            "admit_launch": AsyncMock(return_value=ORGANIZATION),
        }.items():
            monkeypatch.setattr(team_submission, name, value, raising=False)

    async def submit(self, body: JobSubmitRequest) -> JobSubmission:
        """Call the route as FastAPI does and return the job it answered with."""
        job: Any = await router.create_job(
            principal=ALICE,
            session=self.session,
            services=self.services,
            settings=SimpleNamespace(  # type: ignore[arg-type]
                credential_model_catalogs=[],
                job_estimated_tokens_per_trial=1_000_000,
                job_blended_usd_per_million_tokens=2.0,
            ),
            catalogs=SimpleNamespace(provider_for_harness=lambda _name: None),  # type: ignore[arg-type]
            harness_registry=MagicMock(),
            body=body,
            image_publisher=MagicMock(),
            image_liveness=MagicMock(),
        )
        return job


@pytest.fixture
def launch(monkeypatch: pytest.MonkeyPatch) -> Launch:
    """A launch on a lane that runs teams."""
    return Launch(monkeypatch)


async def test_a_job_freezes_its_one_lineup(launch: Launch) -> None:
    """The authored team becomes one pending job priced at one trial per seat, with
    its lineup, its three seats, their named keys and its judge."""
    job = await launch.submit(_body(profile_credentials=KEYS))
    assert launch.session.of(JobSubmission) == [job]
    assert (job.status, job.task_id, job.submitted_by) == (
        RunStatus.PENDING,
        TASK_ID,
        "alice",
    )
    assert job.organization_id == ORGANIZATION
    assert job.estimated_usd == 6.0
    assert job.harbor_job_config["agents"] == [{"name": "team-harness"}]
    assert job.harbor_job_config["n_attempts"] == 1
    assert [(c.role, c.credential_id) for c in job.credentials] == [
        (CredentialRole.JUDGE, JUDGE_KEY)
    ]
    [lineup] = launch.session.of(JobTeamLineup)
    assert (lineup.job_id, lineup.n_seats) == (job.job_id, 3)
    assert lineup.source_task_digest == launch.task.digest
    assert [(s.seat_name, s.model) for s in launch.session.of(JobTeamSeat)] == [
        ("lead", "opus"),
        ("worker-1", "sol"),
        ("worker-2", "sol"),
    ]
    assert {
        (k.job_id, k.seat_name, k.credential_id)
        for k in launch.session.of(JobSeatCredential)
    } == {(job.job_id, "lead", LEAD_KEY), (job.job_id, "worker-1", WORKER_KEY)}


@pytest.mark.parametrize("lane", ["docker", "gcpbatch", None], ids=str)
async def test_an_unready_lane_refuses_before_anything_runs(
    monkeypatch: pytest.MonkeyPatch, lane: str | None
) -> None:
    """No lane runs teams yet: the route answers 409 before a version refresh, a task
    read, a key probe or a row. A launch naming no lane takes the runner's, here gke."""
    lanes = run_group_lanes.EXECUTION_LANES
    launch = Launch(monkeypatch)
    monkeypatch.setattr(run_group_lanes, "EXECUTION_LANES", lanes)
    refresh = AsyncMock()
    monkeypatch.setattr(router, "refresh_missing_picks", refresh)
    body = _body(sandbox={"provider": lane} if lane else None)
    with pytest.raises(HTTPException, match="cannot run team lineups") as refused:
        await launch.submit(body)
    assert refused.value.status_code == 409
    assert f"the {lane or 'gke'} lane" in refused.value.detail
    refresh.assert_not_awaited()
    launch.session.scalar.assert_not_awaited()
    launch.preflight.assert_not_awaited()
    assert launch.session.rows == []


async def test_more_than_one_lineup_goes_to_a_run_group(launch: Launch) -> None:
    """A job is one trial, so a grid is refused by its size and pointed to the route
    that runs it."""
    with pytest.raises(HTTPException, match="not 6; .*POST /run-groups") as refused:
        await launch.submit(_body(GRID))
    assert refused.value.status_code == 409
    assert launch.session.rows == []


@pytest.mark.parametrize(
    "fields, message",
    [
        ({"n_attempts": 2}, "one round; launch more through POST /run-groups"),
        ({"agents": ["codex"]}, "cannot be combined with agents"),
        ({"credential_id": str(LEAD_KEY)}, "cannot be combined with credential_id"),
        ({"gateway": "litellm"}, "cannot be combined with gateway"),
        ({"compaction": {"codex": True}}, "cannot be combined with compaction"),
        ({"estimated_usd": 3}, "cannot be combined with estimated_usd"),
        ({"team": {"budget_usd": 1}}, "cannot be combined with team"),
        (
            {
                "task_id": None,
                "draft_id": str(UUID(int=5)),
                "expected_revision_id": str(UUID(int=6)),
            },
            "cannot be combined with draft_id",
        ),
        ({"team_lineup": None, "agents": ["codex"]}, "needs a team_lineup"),
        (
            {"team_lineup": {"seats": {"lead": {"credential_id": str(LEAD_KEY)}}}},
            "names its own credential_id",
        ),
    ],
)
def test_a_team_job_takes_no_other_shape(fields: dict[str, Any], message: str) -> None:
    """More rounds, a draft, a single agent's field, or keys with nothing to key."""
    with pytest.raises(ValidationError, match=message):
        _body(profile_credentials=KEYS, **fields)


async def test_a_judge_on_the_platform_gateway_is_refused(launch: Launch) -> None:
    """Such a judge rides its run's agent route, which a team job does not have."""
    body = _body(
        env={"REWARDKIT_JUDGE": "openai/cheaperinference/m"}, judge_credential_id=None
    )
    with pytest.raises(HTTPException, match="needs a platform gateway") as refused:
        await launch.submit(body)
    assert refused.value.status_code == 409
    assert launch.session.rows == []


async def test_a_seat_key_that_cannot_run_refuses_by_seat(
    monkeypatch: pytest.MonkeyPatch, launch: Launch
) -> None:
    """A revoked key stops the launch and names the seat that asked for it."""

    async def usable(_session: Any, *, credential_id: UUID, user_id: str) -> None:
        """Only the worker's key is dead."""
        if credential_id == WORKER_KEY:
            raise CredentialUnusable("agent credential is revoked")

    monkeypatch.setattr(team_submission, "assert_usable_for_run", usable)
    with pytest.raises(HTTPException, match="seat 'worker-1': .* revoked") as refused:
        await launch.submit(_body(profile_credentials=KEYS))
    assert refused.value.status_code == 409
    assert launch.session.rows == []


async def test_a_gateway_seat_is_the_owners_to_launch(
    monkeypatch: pytest.MonkeyPatch, launch: Launch
) -> None:
    """A gateway seat with no key of its own would spend the owner's, so another
    person's launch is refused."""
    launch.services.gateway_route_lifecycle = MagicMock()
    intent = SimpleNamespace(
        plan=SimpleNamespace(gateway_model="openrouter/m"), deployment_alias=None
    )
    monkeypatch.setattr(
        team_submission, "_platform_gateway_intent", lambda *_, **__: intent
    )
    with pytest.raises(HTTPException, match="seat 'lead': .*the owner's own"):
        await launch.submit(_body({"seats": {"lead": GATEWAY_SEAT}}))
    assert launch.session.rows == []


async def test_every_key_is_probed_for_the_run_before_the_lock(
    monkeypatch: pytest.MonkeyPatch, launch: Launch
) -> None:
    """A key refresh locks its row from another connection, so each seat's and the
    judge's key is covered for the declared run before this launch locks or writes."""
    order: list[str] = []
    monkeypatch.setattr(team_submission, "_declared_run_seconds", lambda _task: 90.0)
    launch.preflight.side_effect = lambda *_, **__: order.append("keys")
    monkeypatch.setattr(
        team_submission,
        "_lock_submission_scope",
        AsyncMock(side_effect=lambda *_, **__: order.append("lock")),
    )
    await launch.submit(_body(profile_credentials=KEYS))
    named, covered = launch.preflight.await_args_list
    assert set(named.args[0]) == {None, LEAD_KEY, WORKER_KEY, JUDGE_KEY}
    assert set(covered.args[0]) == {LEAD_KEY, WORKER_KEY, JUDGE_KEY}
    assert covered.kwargs == {"run_seconds": 90.0}
    assert order == ["keys", "keys", "lock"]


async def test_a_launch_over_the_ceiling_writes_nothing(launch: Launch) -> None:
    """The estimate of every model-backed seat is checked before the job is written."""
    launch.ceiling.side_effect = SpendRefused(
        SimpleNamespace(reason="over the ceiling")  # type: ignore[arg-type]
    )
    with pytest.raises(HTTPException, match="over the ceiling") as refused:
        await launch.submit(_body())
    assert refused.value.status_code == 402
    assert launch.ceiling.await_args.kwargs["estimated_usd"] == 6.0
    assert launch.session.rows == []


def _replay(launch: Launch, job: JobSubmission) -> None:
    """Let the next launch find *job* still active, with the rows it wrote."""
    written = launch.session
    launch.session = RetrySession(written, [launch.task, launch.task])
    stored = launch.session.scalars.side_effect

    async def select(statement: Any) -> list[Any]:
        """The active job, else the rows the statement names."""
        kind = statement.column_descriptions[0]["entity"]
        return [job] if kind is JobSubmission else await stored(statement)

    launch.session.scalars = AsyncMock(side_effect=select)


SEAT = {
    "harness": "codex",
    "provider_model_id": "openai/sol",
    "credential_id": str(LEAD_KEY),
}
GATEWAY_SEAT = {"harness": "codex", "provider_model_id": "m", "gateway": "litellm"}


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch, launch: Launch) -> dict[str, str]:
    """Catalog seats pass admission; the returned map is the newest release of each."""
    newest = {"codex": "1.0.0"}
    monkeypatch.setattr(
        team_submission.TeamLaunch, "_catalog_options", AsyncMock(return_value={})
    )

    async def freeze(*_: Any, requested: Any, **__: Any) -> dict[str, str]:
        """Each pick, else the newest release."""
        return {**newest, **requested}

    monkeypatch.setattr(router, "freeze_launch_versions", freeze)
    monkeypatch.setattr(router, "refresh_missing_picks", AsyncMock())
    return newest


async def test_the_same_launch_answers_with_its_active_job(
    launch: Launch, catalog: dict[str, str]
) -> None:
    """A repeated launch returns the running job, spends nothing again, and keeps the
    release that job froze even after a newer one came out."""
    body = _body({"seats": {"lead": SEAT}})
    job = await launch.submit(body)
    assert [s.harness_version for s in launch.session.of(JobTeamSeat)] == [
        "1.0.0",
        None,
        None,
    ]
    catalog["codex"] = "2.0.0"
    _replay(launch, job)
    launch.ceiling.reset_mock()
    assert await launch.submit(body) is job
    assert launch.session.rows == []
    launch.ceiling.assert_not_awaited()


@pytest.mark.parametrize(
    "other, field",
    [
        ({"team_lineup": {"authored": True}}, "team lineup"),
        (
            {
                "team_lineup": {
                    "seats": {"lead": {**SEAT, "credential_id": str(WORKER_KEY)}}
                }
            },
            "team lineup",
        ),
        ({"harness_versions": {"codex": "2.0.0"}}, "team lineup"),
        ({"env": {"REWARDKIT_JUDGE": JUDGE + "-other"}}, "env"),
    ],
    ids=["lineup", "seat key", "picked release", "judge"],
)
async def test_another_launch_does_not_answer_with_the_active_job(
    launch: Launch, catalog: dict[str, str], other: dict[str, Any], field: str
) -> None:
    """While one lineup runs, a different one is refused by what differs."""
    first = {"team_lineup": {"seats": {"lead": SEAT}}}
    job = await launch.submit(_body(**first))
    _replay(launch, job)
    with pytest.raises(HTTPException) as refused:
        await launch.submit(_body(**{**first, **other}))
    assert refused.value.detail == f"active job has incompatible intent: {field}"
    assert launch.session.rows == []


async def test_a_profile_key_is_part_of_the_launch(launch: Launch) -> None:
    """A profile's key moves no lineup digest, so the replay compares it itself."""
    job = await launch.submit(_body(profile_credentials=KEYS))
    _replay(launch, job)
    with pytest.raises(HTTPException, match="incompatible intent: team lineup$"):
        await launch.submit(_body(profile_credentials={"lead": str(LEAD_KEY)}))


def _retried(
    monkeypatch: pytest.MonkeyPatch, launch: Launch, source: JobSubmission
) -> RetrySession:
    """Fail *source*'s agent and stand in for what an ungrouped retry reads."""
    source.status, source.failure_stage = RunStatus.FAILED, "agent"
    source.failure_retryable, source.attempts = True, 3
    source.external_ref, source.last_error = "vm-1", "agent died"
    session = RetrySession(launch.session, [False, source, None, launch.task])
    judge = SimpleNamespace(credential_id=JUDGE_KEY)
    for name, value in {
        "select_credentials_for_job": AsyncMock(
            return_value={CredentialRole.JUDGE: judge}
        ),
        "raw_judge_credential_refusal": lambda *_, **__: None,
        "_subject_admits_raw_judge": lambda *_: True,
        "_lock_retry_scope_and_refuse_active": AsyncMock(),
        "retry_organization": AsyncMock(return_value=None),
        "admit_launch": AsyncMock(return_value=ORGANIZATION),
        "enforce_ceiling": AsyncMock(),
        "replacement_images": AsyncMock(return_value=([], {})),
    }.items():
        monkeypatch.setattr(jobs_service, name, value)
    monkeypatch.setattr(team_submission, "reresolve_for_retry", AsyncMock())
    return session


async def _retry(launch: Launch, session: RetrySession, source: JobSubmission) -> Any:
    """Press Retry on *source* through its route."""
    return await router.retry_agent(
        principal=ALICE,
        session=session,
        services=launch.services,
        settings=SimpleNamespace(  # type: ignore[arg-type]
            credential_model_catalogs=[], job_estimated_tokens_per_trial=1_000_000
        ),
        catalogs=None,  # type: ignore[arg-type]
        job_id=source.job_id,
    )


async def test_a_retry_runs_the_exact_team_with_fresh_state(
    monkeypatch: pytest.MonkeyPatch, launch: Launch
) -> None:
    """A failed team job's retry is a new pending job with the same lineup, seats, seat
    keys and judge, and nothing of the failed one's state."""
    source = await launch.submit(_body(profile_credentials=KEYS))
    launch.services.model_gateway = None
    session = _retried(monkeypatch, launch, source)
    new = await _retry(launch, session, source)
    assert session.of(JobSubmission) == [new]
    assert new.job_id != source.job_id
    assert (new.status, new.retry_of_job_id) == (RunStatus.PENDING, source.job_id)
    assert (new.external_ref, new.last_error, new.attempts) == (None,) * 3
    assert new.harbor_job_config == source.harbor_job_config
    env = {row.name: row.value for row in new.env}
    assert env == {row.name: row.value for row in source.env}
    assert env["REWARDKIT_JUDGE"] == JUDGE
    assert [(c.role, c.credential_id) for c in new.credentials] == [
        (CredentialRole.JUDGE, JUDGE_KEY)
    ]
    for kind, count in ((JobTeamLineup, 1), (JobTeamSeat, 3), (JobSeatCredential, 2)):
        before, after = launch.session.of(kind), session.of(kind)
        assert {row.job_id for row in after} == {new.job_id}
        assert len(after) == count
        assert [_columns(row, "job_id") for row in after] == [
            _columns(row, "job_id") for row in before
        ]


@pytest.mark.parametrize(
    "error, message",
    [
        (CredentialNotFound("gone"), "seat 'worker-1': the original credential is un"),
        (CredentialUnusable("agent credential is revoked"), "seat 'worker-1': agent"),
    ],
)
async def test_a_retry_names_the_seat_whose_key_is_gone(
    monkeypatch: pytest.MonkeyPatch, launch: Launch, error: Exception, message: str
) -> None:
    """A deleted key is only revoked, so its seat is still named; the seat never runs
    without the key it launched on."""
    source = await launch.submit(_body(profile_credentials=KEYS))
    launch.services.model_gateway = None
    session = _retried(monkeypatch, launch, source)

    async def reresolve(*_: Any, bindings: Any, **__: Any) -> None:
        """Fail for the worker's key only."""
        if any(key == WORKER_KEY for _, key in bindings):
            raise error

    monkeypatch.setattr(team_submission, "reresolve_for_retry", reresolve)
    with pytest.raises(HTTPException, match=message) as refused:
        await _retry(launch, session, source)
    assert refused.value.status_code == 409
    assert session.rows == []


@pytest.mark.parametrize(
    "seat, refused",
    [
        (GATEWAY_SEAT, True),
        ({**GATEWAY_SEAT, "credential_id": str(LEAD_KEY)}, False),
        ({**GATEWAY_SEAT, "provider_model_id": SELF_HOSTED}, False),
        (SEAT, False),
    ],
    ids=["owner's keys", "own key", "self-hosted", "no gateway"],
)
async def test_only_the_owner_retries_a_seat_on_the_owners_keys(
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,
    catalog: dict[str, str],
    seat: dict[str, Any],
    refused: bool,
) -> None:
    """A gateway seat with no key of its own would spend the owner's again; one on the
    caller's key or a self-hosted model would not."""
    source = await launch.submit(_body({"seats": {"lead": seat}}))
    launch.services.model_gateway = None
    session = _retried(monkeypatch, launch, source)
    if not refused:
        assert (await _retry(launch, session, source)).retry_of_job_id == source.job_id
        return
    with pytest.raises(HTTPException, match="the owner's own") as answer:
        await _retry(launch, session, source)
    assert answer.value.status_code == 409
    assert session.rows == []


def _single_agent(launch: Launch, monkeypatch: pytest.MonkeyPatch) -> None:
    """Let `submit_task_job` run too: no gateway, and its spend checks pass."""
    launch.services.model_gateway = None
    launch.services.settings.meter = SimpleNamespace(
        cloud_unreachable_host=lambda _lane: None
    )
    launch.admission.digests = AsyncMock(return_value={})
    launch.admission.can_be_held = False
    for name, value in {
        "enforce_ceiling": AsyncMock(),
        "admit_launch": AsyncMock(return_value=ORGANIZATION),
        "require_judge_key": MagicMock(),
        # Neither agent takes an effort level; loading the roster to ask is slow.
        "_effort_option": lambda *_, **__: None,
    }.items():
        monkeypatch.setattr(jobs_service, name, value)


def _agent_body(agent: str, **changes: Any) -> JobSubmitRequest:
    """A launch of one agent on the task, lane and judge a team launch names."""
    team = _body().model_dump(mode="json", include={"task_id", "sandbox", "env"})
    return JobSubmitRequest.model_validate(
        {
            **team,
            "agents": [agent],
            "judge_credential_id": str(JUDGE_KEY),
            **changes,
        }
    )


async def test_a_launch_naming_the_team_harness_is_not_answered_with_a_team(
    monkeypatch: pytest.MonkeyPatch, launch: Launch
) -> None:
    """A team job's config names only its harness, so a launch of that bare name with
    its estimate matches every field but the lineup it does not have."""
    _single_agent(launch, monkeypatch)
    team = await launch.submit(_body())
    _replay(launch, team)
    body = _agent_body("team-harness", estimated_usd=team.estimated_usd)
    with pytest.raises(HTTPException, match="incompatible intent: team lineup$") as no:
        await launch.submit(body)
    assert no.value.status_code == 409
    assert launch.session.rows == []


async def test_a_single_agent_launch_still_replays_its_own_job(
    monkeypatch: pytest.MonkeyPatch, launch: Launch
) -> None:
    """The lineup comparison leaves an ordinary replay as it was."""
    _single_agent(launch, monkeypatch)
    job = await launch.submit(_agent_body("oracle"))
    _replay(launch, job)
    assert await launch.submit(_agent_body("oracle")) is job
    assert launch.session.rows == []


def test_a_single_agent_launch_compares_no_lineup() -> None:
    """Two launches that name no team differ on nothing new."""
    job: Any = SimpleNamespace(
        harbor_job_config={},
        environment="docker",
        environment_kwargs=None,
        wait_reason=None,
        estimated_usd=1.0,
        max_attempts=3,
        litellm_key=None,
        gateway_route=None,
        model_route=None,
        credentials=[],
        env=[],
    )
    compared: dict[str, Any] = {
        "config": {},
        "environment": "docker",
        "estimated_usd": 1.0,
        "max_attempts": 3,
        "litellm_key": None,
        "bindings": {},
        "env_rows": [],
        "model_route": None,
    }
    assert jobs_service._incompatible_active_fields(job, **compared) == []
    assert jobs_service._incompatible_active_fields(
        job, **compared, team_lineup=("digest", {}, {})
    ) == ["team lineup"]
