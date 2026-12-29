"""Image publication spends resources even if a later refusal rolls the job back."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from fastapi import HTTPException
from test_launch_organization import LAUNCHES, _session, payers  # noqa: F401
from test_sandbox_preflight import _docker_bundle
from test_start_sh_judge import _regrade, _start_sh_job
from test_team_jobs import (  # noqa: F401
    _agent_body,
    _body,
    _replay,
    _single_agent,
    launch,
    listed,
    pi_launch,
)

from ge_api.db.tables import JobSeatCredential
from ge_api.deps import get_session
from ge_api.routers import jobs as job_router
from ge_api.routers import run_groups, trials
from ge_api.routers.run_groups import _resolve_sandboxes
from ge_api.schemas import RunGroupOperatorRetryRequest
from ge_api.services import jobs, sandbox, team_submission
from ge_api.services import run_group_retries as retries
from ge_core.config import Settings
from ge_core.ports.identity import Principal, Role
from ge_core.ports.meter import CeilingDecision, SpendRefused

ADMIN = Principal(user_id="alice", role=Role.ADMIN)
PAYER = UUID(int=12)
OTHER = UUID(int=13)


def _refused():
    """A spend refusal with no balance figure."""
    return SpendRefused(CeilingDecision(allowed=False, estimated_usd=1.0))


@pytest.fixture
def missing(monkeypatch, tmp_path):
    """Supply the stored bundle but no registry mapping for its image."""
    root = _docker_bundle(tmp_path, 'docker_image = "example-env:1"')

    @asynccontextmanager
    async def materialised(_storage, _digest):
        """Open the task directory without contacting storage."""
        yield root

    monkeypatch.setattr(sandbox, "admission_view", materialised)
    monkeypatch.setattr(sandbox, "preflight_reasons", lambda *_a, **_k: [])
    monkeypatch.setattr(
        sandbox, "_require_generated_validation", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(
        sandbox, "registry_image_map", AsyncMock(return_value=({}, ["example-env:1"]))
    )
    return Settings(_env_file=None, environment_name="local")  # type: ignore[call-arg]


def _retained(monkeypatch, missing):
    """Regrade the retained output of an in-place start.sh job on Batch."""
    case = _regrade(monkeypatch, _start_sh_job())
    case.task.org = "example"
    case.queued.side_effect = SimpleNamespace
    monkeypatch.setattr(jobs, "retry_organization", AsyncMock(return_value=PAYER))
    case.services = MagicMock(settings=missing, gateway_route_lifecycle=None)
    return case


@pytest.mark.parametrize("refusal", ["credit", "ceiling", None])
async def test_trial_regrade_publishes_after_admission(monkeypatch, missing, refusal):
    """A 402 starts nothing. An accepted regrade stores the checked payer and wait."""
    case = _retained(monkeypatch, missing)
    gate = AsyncMock(return_value=PAYER)
    at_publish = []

    async def start(dataset):
        """Observe credit admission when the publisher starts."""
        at_publish.append(gate.await_count)
        return f"dataset-images/plain/{dataset}", "first"

    publisher = AsyncMock(side_effect=start)
    monkeypatch.setattr(jobs, "admit_launch", gate)
    if refusal == "credit":
        gate.side_effect = _refused()
    elif refusal == "ceiling":
        monkeypatch.setattr(jobs, "enforce_ceiling", AsyncMock(side_effect=_refused()))

    async def press():
        """Use the route's real version admission and refusal translation."""
        return await trials.retry_trial_grading(
            ADMIN,
            case.session,
            case.services,
            case.trial.trial_id,
            None,
            publisher,
            MagicMock(),
        )

    if refusal:
        with pytest.raises(HTTPException) as caught:
            await press()
        assert caught.value.status_code == 402
        publisher.assert_not_called()
        case.session.add.assert_not_called()
    else:
        response = await press()
        job = case.session.add.call_args.args[0]
        assert response.job_id == job.job_id
        assert job.organization_id == PAYER
        assert job.wait_reason == "image_publish"
        assert (
            job.last_error == "waiting for image publish dataset-images/plain/example"
        )
        publisher.assert_awaited_once_with("example")
        assert at_publish == [1]


@pytest.mark.parametrize("outcome", ["credit", "outage", "joined", "skipped"])
async def test_operator_waits_for_both_payers(monkeypatch, missing, outcome):
    """The outer savepoint covers both payers and publishes for surviving rows."""
    case = _retained(monkeypatch, missing)
    session = case.session
    session.scalar.side_effect = [case.trial, None, case.trial, None]
    session.execute = AsyncMock()
    result = MagicMock()
    result.tuples.return_value = [("alice", PAYER), ("alice", OTHER)]
    session.execute.return_value = result
    checked = []
    at_publish = []

    async def gate(_session, *, user_id, organization_id):
        """Refuse the second payer after the first one passed."""
        checked.append(organization_id)
        if outcome == "credit" and organization_id == OTHER:
            raise _refused()
        return organization_id

    async def publish(dataset):
        """Record which payers had passed when Temporal was contacted."""
        at_publish.append(checked.copy())
        if outcome == "outage":
            raise RuntimeError("unreachable")
        return f"dataset-images/plain/{dataset}", "already-running"

    async def stage(_session, group_id, principal, *, regrade, **kwargs):
        """Stage one real trial regrade alongside other replacement IDs."""
        job = await retries._trial_regrade_job(
            session,
            case.trial.trial_id,
            principal,
            regrade,
            MagicMock(),
            gateway_route_lifecycle=None,
        )
        ids = (UUID(int=90), UUID(int=91) if outcome == "skipped" else job.job_id)
        return retries.OperatorRetryResult(group_id, 2, 2, 0, False, ids)

    monkeypatch.setattr(
        retries, "_operator_source_snapshots", AsyncMock(return_value=({}, None))
    )
    monkeypatch.setattr(
        retries, "regrade_root_trial", AsyncMock(return_value=case.trial)
    )
    monkeypatch.setattr(retries, "_regrade_versions", AsyncMock(return_value={}))
    monkeypatch.setattr(retries, "_retry_run_group_failures", stage)
    monkeypatch.setattr(
        retries, "replacement_estimates", AsyncMock(return_value=[("alice", 2.0)])
    )
    monkeypatch.setattr(retries, "enforce_ceiling", AsyncMock())
    monkeypatch.setattr(retries, "admit_launch", gate)
    publisher = AsyncMock(side_effect=publish)
    request = RunGroupOperatorRetryRequest(
        idempotency_key="retry", max_replacements=3, action="regrade"
    )
    press = run_groups.retry_run_group_route(
        ADMIN,
        session,
        case.services,
        MagicMock(),
        UUID(int=10),
        request,
        publisher,
        None,
        MagicMock(),
    )
    if outcome in ("credit", "outage"):
        with pytest.raises(HTTPException) as caught:
            await press
        assert caught.value.status_code == (402 if outcome == "credit" else 409)
        assert (
            session.begin_nested.return_value.__aexit__.await_args.args[0] is not None
        )
    else:
        assert (await press).created_count == 2
    assert checked == [PAYER, OTHER]
    if outcome in ("credit", "skipped"):
        publisher.assert_not_called()
    else:
        assert at_publish == [[PAYER, OTHER]]


def _admin_submitter(monkeypatch, missing, case, body, publisher):
    """Use the real sandbox resolver with an unmapped image on a single job."""
    monkeypatch.setattr(job_router, "resolve_sandbox", sandbox.resolve_sandbox)
    case.services.settings.gcpbatch = missing.gcpbatch
    case.services.settings.storage = missing.storage

    async def submit():
        """Submit as an admin with an enabled publisher."""
        return await job_router.create_job(
            ADMIN,
            case.session,
            case.services,
            MagicMock(
                job_estimated_tokens_per_trial=100,
                job_blended_usd_per_million_tokens=2.0,
                credential_model_catalogs=[],
            ),
            case.catalogs,
            case.registry,
            body,
            publisher,
            None,
        )

    return submit


@pytest.mark.parametrize("team", [False, True])
@pytest.mark.parametrize("refuse", [False, True])
async def test_single_job_does_not_publish_on_refusal_or_replay(
    monkeypatch,
    missing,
    launch,  # noqa: F811
    team,
    refuse,
):
    """An admin may start the publish once for a new ordinary or team job."""
    if not team:
        _single_agent(launch, monkeypatch)
    gate = AsyncMock(return_value=PAYER, side_effect=_refused() if refuse else None)
    monkeypatch.setattr(team_submission if team else jobs, "admit_launch", gate)
    if not team:
        launch.services.settings.runner.source_image_mirrors = ()
        monkeypatch.setattr(
            sandbox,
            "_docker_frozen_images",
            AsyncMock(
                side_effect=sandbox.UnrecordedImages("unmapped example-env:1", {})
            ),
        )
    publisher = AsyncMock(return_value=("dataset-images/plain/o", "first"))
    body = _body() if team else _agent_body("oracle", sandbox={"provider": "docker"})

    submit = _admin_submitter(monkeypatch, missing, launch, body, publisher)
    if refuse:
        with pytest.raises(HTTPException) as caught:
            await submit()
        assert caught.value.status_code == 402
        publisher.assert_not_called()
    else:
        job = await submit()
        assert job.organization_id == PAYER
        assert job.wait_reason == "image_publish"
        _replay(launch, job)
        assert await submit() is job
        publisher.assert_awaited_once_with("o")
        gate.assert_awaited_once()


@pytest.mark.parametrize("revoked", [True, False], ids=["revoked-seat", "outage"])
async def test_team_publishes_after_seat_writes_but_before_commit(
    monkeypatch,
    missing,
    pi_launch,  # noqa: F811
    revoked,
):
    """A late key refusal starts nothing. A publisher outage rolls back the lineup."""
    session = pi_launch.session
    request = MagicMock()
    request.app.state.sessionmaker.return_value.__aenter__.return_value = session
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    flushed: list[str] = []

    async def flush():
        """Remember which seat credentials had reached a flush before publication."""
        flushed[:] = [row.seat_name for row in session.of(JobSeatCredential)]

    session.flush.side_effect = flush
    if revoked:

        async def revoke(key, **kwargs):
            """Refresh the worker key after a concurrent revocation."""
            key.revoked_at = datetime.now(UTC)

        session.refresh.side_effect = revoke

    publisher = AsyncMock(side_effect=RuntimeError("publisher unreachable"))
    submit = _admin_submitter(monkeypatch, missing, pi_launch, _body(), publisher)
    with pytest.raises(HTTPException) as caught:
        async with asynccontextmanager(get_session)(request):
            await submit()
    assert caught.value.status_code == 409
    session.rollback.assert_awaited_once()
    session.commit.assert_not_called()
    if revoked:
        publisher.assert_not_called()
        assert "credential became unusable before enqueue" in caught.value.detail
    else:
        assert "publisher unreachable" in caught.value.detail
        publisher.assert_awaited_once_with("o")
        assert set(flushed) == {"lead", "worker-1", "worker-2"}


@pytest.mark.usefixtures("payers")
@pytest.mark.parametrize("kind", ["group", "comparison"])
@pytest.mark.parametrize("refuse", [False, True])
async def test_group_publishes_after_total_ceiling(monkeypatch, missing, kind, refuse):
    """A total ceiling refusal after fan-out must leave no image workflow."""
    route, schema, fields = LAUNCHES[kind]
    task = SimpleNamespace(
        task_id=UUID(int=1), org="example", archive_digest="sha256:" + "a" * 64
    )
    selected = SimpleNamespace(task=task, ran=task, draft=None)
    prepared = SimpleNamespace(tasks=[selected], replayed=False)
    monkeypatch.setattr(
        run_groups, "with_task_drafts", AsyncMock(return_value=prepared)
    )
    monkeypatch.setattr(run_groups, "_resolve_sandboxes", _resolve_sandboxes)
    monkeypatch.setattr(run_groups, "admit_launch", AsyncMock(return_value=PAYER))
    ceiling = AsyncMock(side_effect=_refused() if refuse else None)
    monkeypatch.setattr(run_groups, "enforce_ceiling", ceiling)
    at_publish = []

    async def start(dataset):
        """Record whether the total ceiling check had run before publication."""
        at_publish.append(ceiling.await_count)
        return f"dataset-images/plain/{dataset}", "first"

    publisher = AsyncMock(side_effect=start)
    body = schema.model_validate(fields)
    for run in body.runs if kind == "comparison" else [body.run]:
        run.sandbox = sandbox.SandboxSelection(provider="gcpbatch")
    press = route(
        principal=ADMIN,
        session=_session(),
        services=MagicMock(settings=missing),
        settings=MagicMock(),
        catalogs=MagicMock(),
        harness_registry=MagicMock(),
        body=body,
        image_publisher=publisher,
        image_liveness=None,
    )
    if refuse:
        with pytest.raises(HTTPException) as caught:
            await press
        assert caught.value.status_code == 402
        publisher.assert_not_called()
    else:
        await press
        publisher.assert_awaited_once_with("example")
        assert at_publish == [1]
