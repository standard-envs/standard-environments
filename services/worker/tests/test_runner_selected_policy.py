"""SQL-selected rollout policy wins over worker-local contracts and image pointers."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from test_durability import FakeRunner, make_service

from ge_api.db.tables import JobSubmission, RunnerPreparationPolicy
from ge_core.ports.runner import RunStatus
from ge_core.runner_images import (
    RunnerImageRequest,
    RunnerPreparationFailed,
    RunnerPreparationPending,
)
from ge_worker import store
from ge_worker.runner_policy import preparation_identity
from ge_worker.service import HOLD_RETRY
from ge_worker.settings import WorkerSettings
from ge_worker.testing import batch_handle_json
from ge_worker.workflows.payloads import Phase


class PolicyRunner(FakeRunner):
    """Expose a worker's fixed contract and configured reference with fresh evidence."""

    def __init__(self, request, reference):
        """Retain independent worker facts without mutating the shared selection."""
        super().__init__()
        self.request = request
        self.runner_image_reference = reference
        self.inspections = []

    def runner_image_request(self, provider):
        """Use the real build identity without adding the configured-reference hash."""
        assert provider == self.request.provider
        return self.request

    async def inspect_runner_image(self, reference=None):
        """Record exact candidate probes independently of the configured tag."""
        self.inspections.append(reference)
        return [], reference or (
            self.runner_image_reference
            if "@sha256:" in self.runner_image_reference
            else self.request.repository + "@sha256:" + "a" * 64
        )


def worker(session, request, reference):
    """Build a production service whose VM adapter has independent local facts."""
    runner = PolicyRunner(request, reference)
    service = make_service(session, runner, WorkerSettings())
    service._services = replace(service._services, runners={"gcpbatch": runner})
    return service, runner


async def selected(session, service, request, reference):
    """Model the durable row published by the selected controller before activities."""
    policy = RunnerPreparationPolicy(
        deployment=service.deployment,
        environment="gcpbatch",
        preparation_identity=preparation_identity(request.workflow_id, reference),
        request_workflow_id=request.workflow_id,
        configured_reference=reference,
    )
    await session.merge(policy)
    await session.flush()
    return policy


async def prepared_job(session, service, request, reference):
    """Keep the controller-selected completion and its exact run and digest."""
    row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
    row.deployment = service.deployment
    row.workflow_run_id = "owner"
    row.wait_reason = "capacity"
    row.runner_image_workflow_id = preparation_identity(request.workflow_id, reference)
    row.runner_image_run_id = "exact-run"
    row.runner_image_digest = request.repository + "@sha256:" + "a" * 64
    await session.commit()
    return row


@pytest.mark.parametrize("operation", ["prepare", "phase", "launch"])
async def test_other_contract_worker_cannot_replace_selected_proof(session, operation):
    """An incompatible pool defers without erasing another generation's completion."""
    new = RunnerImageRequest("gcpbatch", "registry.test/ge/runner", "b" * 16, "c" * 40)
    old = replace(new, contract="a" * 16)
    reference = new.repository + ":main"
    service, runner = worker(session, old, reference)
    await selected(session, service, new, reference)
    row = await prepared_job(session, service, new, reference)
    if operation == "phase":
        row.status = RunStatus.RUNNING
    before = (
        row.runner_image_workflow_id,
        row.runner_image_run_id,
        row.runner_image_digest,
    )
    if operation == "launch":
        with pytest.raises(RunnerPreparationPending, match="selected"):
            await service._prepared_launch_runner(row, session)
    else:
        assert await service._prepare_runner_image(session, row) == HOLD_RETRY
    assert (
        row.runner_image_workflow_id,
        row.runner_image_run_id,
        row.runner_image_digest,
    ) == before
    assert not runner.inspections
    assert await service._current_runner_requests(session) == {"gcpbatch": before[0]}
    assert row.runner_image_started_at is not None


async def test_incompatible_job_state_keeps_healthy_selected_completion(session):
    """An incompatible reader preserves a healthy selected completion."""
    new = RunnerImageRequest("gcpbatch", "registry.test/ge/runner", "b" * 16, "c" * 40)
    service, _ = worker(
        session, replace(new, contract="a" * 16), new.repository + ":main"
    )
    await selected(session, service, new, new.repository + ":main")
    row = await prepared_job(session, service, new, new.repository + ":main")
    before = (
        row.runner_image_workflow_id,
        row.runner_image_run_id,
        row.runner_image_digest,
    )
    assert (await service.job_state(row.job_id, "owner")).phase is Phase.ADMIT
    assert (
        row.runner_image_workflow_id,
        row.runner_image_run_id,
        row.runner_image_digest,
    ) == before
    assert row.runner_image_started_at is None
    assert row.wait_reason == "capacity"


async def test_explicit_reference_rotation_changes_job_identity_not_temporal_id(
    session,
):
    """Pointer rotation invalidates queued pins and keeps Temporal build IDs."""
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    old_reference = request.repository + ":main"
    new_reference = request.repository + "@sha256:" + "b" * 64
    service, _ = worker(session, request, new_reference)
    await selected(session, service, request, new_reference)
    row = await prepared_job(session, service, request, old_reference)
    # Historical completion uses the unchanged Temporal ID before policy migration.
    row.runner_image_workflow_id = request.workflow_id
    held_at = datetime.now(UTC) - timedelta(minutes=4)
    row.runner_image_started_at = held_at
    old_identity = row.runner_image_workflow_id
    assert (await service.job_state(row.job_id, "owner")).phase is Phase.PREPARE
    assert row.runner_image_workflow_id != old_identity
    assert row.runner_image_digest is None and row.runner_image_run_id is None
    assert row.runner_image_started_at == held_at
    assert await service._prepare_runner_image(session, row) is None
    assert row.runner_image_workflow_id == preparation_identity(
        request.workflow_id, new_reference
    )
    assert row.runner_image_digest == new_reference
    assert (
        request.workflow_id == service._services.runners["gcpbatch"].request.workflow_id
    )


async def test_unchanged_reference_keeps_exact_digest_and_run(session):
    """A mutable tag's registry movement does not rewrite an unchanged policy's pin."""
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    reference = request.repository + ":main"
    service, runner = worker(session, request, reference)
    await selected(session, service, request, reference)
    row = await prepared_job(session, service, request, reference)
    # A queued job takes its contract's shared verdict; one past launch re-reads its
    # own exact image.
    row.status = RunStatus.RUNNING
    identity, digest, run = (
        row.runner_image_workflow_id,
        row.runner_image_digest,
        row.runner_image_run_id,
    )
    assert await service._prepare_runner_image(session, row) is None
    assert (
        row.runner_image_workflow_id,
        row.runner_image_digest,
        row.runner_image_run_id,
    ) == (identity, digest, run)
    assert runner.inspections == [digest]


@pytest.mark.parametrize("missing", [False, True])
async def test_policy_mismatch_or_absence_retains_failure_and_original_deadline(
    session, missing
):
    """Absent selected pools preserve failed runs and have a bounded wait."""
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    reference = request.repository + ":main"
    service, runner = worker(session, request, reference)
    if not missing:
        await selected(session, service, replace(request, contract="b" * 16), reference)
    row = await prepared_job(session, service, request, reference)
    row.runner_image_error = "selected previous failure"
    started = datetime.now(UTC) - timedelta(minutes=4)
    row.runner_image_started_at = started
    assert await service._prepare_runner_image(session, row) == HOLD_RETRY
    assert row.runner_image_error == "selected previous failure"
    assert row.runner_image_started_at == started
    row.runner_image_started_at = started - timedelta(minutes=46)
    with pytest.raises(RunnerPreparationFailed, match="selected.*45 minutes"):
        await service._prepare_runner_image(session, row)
    assert row.runner_image_error == "selected previous failure"
    assert not runner.inspections


@pytest.mark.parametrize("lost", ["terminated", "unlocked", "released"])
async def test_old_lease_session_cannot_overwrite_new_controllers_policy(
    database_url, engine, lost
):
    """Lost lease sessions cannot supersede a new control holder."""
    from uuid import uuid4

    import asyncpg
    from sqlalchemy.engine import make_url

    from ge_worker.control_lease import ControlLeaseLost, acquire_control_lease

    deployment = "policy-" + uuid4().hex
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    old_reference, new_reference = (
        request.repository + ":" + label for label in ("old", "new")
    )
    old = await acquire_control_lease(
        database_url, deployment, on_lost=lambda _: None, watch_seconds=60
    )
    admin = await asyncpg.connect(
        make_url(database_url)
        .set(drivername="postgresql")
        .render_as_string(hide_password=False)
    )
    new = None
    try:
        await old.publish_runner_policy(
            deployment, {"gcpbatch": (request.workflow_id, old_reference)}
        )
        if lost == "terminated":
            # Without a timeout pg_terminate_backend only signals. Wait for the backend
            # to exit, or its advisory lock outlives this line and refuses the acquire.
            assert await admin.fetchval(
                "SELECT pg_terminate_backend($1, 60000)",
                old.connection.get_server_pid(),
            )
        elif lost == "unlocked":
            await old.connection.execute("SELECT pg_advisory_unlock($1)", old.key)
        else:
            await old.release()
        new = await acquire_control_lease(
            database_url, deployment, on_lost=lambda _: None, watch_seconds=60
        )
        await new.publish_runner_policy(
            deployment, {"gcpbatch": (request.workflow_id, new_reference)}
        )
        before = await admin.fetchrow(
            "SELECT * FROM runner_preparation_policies WHERE deployment = $1",
            deployment,
        )
        with pytest.raises(
            (ControlLeaseLost, asyncpg.InterfaceError, asyncpg.PostgresConnectionError)
        ):
            await old.publish_runner_policy(
                deployment, {"gcpbatch": (request.workflow_id, old_reference)}
            )
        after = await admin.fetchrow(
            "SELECT * FROM runner_preparation_policies WHERE deployment = $1",
            deployment,
        )
        assert before == after
        assert after["preparation_identity"] == preparation_identity(
            request.workflow_id, new_reference
        )
        await new.publish_runner_policy(
            deployment, {"gcpbatch": (request.workflow_id, new_reference)}
        )
        assert after == await admin.fetchrow(
            "SELECT * FROM runner_preparation_policies WHERE deployment = $1",
            deployment,
        )
    finally:
        await old.release()
        if new is not None:
            await new.release()
        await admin.execute(
            "DELETE FROM runner_preparation_policies WHERE deployment = $1", deployment
        )
        await admin.close()


async def test_missing_policy_bulk_admission_retains_named_generation(session):
    """No selected policy blocks admission without discarding a retained completion."""
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    reference = request.repository + ":main"
    service, _ = worker(session, request, reference)
    row = await prepared_job(session, service, request, reference)
    row.runner_image_error = "named failure"
    before = (
        row.runner_image_workflow_id,
        row.runner_image_run_id,
        row.runner_image_digest,
        row.runner_image_error,
    )
    assert await service._current_runner_requests(session) == {}
    await service._invalidate_runner_preparations(session, {})
    assert (
        row.runner_image_workflow_id,
        row.runner_image_run_id,
        row.runner_image_digest,
        row.runner_image_error,
    ) == before
    assert not await session.scalar(
        sa.select(row.__class__.job_id).where(
            *store.claim_readiness_conditions(datetime.now(UTC), service.deployment, {})
        )
    )


async def test_cancelled_preparation_never_extends_policy_wait(session):
    """Cancellation wins before policy mismatch extends a hold."""
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    reference = request.repository + ":main"
    service, runner = worker(session, request, reference)
    await selected(session, service, replace(request, contract="b" * 16), reference)
    row = await prepared_job(session, service, request, reference)
    row.wait_reason = "runner_image"
    row.cancel_requested_at = datetime.now(UTC)
    await session.commit()
    assert await service.prepare(row.job_id, "owner") is None
    assert row.runner_image_started_at is None
    assert not runner.inspections


@pytest.mark.parametrize("control", [False, True])
async def test_startup_publishes_only_on_leased_controller_before_temporal(
    monkeypatch, tmp_path, control
):
    """Only leased controllers publish before activities start."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.settings import ApiSettings
    from ge_core.config import TemporalSettings
    from ge_worker import main

    events = []
    lease = SimpleNamespace(release=AsyncMock())
    temporal = TemporalSettings().for_deployment("test")
    monkeypatch.setattr(
        main,
        "get_settings",
        lambda: SimpleNamespace(
            runner_work_dir=tmp_path,
            job_temporal=temporal,
            deployment="test",
        ),
    )
    monkeypatch.setattr(
        main,
        "get_worker_settings",
        lambda: WorkerSettings(serves=["control"] if control else ["shared"]),
    )
    monkeypatch.setattr(
        main,
        "get_api_settings",
        lambda: ApiSettings(
            database_url="postgresql+asyncpg://ge:ge@localhost/ge_test_runner636_identity"
        ),
    )
    monkeypatch.setattr(
        main, "acquire_instance_locks", lambda *_: SimpleNamespace(release=lambda: None)
    )
    monkeypatch.setattr(main, "get_sessionmaker", lambda *_: object())
    monkeypatch.setattr(main, "assert_database_schema_current", AsyncMock())
    monkeypatch.setattr(main, "assert_verifier_parity", AsyncMock())
    monkeypatch.setattr(main, "acquire_control_lease", AsyncMock(return_value=lease))
    monkeypatch.setattr(main, "build_services", lambda **_: SimpleNamespace(runners={}))
    monkeypatch.setattr(main, "warm_runner_code", AsyncMock())

    class Service:
        """Keep the startup ordering visible independently of Temporal side effects."""

        def __init__(self, *args, control_lease=None):
            """Publishing authority comes from the actual control lease."""
            self.lease = control_lease

        async def publish_runner_policy(self):
            """A shared-only service has no lease with which to publish policy."""
            if self.lease is not None:
                assert self.lease is lease
                events.append("publish")

    async def stop_before_temporal(*args):
        """Observe startup ordering without connecting to Temporal."""
        events.append("temporal")
        raise asyncio.CancelledError

    monkeypatch.setattr(main, "JobService", Service)
    monkeypatch.setattr(main, "connect_temporal", stop_before_temporal)
    with pytest.raises(asyncio.CancelledError):
        await main.run()
    assert events == (["publish", "temporal"] if control else ["temporal"])
    assert main.acquire_control_lease.await_count == int(control)
    assert lease.release.await_count == int(control)


async def test_finished_image_job_does_not_read_current_policy_or_runner(
    session, monkeypatch
):
    """Finished rows reach DONE after their runner configuration disappears."""
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    service, _ = worker(session, request, request.repository + ":main")
    row = await prepared_job(session, service, request, request.repository + ":main")
    row.status = RunStatus.SUCCEEDED
    await session.commit()
    monkeypatch.setattr(
        service,
        "_runner_for",
        lambda *_, **kwargs: pytest.fail("finished runner lookup"),
    )

    async def forbidden(*args):
        """Terminal workflow recovery must not depend on a live policy table lookup."""
        pytest.fail("finished policy lookup")

    monkeypatch.setattr(service, "_selected_runner_policy", forbidden)
    assert (await service.job_state(row.job_id, "owner")).phase is Phase.DONE


async def test_public_poll_policy_timeout_retains_original_permanent_error(
    session, monkeypatch
):
    """Policy timeout settles a hold and preserves its permanent cause."""
    from unittest.mock import AsyncMock

    from ge_core.ports.runner import RunHandle
    from ge_core.runner_images import prepare_before_launch
    from ge_worker.service import PollOutcome

    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    service, _ = worker(session, request, request.repository + ":main")
    row = await prepared_job(session, service, request, request.repository + ":main")
    row.status = RunStatus.RUNNING
    row.external_ref = batch_handle_json(row.job_id)
    row.runner_image_started_at = datetime.now(UTC) - timedelta(minutes=46)
    row.runner_image_error = "signed receipt permanently refused"
    await session.commit()

    async def phase_boundary(*args, session=None):
        """Enter the production phase callback through the public poll boundary."""
        await prepare_before_launch()

    monkeypatch.setattr(service, "_runner_status", phase_boundary)
    monkeypatch.setattr(
        service,
        "_runner_cancel",
        AsyncMock(
            return_value=RunHandle(
                job_id=row.job_id,
                status=RunStatus.CANCELLED,
            )
        ),
    )
    finish = AsyncMock(
        return_value=PollOutcome(job_id=row.job_id, status=RunStatus.FAILED)
    )
    monkeypatch.setattr(service, "_claim_and_finish_observed_terminal", finish)
    assert (await service.poll(session, row)).status is RunStatus.FAILED
    assert row.runner_image_error == "signed receipt permanently refused"
    terminal = finish.await_args.args[3]
    assert terminal.error == "signed receipt permanently refused"
    assert terminal.failure_retryable is False


@pytest.mark.parametrize("proof", ["hold", "composite"])
async def test_downgrade_refuses_active_dependency_without_selected_policy(
    session, monkeypatch, proof
):
    """Missing selected policy cannot hide an active downgrade dependency."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[2]
        / "api/migrations/versions/20261003_runner_preparation_policy.py"
    )
    spec = importlib.util.spec_from_file_location("selected_policy_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
    if proof == "hold":
        row.wait_reason = "runner_image"
    else:
        row.runner_image_workflow_id = "build/reference/configured-pointer"
    await session.flush()
    assert not await session.scalar(sa.select(RunnerPreparationPolicy.deployment))
    connection = await session.connection()

    def downgrade(sync_connection):
        """Run the actual downgrade guard against the same real SQL transaction."""
        monkeypatch.setattr(migration.op, "get_bind", lambda: sync_connection)
        monkeypatch.setattr(
            migration.op,
            "drop_table",
            lambda *_: pytest.fail("dropped dependent policy"),
        )
        migration.downgrade()

    with pytest.raises(RuntimeError, match="drain runner preparation"):
        await connection.run_sync(downgrade)


@pytest.mark.parametrize("change", ["contract", "reference"])
async def test_two_worker_sequence_cannot_flip_selected_generation(session, change):
    """Old workers preserve the new worker's selected completion."""
    old = RunnerImageRequest("gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40)
    old_reference = old.repository + ":old"
    new = replace(old, contract="c" * 16) if change == "contract" else old
    new_reference = old_reference if change == "contract" else old.repository + ":new"
    current, new_runner = worker(session, new, new_reference)
    previous, old_runner = worker(session, old, old_reference)
    await selected(session, current, new, new_reference)
    row = await prepared_job(session, current, old, old_reference)
    assert await current._prepare_runner_image(session, row) is None
    row.runner_image_run_id = "new-exact-run"
    before = (
        row.runner_image_workflow_id,
        row.runner_image_run_id,
        row.runner_image_digest,
    )
    assert await previous._prepare_runner_image(session, row) == HOLD_RETRY
    await previous._invalidate_runner_preparations(
        session, await previous._current_runner_requests(session)
    )
    assert (
        row.runner_image_workflow_id,
        row.runner_image_run_id,
        row.runner_image_digest,
    ) == before
    assert await current._prepare_runner_image(session, row) is None
    assert (
        row.runner_image_workflow_id,
        row.runner_image_run_id,
        row.runner_image_digest,
    ) == before
    assert not old_runner.inspections
    assert len(new_runner.inspections) == 2
    policy = await current._selected_runner_policy(session, "gcpbatch")
    assert policy.preparation_identity == before[0]


@pytest.mark.parametrize("retained", [False, True])
async def test_publication_configuration_error_isolates_policy_lane(
    database_url, engine, session, monkeypatch, retained
):
    """Bad lane configuration preserves its selection and removes unserved lanes."""
    from uuid import uuid4

    from ge_core.runner_publications import RunnerPublicationConfigurationError
    from ge_worker.control_lease import acquire_control_lease

    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    service, bad = worker(session, request, request.repository + ":new")
    deployment = "policy-config-" + uuid4().hex
    service._services = replace(
        service._services,
        settings=service._services.settings.model_copy(
            update={"deployment_name": deployment}
        ),
    )
    lease = await acquire_control_lease(
        database_url, deployment, on_lost=lambda _: None, watch_seconds=60
    )
    service._control_lease = lease

    def missing_key(*args):
        """Exercise the production trust-loader error through policy publication."""
        raise RunnerPublicationConfigurationError("PUBLIC_KEY_FILE is unset")

    monkeypatch.setattr(bad, "runner_image_request", missing_key)
    try:
        initial = {"retired": (request.workflow_id, request.repository + ":retired")}
        if retained:
            initial["gcpbatch"] = (request.workflow_id, request.repository + ":old")
        await lease.publish_runner_policy(deployment, initial)
        before = await lease.connection.fetchrow(
            "SELECT * FROM runner_preparation_policies "
            "WHERE deployment = $1 AND environment = 'gcpbatch'",
            deployment,
        )
        await service.publish_runner_policy()
        after = await lease.connection.fetchrow(
            "SELECT * FROM runner_preparation_policies "
            "WHERE deployment = $1 AND environment = 'gcpbatch'",
            deployment,
        )
        assert before == after
        rows = await lease.connection.fetch(
            "SELECT environment, configured_reference FROM "
            "runner_preparation_policies WHERE deployment = $1",
            deployment,
        )
        assert {r["environment"]: r["configured_reference"] for r in rows} == {
            **({"gcpbatch": request.repository + ":old"} if retained else {}),
        }
    finally:
        await lease.connection.execute(
            "DELETE FROM runner_preparation_policies WHERE deployment = $1", deployment
        )
        await lease.release()


async def test_a_published_policy_change_marks_the_held_heads_due(
    database_url, session
):
    """A row held for want of a selected policy waits on a committed change: publishing
    one marks the head due at once, and republishing the same selection marks none."""
    from uuid import uuid4

    from ge_worker.control_lease import acquire_control_lease

    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    service, _ = worker(session, request, request.repository + ":main")
    deployment = "policy-held-" + uuid4().hex
    service._services = replace(
        service._services,
        settings=service._services.settings.model_copy(
            update={"deployment_name": deployment}
        ),
    )
    lease = await acquire_control_lease(
        database_url, deployment, on_lost=lambda _: None, watch_seconds=60
    )
    service._control_lease = lease
    row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
    row.deployment, row.workflow_run_id = deployment, "owner"
    row.wait_reason, row.runner_image_held_at = "runner_image", datetime.now(UTC)
    await session.commit()
    try:
        await service.publish_runner_policy()
        await session.refresh(row)
        marked = row.look_at
        row.look_at = None
        await session.commit()
        await service.publish_runner_policy()
        await session.refresh(row)
    finally:
        await lease.connection.execute(
            "DELETE FROM runner_preparation_policies WHERE deployment = $1", deployment
        )
        await lease.release()
    assert marked is not None
    assert row.look_at is None


async def test_a_launch_that_meets_a_pending_image_keeps_the_ten_second_backoff(
    session, users
):
    """The one numeric image wait left is a failure backoff: the launch requeues its row
    ten seconds out, without charging an attempt, for the dispatcher's due pass."""
    from test_durability import _admitted_reservation

    class PendingRunner(FakeRunner):
        """A lane whose image is not ready when the launch submits."""

        async def submit(self, spec):
            """Refuse the submit as a registry that has not caught up would."""
            raise RunnerPreparationPending("registry not ready")

    service = make_service(session, PendingRunner(), WorkerSettings())
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job_id, run_id = await _admitted_reservation(service, session)
    before = datetime.now(UTC)

    await service.launch(job_id, run_id)

    job = await session.get(JobSubmission, job_id, populate_existing=True)
    assert (job.status, job.wait_reason) == (RunStatus.PENDING, "runner_image")
    assert timedelta(seconds=9) <= job.available_at - before <= timedelta(seconds=12)


async def test_unexpected_policy_error_still_refuses_startup(session, monkeypatch):
    """Only operator configuration faults are isolated at policy publication."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    service, runner = worker(session, request, request.repository + ":main")
    lease = SimpleNamespace(publish_runner_policy=AsyncMock())
    service._control_lease = lease

    def unexpected(*args):
        """Programming faults must remain visible instead of being treated as config."""
        raise RuntimeError("unexpected request failure")

    monkeypatch.setattr(runner, "runner_image_request", unexpected)
    with pytest.raises(RuntimeError, match="unexpected request failure"):
        await service.publish_runner_policy()
    lease.publish_runner_policy.assert_not_awaited()
