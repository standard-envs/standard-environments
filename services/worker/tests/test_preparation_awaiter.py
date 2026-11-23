"""One shared verdict per image build: queued jobs read it instead of probing, and one
awaiter per build releases, fails or restarts every waiting row at once (U5)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError, TimeoutType
from temporalio.exceptions import TimeoutError as TemporalTimeoutError
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from ge_api.db.tables import (
    JobSubmission,
    PreparationBuild,
    RunnerContractCheck,
    RunnerPreparationPolicy,
)
from ge_api.services.temporal_control import StartedImages
from ge_core.ports.runner import RunStatus
from ge_core.runner_images import RunnerImageRequest
from ge_worker.runner_contract_checks import claim_check, finish_check
from ge_worker.runner_policy import preparation_identity
from ge_worker.service import JobService
from ge_worker.workflows.payloads import AwaiterInput, AwaiterOutcome
from ge_worker.workflows.preparation_awaiter import (
    RESTART_BACKOFF,
    PreparationAwaiterWorkflow,
    awaiter_workflow_id,
)

DEPLOYMENT = "awaiter-test"
REPOSITORY = "registry.test/ge/runner"
DIGEST = REPOSITORY + "@sha256:" + "c" * 64


class FakeRunner:
    """A VM lane's runner as preparation uses it: the configured image is behind the
    contract until a build publishes `DIGEST`."""

    def __init__(self, request: RunnerImageRequest) -> None:
        """A runner behind the contract, answering with *request*."""
        self.request = request
        self.configured_reference = REPOSITORY + ":main"
        self.reasons = ["runner_image_behind_contract: old"]
        self.inspections: list[str | None] = []
        self.selected: str | None = None

    @property
    def runner_image_reference(self) -> str:
        """The shared tag the fake lane resolves."""
        return self.configured_reference

    def runner_image_request(self, provider: str) -> RunnerImageRequest:
        """The build request for this contract."""
        return self.request

    async def inspect_runner_image(
        self, reference: str | None = None
    ) -> tuple[list[str], str | None]:
        """Configured image: its reasons; a pinned digest: compatible as itself."""
        self.inspections.append(reference)
        if reference is None:
            return list(self.reasons), None if self.reasons else DIGEST
        return [], reference

    def for_runner_image(self, reference: str) -> FakeRunner:
        """This runner: the fake has one profile."""
        return self

    def select_runner_image(self, reference: str) -> None:
        """Record the image a job selected."""
        self.selected = reference


class FakeBuilds:
    """Temporal's runner and dataset build clients: each start is a new run whose
    result the test settles."""

    def __init__(self) -> None:
        """No builds started and no dataset publish finished."""
        self.started: list[str] = []
        self.results: dict[str, asyncio.Future[str]] = {}
        self.published = asyncio.Event()

    async def start_runner_image(self, request: RunnerImageRequest) -> StartedImages:
        """Start a numbered run with a pending result."""
        run_id = f"run-{len(self.started) + 1}"
        self.started.append(run_id)
        self.results[run_id] = asyncio.get_running_loop().create_future()
        return StartedImages(request.workflow_id, run_id)

    async def await_runner_image(self, workflow_id: str, run_id: str) -> str:
        """Wait for the result the test sets on that run."""
        return await self.results[run_id]

    async def await_images(
        self, workflow_id: str, *, run_id: str | None = None
    ) -> None:
        """Wait until the test marks the dataset publish done."""
        await self.published.wait()


@pytest.fixture
def sessions(isolated_engine: AsyncEngine) -> async_sessionmaker:
    """Sessions on the isolated test database."""
    return async_sessionmaker(isolated_engine, expire_on_commit=False)


@pytest.fixture
def lane(sessions, monkeypatch):
    """The real preparation code on a real database, with fake registry and builds."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from ge_core.runner_build_admission import authorize_request

    key = Ed25519PrivateKey.generate()
    expiry = int(datetime.now(UTC).timestamp()) + 3600
    request = authorize_request(
        RunnerImageRequest("gcpbatch", REPOSITORY, "a" * 16, "b" * 40),
        key,
        expires_at=expiry,
    )
    monkeypatch.setattr(
        "ge_core.runner_build_admission.issue_build_admission",
        lambda r: authorize_request(r, key, expires_at=expiry),
    )
    runner = FakeRunner(request)
    builds = FakeBuilds()
    service: Any = JobService.__new__(JobService)
    service._sessionmaker = sessions
    service._preview_outputs = {}
    service._control_lease = None
    service._services = SimpleNamespace(
        settings=SimpleNamespace(deployment=DEPLOYMENT),
        runners={"gcpbatch": runner},
        runner_for=lambda environment, kind=None: runner,
    )
    policy = SimpleNamespace(
        preparation_identity=preparation_identity(
            request.workflow_id, runner.runner_image_reference
        ),
        request_workflow_id=request.workflow_id,
        configured_reference=runner.runner_image_reference,
    )
    monkeypatch.setattr(
        service, "_selected_runner_policy", AsyncMock(return_value=policy)
    )
    monkeypatch.setattr(service, "_runner_for", lambda _, **kwargs: runner)
    monkeypatch.setattr(service, "_runner_images_client", lambda: builds)
    monkeypatch.setattr(service, "_images_client", lambda: builds)
    return SimpleNamespace(
        service=service,
        runner=runner,
        builds=builds,
        request=request,
        identity=policy.preparation_identity,
    )


async def _jobs(
    sessions: async_sessionmaker, count: int, *, wait_reason: str = "runner_image"
) -> list[UUID]:
    """Queued gcpbatch rows owned by workflow run `run-1`, as admission leaves them."""
    ids = [uuid4() for _ in range(count)]
    async with sessions() as session:
        session.add_all(
            JobSubmission(
                job_id=job_id,
                kind="harbor_run",
                status=RunStatus.PENDING,
                environment="gcpbatch",
                harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
                max_attempts=3,
                deployment=DEPLOYMENT,
                workflow_run_id="run-1",
                wait_reason=wait_reason,
            )
            for job_id in ids
        )
        await session.commit()
    return ids


async def _rows(sessions: async_sessionmaker, ids: list[UUID]) -> list[JobSubmission]:
    """The job rows with these ids."""
    async with sessions() as session:
        return list(
            await session.scalars(
                sa.select(JobSubmission).where(JobSubmission.job_id.in_(ids))
            )
        )


async def _verdict(sessions: async_sessionmaker, workflow_id: str) -> PreparationBuild:
    """The stored verdict for *workflow_id*."""
    async with sessions() as session:
        row = await session.get(PreparationBuild, (DEPLOYMENT, workflow_id))
        assert row is not None
        return row


async def _select_policy(
    lane,
    sessions: async_sessionmaker,
    *,
    workflow_id: str | None = None,
    reference: str | None = None,
    updated_at: datetime | None = None,
) -> RunnerPreparationPolicy:
    """Persist the controller's selected policy for the runner contract tests."""
    workflow_id = workflow_id or lane.request.workflow_id
    reference = reference or lane.runner.runner_image_reference
    values: dict[str, Any] = {
        "deployment": DEPLOYMENT,
        "environment": "gcpbatch",
        "preparation_identity": preparation_identity(workflow_id, reference),
        "request_workflow_id": workflow_id,
        "configured_reference": reference,
    }
    if updated_at is not None:
        values["updated_at"] = updated_at
    row = RunnerPreparationPolicy(**values)
    async with sessions() as session:
        session.add(row)
        await session.commit()
    return row


async def _contract_check(sessions: async_sessionmaker) -> RunnerContractCheck:
    """Read the current lane's persisted runner contract check."""
    async with sessions() as session:
        row = await session.get(RunnerContractCheck, (DEPLOYMENT, "gcpbatch"))
        assert row is not None
        return row


def test_fixture_build_ids_follow_the_production_shape(lane) -> None:
    """`runner-image/v2/<authority>/<repo hash>/<provider>/<contract>`."""
    parts = lane.request.workflow_id.split("/")
    assert parts[:2] == ["runner-image", "v2"]
    assert parts[-2:] == ["gcpbatch", "a" * 16]
    assert len(parts) == 6


async def test_worker_start_builds_once_and_a_second_start_starts_none(
    lane, sessions
) -> None:
    """Covers SC6: the moved contract's build starts before any job asks."""
    await lane.service.prepare_runner_images()
    await lane.service.prepare_runner_images()
    assert lane.builds.started == ["run-1"]
    verdict = await _verdict(sessions, lane.request.workflow_id)
    assert (verdict.state, verdict.run_id) == ("building", "run-1")


@pytest.mark.parametrize("build_state", ["ready", "building"])
async def test_startup_records_readiness_when_the_build_already_exists(
    lane, sessions, build_state
) -> None:
    """A restarted worker checks a changed reference even with a shared build."""
    lane.runner.reasons = []
    lane.runner.configured_reference = REPOSITORY + ":candidate"
    identity = preparation_identity(
        lane.request.workflow_id, lane.runner.runner_image_reference
    )
    await _select_policy(lane, sessions)
    async with sessions() as session:
        session.add(
            PreparationBuild(
                deployment=DEPLOYMENT,
                workflow_id=lane.request.workflow_id,
                kind="runner_image",
                environment="gcpbatch",
                state=build_state,
                digest=DIGEST if build_state == "ready" else None,
                run_id="run-1" if build_state == "building" else None,
            )
        )
        await session.commit()

    assert await lane.service.prepare_runner_images() is False

    check = await _contract_check(sessions)
    assert (check.preparation_identity, check.digest, check.reason) == (
        identity,
        DIGEST,
        None,
    )
    assert check.checked_at is not None
    assert lane.runner.inspections == [None]
    assert lane.builds.started == []


async def test_settling_an_old_build_keeps_the_current_contract_check(
    lane, sessions
) -> None:
    """A's exact-image refusal settles A without replacing B's verified check."""
    await _select_policy(lane, sessions)
    workflow_a = lane.request.workflow_id
    assert await lane.service.prepare_runner_images() is False
    assert (await _verdict(sessions, workflow_a)).state == "building"

    request_b = replace(lane.request, contract="d" * 16)
    identity_b = preparation_identity(
        request_b.workflow_id, lane.runner.runner_image_reference
    )
    policy_b = SimpleNamespace(
        preparation_identity=identity_b,
        request_workflow_id=request_b.workflow_id,
        configured_reference=lane.runner.runner_image_reference,
    )
    lane.runner.request = request_b
    lane.runner.reasons = []
    lane.service._selected_runner_policy.return_value = policy_b
    async with sessions.begin() as session:
        await session.execute(
            sa.update(RunnerPreparationPolicy)
            .where(
                RunnerPreparationPolicy.deployment == DEPLOYMENT,
                RunnerPreparationPolicy.environment == "gcpbatch",
            )
            .values(
                preparation_identity=identity_b,
                request_workflow_id=request_b.workflow_id,
                updated_at=datetime.now(UTC) + timedelta(seconds=1),
            )
        )

    assert await lane.service.prepare_runner_images() is False
    ready_b = await _verdict(sessions, request_b.workflow_id)
    assert (ready_b.state, ready_b.digest) == ("ready", DIGEST)
    check = await _contract_check(sessions)
    before = (
        check.preparation_identity,
        check.policy_updated_at,
        check.probe_id,
        check.checked_at,
        check.digest,
        check.reason,
    )
    assert before[0] == identity_b and before[4:] == (DIGEST, None)

    inspect = lane.runner.inspect_runner_image
    digest_a = REPOSITORY + "@sha256:" + "e" * 64
    inspected_a: list[str] = []

    async def refuse_a_exact_image(reference: str | None = None):
        """Reject A's digest when inspected under the selected B contract."""
        if reference == digest_a:
            inspected_a.append(reference)
            return ["runner_image_behind_contract: A image fails B"], None
        return await inspect(reference)

    lane.runner.inspect_runner_image = refuse_a_exact_image
    await lane.service.settle_preparation(workflow_a, "ready", digest_a)

    settled_a = await _verdict(sessions, workflow_a)
    assert inspected_a == [digest_a]
    assert settled_a.state == "failed"
    assert settled_a.error == (
        "prepared runner image is incompatible: "
        "runner_image_behind_contract: A image fails B"
    )
    check = await _contract_check(sessions)
    assert (
        check.preparation_identity,
        check.policy_updated_at,
        check.probe_id,
        check.checked_at,
        check.digest,
        check.reason,
    ) == before


async def test_startup_stamps_a_behind_contract_refusal_and_starts_its_repair(
    lane, sessions
) -> None:
    """A repairable startup refusal records no digest before starting its build."""
    await _select_policy(lane, sessions)

    assert await lane.service.prepare_runner_images() is False

    check = await _contract_check(sessions)
    assert check.digest is None
    assert check.reason == "runner_image_behind_contract: old"
    assert check.checked_at is not None
    build = await _verdict(sessions, lane.request.workflow_id)
    assert (build.state, build.run_id) == ("building", "run-1")
    assert lane.builds.started == ["run-1"]


@pytest.mark.parametrize("build_state", ["ready", "building"])
async def test_transient_startup_probe_retries_existing_build_then_records_ready(
    lane, sessions, build_state
) -> None:
    """A transient startup probe against either shared state can recover on restart."""
    await _select_policy(lane, sessions)
    lane.runner.reasons = (
        [] if build_state == "ready" else ["runner_image_behind_contract: old"]
    )
    assert await lane.service.prepare_runner_images() is False
    build = await _verdict(sessions, lane.request.workflow_id)
    assert build.state == build_state

    lane.runner.reasons = ["gcpbatch_probe_failed: registry unavailable"]
    assert await lane.service.prepare_runner_images() is True
    transient = await _contract_check(sessions)
    assert transient.digest is None
    assert transient.reason == "gcpbatch_probe_failed: registry unavailable"
    assert transient.checked_at is not None

    lane.runner.reasons = []
    assert await lane.service.prepare_runner_images() is False
    ready = await _contract_check(sessions)
    assert (ready.digest, ready.reason) == (DIGEST, None)
    assert ready.checked_at is not None
    assert ready.policy_updated_at == transient.policy_updated_at
    assert ready.checked_at >= transient.checked_at


async def test_transient_job_probe_preserves_last_ready_check_for_fresh_job(
    lane, sessions
) -> None:
    """A queued-job outage leaves the last healthy check for the next fresh row."""
    await _select_policy(lane, sessions)
    lane.runner.reasons = []
    assert await lane.service.prepare_runner_images() is False
    async with sessions.begin() as session:
        await session.execute(
            sa.delete(PreparationBuild).where(
                PreparationBuild.deployment == DEPLOYMENT,
                PreparationBuild.workflow_id == lane.request.workflow_id,
            )
        )
    check = await _contract_check(sessions)
    healthy = (check.digest, check.reason, check.checked_at)
    assert check.checked_at is not None
    assert healthy[:2] == (DIGEST, None)

    lane.runner.reasons = ["gcpbatch_probe_failed: registry unavailable"]
    [held_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(held_id, "run-1") is True
    [held] = await _rows(sessions, [held_id])
    assert held.runner_image_held_at is not None

    async with sessions.begin() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == held_id)
            .values(status=RunStatus.CANCELLED)
        )
    [cancelled] = await _rows(sessions, [held_id])
    assert cancelled.status is RunStatus.CANCELLED
    assert await lane.service.held_preparation_heads() == []
    after_cancel = await _contract_check(sessions)
    assert (
        after_cancel.digest,
        after_cancel.reason,
        after_cancel.checked_at,
    ) == healthy

    lane.runner.reasons = []
    [fresh_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(fresh_id, "run-1") is False
    [fresh] = await _rows(sessions, [fresh_id])
    assert (fresh.wait_reason, fresh.runner_image_digest) == (None, DIGEST)


async def test_cold_job_prepares_in_its_own_transaction(
    lane, sessions, isolated_engine, monkeypatch
) -> None:
    """A cold job opens only its existing transaction and still adopts a ready image."""
    await _select_policy(lane, sessions)
    [job_id] = await _jobs(sessions, 1)
    lane.runner.reasons = []
    inspect = lane.runner.inspect_runner_image
    transactions = active = peak = 0
    during_inspection: list[int] = []

    def begin(*_: object) -> None:
        """Count transactions opened by the prepare call."""
        nonlocal transactions
        transactions += 1

    def checkout(*_: object) -> None:
        """Track how many connections the one job holds together."""
        nonlocal active, peak
        active += 1
        peak = max(peak, active)

    def checkin(*_: object) -> None:
        """Release one connection from the job's count."""
        nonlocal active
        active -= 1

    async def observe(reference: str | None = None) -> tuple[list[str], str | None]:
        """Record the connection count at the real registry seam."""
        during_inspection.append(active)
        return await inspect(reference)

    engine = isolated_engine.sync_engine
    hooks = (("begin", begin), ("checkout", checkout), ("checkin", checkin))
    for event, hook in hooks:
        sa.event.listen(engine, event, hook)
    monkeypatch.setattr(lane.runner, "inspect_runner_image", observe)
    try:
        assert await lane.service.prepare_wait(job_id, "run-1") is False
    finally:
        for event, hook in hooks:
            sa.event.remove(engine, event, hook)

    assert (transactions, peak, during_inspection) == (1, 1, [1])
    [job] = await _rows(sessions, [job_id])
    assert (job.wait_reason, job.runner_image_digest) == (None, DIGEST)


async def test_cold_job_fails_for_a_foreign_runner_digest(
    lane, sessions, monkeypatch
) -> None:
    """A foreign configured digest fails the queued job without starting a build."""
    [job_id] = await _jobs(sessions, 1)
    foreign = REPOSITORY.rsplit("/", 1)[0] + "/other@sha256:" + "c" * 64

    async def inspect_foreign(reference: str | None = None) -> tuple[list[str], str]:
        """Return a correctly shaped digest for another repository."""
        assert reference is None
        return [], foreign

    monkeypatch.setattr(lane.runner, "inspect_runner_image", inspect_foreign)
    assert await lane.service.prepare_wait(job_id, "run-1") is False
    [job] = await _rows(sessions, [job_id])
    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "runner_image_preparation_failed"
    assert job.failure_retryable is False
    assert job.last_error == "runner image digest names another image"
    assert job.runner_image_digest is None
    assert lane.builds.started == []
    async with sessions() as session:
        assert (
            await session.get(PreparationBuild, (DEPLOYMENT, lane.request.workflow_id))
            is None
        )


async def test_startup_configuration_refusal_records_under_the_live_lease(
    lane, sessions, monkeypatch
) -> None:
    """A live controller stamps a scrubbed refusal for its selected policy only."""
    from ge_core.runner_publications import RunnerPublicationConfigurationError
    from ge_worker.control_lease import acquire_control_lease

    await _select_policy(lane, sessions)
    database_url = sessions.kw["bind"].url.render_as_string(hide_password=False)
    lease = await acquire_control_lease(
        database_url, DEPLOYMENT, on_lost=lambda _: None, watch_seconds=60
    )
    lane.service._control_lease = lease
    try:
        await lease.publish_runner_policy(
            DEPLOYMENT,
            {
                "gcpbatch": (
                    lane.request.workflow_id,
                    lane.runner.runner_image_reference,
                )
            },
        )
        lane.runner.reasons = []
        assert await lane.service.prepare_runner_images() is False
        before = await _contract_check(sessions)
        assert (before.digest, before.reason) == (DIGEST, None)
        assert before.checked_at is not None
        async with sessions.begin() as session:
            in_flight = await claim_check(
                session,
                DEPLOYMENT,
                "gcpbatch",
                lane.request.workflow_id,
                lane.runner.runner_image_reference,
            )
        assert in_flight is not None

        def missing_configuration(provider: str) -> RunnerImageRequest:
            """Fail request construction after the selected policy is persisted."""
            raise RunnerPublicationConfigurationError("signing key is unavailable")

        monkeypatch.setattr(lane.runner, "runner_image_request", missing_configuration)
        assert await lane.service.prepare_runner_images() is False

        refused = await _contract_check(sessions)
        assert refused.preparation_identity == before.preparation_identity
        assert refused.policy_updated_at == before.policy_updated_at
        assert refused.digest is None
        assert refused.reason is not None
        assert refused.reason.startswith("runner image configuration unavailable:")
        assert "signing key is unavailable" in refused.reason
        assert refused.checked_at is not None
        assert refused.checked_at >= before.checked_at
        async with sessions.begin() as session:
            assert (
                await finish_check(
                    session,
                    DEPLOYMENT,
                    "gcpbatch",
                    in_flight,
                    digest=DIGEST,
                    reason=None,
                )
                is None
            )
    finally:
        await lease.release()


async def test_startup_configuration_refusal_creates_a_missing_check(
    lane, sessions, monkeypatch
) -> None:
    """The selected policy gets a durable refusal even before its first probe."""
    from ge_core.runner_publications import RunnerPublicationConfigurationError
    from ge_worker.control_lease import acquire_control_lease

    policy = await _select_policy(lane, sessions)
    async with sessions() as session:
        assert await session.get(RunnerContractCheck, (DEPLOYMENT, "gcpbatch")) is None
    database_url = sessions.kw["bind"].url.render_as_string(hide_password=False)
    lease = await acquire_control_lease(
        database_url, DEPLOYMENT, on_lost=lambda _: None, watch_seconds=60
    )
    lane.service._control_lease = lease
    try:
        await lease.publish_runner_policy(
            DEPLOYMENT,
            {
                "gcpbatch": (
                    lane.request.workflow_id,
                    lane.runner.runner_image_reference,
                )
            },
        )

        def missing_configuration(provider: str) -> RunnerImageRequest:
            """Fail request construction after the selected policy is persisted."""
            raise RunnerPublicationConfigurationError("signing key is unavailable")

        monkeypatch.setattr(lane.runner, "runner_image_request", missing_configuration)
        assert await lane.service.prepare_runner_images() is False

        refused = await _contract_check(sessions)
        assert (refused.preparation_identity, refused.policy_updated_at) == (
            lane.identity,
            policy.updated_at,
        )
        assert refused.digest is None
        assert refused.reason == (
            "runner image configuration unavailable: signing key is unavailable"
        )
        assert refused.checked_at is not None
        assert lane.builds.started == []
        async with sessions() as session:
            assert (
                await session.get(
                    PreparationBuild, (DEPLOYMENT, lane.request.workflow_id)
                )
                is None
            )
    finally:
        await lease.release()


async def test_startup_records_readiness_after_held_recovery_fails(
    lane, sessions, monkeypatch
) -> None:
    """A recovered SQL disconnect lets startup persist the selected policy's check."""
    from ge_worker import main as worker_main

    policy = await _select_policy(lane, sessions)
    lane.runner.reasons = []
    recover_held = lane.service.recover_held_preparations
    attempts = 0
    delays: list[float] = []

    async def recover() -> None:
        """Fail the first recovery attempt and run the real database pass next."""
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise sa.exc.OperationalError(
                None,
                None,
                ConnectionError("test disconnect"),
                connection_invalidated=True,
            )
        await recover_held()

    def expire(delay: float) -> asyncio.Timeout:
        """Record the retry interval and expire it without a wall-clock wait."""
        delays.append(delay)
        return asyncio.timeout(0)

    monkeypatch.setattr(lane.service, "recover_held_preparations", recover)
    monkeypatch.setattr(worker_main, "asyncio", SimpleNamespace(timeout=expire))
    await asyncio.wait_for(
        worker_main._prepare_runner_images_at_start(lane.service, asyncio.Event()),
        timeout=5,
    )

    check = await _contract_check(sessions)
    assert check.policy_updated_at == policy.updated_at
    assert (check.digest, check.reason) == (DIGEST, None)
    assert check.checked_at is not None
    assert attempts == 2
    assert delays == [2]
    assert lane.runner.inspections == [None]


async def test_startup_recovers_after_a_transient_registry_probe_failure(
    lane, sessions
) -> None:
    """A failed cold-start probe is recorded and retried by the next startup pass."""
    await _select_policy(lane, sessions)
    lane.runner.reasons = ["gcpbatch_probe_failed: registry unavailable"]

    assert await lane.service.prepare_runner_images() is True
    check = await _contract_check(sessions)
    assert check.digest is None
    assert check.reason == "gcpbatch_probe_failed: registry unavailable"
    async with sessions() as session:
        assert (
            await session.get(PreparationBuild, (DEPLOYMENT, lane.request.workflow_id))
            is None
        )

    lane.runner.reasons = []
    assert await lane.service.prepare_runner_images() is False

    check = await _contract_check(sessions)
    assert (check.digest, check.reason) == (DIGEST, None)
    assert check.checked_at is not None
    assert lane.runner.inspections == [None, None]
    assert lane.builds.started == []


async def test_startup_registry_probe_does_not_hold_shared_build_lock(
    lane, sessions, monkeypatch
) -> None:
    """Settlement can lock the existing build while startup checks the registry."""
    await _select_policy(lane, sessions)
    async with sessions.begin() as session:
        session.add(
            PreparationBuild(
                deployment=DEPLOYMENT,
                workflow_id=lane.request.workflow_id,
                kind="runner_image",
                environment="gcpbatch",
                state="building",
                run_id="run-1",
            )
        )

    startup_inspecting = asyncio.Event()
    release_startup = asyncio.Event()
    original_preparation_row = lane.service._preparation_row
    bound_timeout = False

    async def pause_registry_inspect(reference: str | None = None):
        """Hold startup inside the external registry probe."""
        lane.runner.inspections.append(reference)
        startup_inspecting.set()
        await asyncio.wait_for(release_startup.wait(), timeout=5)
        return ["gcpbatch_probe_failed: registry unavailable"], None

    async def short_lock_timeout(session, workflow_id: str, **options):
        """Bound a competing Postgres row lock attempt to this session."""
        nonlocal bound_timeout
        if bound_timeout:
            bound_timeout = False
            await session.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
        return await original_preparation_row(session, workflow_id, **options)

    monkeypatch.setattr(lane.runner, "inspect_runner_image", pause_registry_inspect)
    monkeypatch.setattr(lane.service, "_preparation_row", short_lock_timeout)
    startup = asyncio.create_task(lane.service.prepare_runner_images())
    settlement_error: Exception | None = None
    settled: list[UUID] | None = None
    try:
        await asyncio.wait_for(startup_inspecting.wait(), timeout=5)
        bound_timeout = True
        try:
            settled = await asyncio.wait_for(
                lane.service.settle_preparation(
                    lane.request.workflow_id, "failed", "lock witness"
                ),
                timeout=3,
            )
        except (sa.exc.DBAPIError, TimeoutError) as exc:
            settlement_error = exc
        if settlement_error is None:
            settled_build = await _verdict(sessions, lane.request.workflow_id)
            assert (settled_build.state, settled_build.error) == (
                "failed",
                "lock witness",
            )
    finally:
        release_startup.set()
        startup_retry = await asyncio.wait_for(startup, timeout=5)

    assert settlement_error is None, (
        "settlement must take the existing build row while startup is inspecting"
    )
    assert settled == []
    assert startup_retry is True
    assert lane.runner.inspections[0] is None


@pytest.mark.parametrize(
    ("digest", "expected_reason"),
    [
        ("registry.test/ge/runner:latest", "runner image digest is invalid"),
        (
            REPOSITORY.rsplit("/", 1)[0] + "/other@sha256:" + "c" * 64,
            "runner image digest names another image",
        ),
    ],
    ids=["malformed", "foreign-repository"],
)
async def test_startup_refuses_malformed_or_foreign_configured_digests(
    lane, sessions, monkeypatch, digest, expected_reason
) -> None:
    """Malformed or foreign configured images stay refused and never become ready."""
    policy = await _select_policy(lane, sessions)

    async def inspect_configured_digest(reference: str | None = None):
        """Return the malformed or foreign configured image for startup to reject."""
        lane.runner.inspections.append(reference)
        return [], digest

    monkeypatch.setattr(lane.runner, "inspect_runner_image", inspect_configured_digest)
    assert await lane.service.prepare_runner_images() is False

    refused = await _contract_check(sessions)
    assert (refused.preparation_identity, refused.policy_updated_at) == (
        lane.identity,
        policy.updated_at,
    )
    assert refused.digest is None
    assert refused.reason == expected_reason
    assert refused.checked_at is not None
    assert lane.runner.inspections == [None]
    assert lane.builds.started == []
    async with sessions() as session:
        assert (
            await session.get(PreparationBuild, (DEPLOYMENT, lane.request.workflow_id))
            is None
        )


async def test_startup_retries_when_another_probe_supersedes_its_claim(
    lane, sessions, monkeypatch
) -> None:
    """A stale successful startup probe retries after a newer real claim."""
    policy = await _select_policy(lane, sessions)
    startup_inspecting = asyncio.Event()
    release_startup = asyncio.Event()
    inspections = 0

    async def inspect_runner_image(reference: str | None = None):
        """Pause startup after its claim while a newer claim is recorded."""
        nonlocal inspections
        inspections += 1
        lane.runner.inspections.append(reference)
        if inspections == 1:
            startup_inspecting.set()
            await asyncio.wait_for(release_startup.wait(), timeout=5)
        return [], DIGEST

    monkeypatch.setattr(lane.runner, "inspect_runner_image", inspect_runner_image)
    startup = asyncio.create_task(lane.service.prepare_runner_images())
    try:
        await asyncio.wait_for(startup_inspecting.wait(), timeout=5)
        newer_claim = await lane.service._claim_runner_contract(
            lane.runner, lane.request, "gcpbatch"
        )
        assert newer_claim is not None
    finally:
        release_startup.set()
        startup_retry = await asyncio.wait_for(startup, timeout=5)
    assert startup_retry is True
    async with sessions() as session:
        assert (
            await session.get(PreparationBuild, (DEPLOYMENT, lane.request.workflow_id))
            is None
        )
    claimed = await _contract_check(sessions)
    assert (claimed.preparation_identity, claimed.policy_updated_at) == (
        lane.identity,
        policy.updated_at,
    )
    assert (claimed.checked_at, claimed.digest, claimed.reason) == (None, None, None)

    assert await lane.service.prepare_runner_images() is False

    ready = await _verdict(sessions, lane.request.workflow_id)
    assert (ready.state, ready.digest, ready.exemplar_job_id) == (
        "ready",
        DIGEST,
        None,
    )
    verified = await _contract_check(sessions)
    assert (verified.preparation_identity, verified.policy_updated_at) == (
        lane.identity,
        policy.updated_at,
    )
    assert (verified.digest, verified.reason) == (DIGEST, None)
    assert verified.checked_at is not None
    assert lane.runner.inspections == [None, None]
    assert lane.builds.started == []


async def test_a_job_admitted_after_the_build_reads_the_row_and_never_waits(
    lane, sessions
) -> None:
    """Covers SC6: no `runner_image` wait and no registry probe of its own."""
    lane.runner.reasons = []
    await lane.service.prepare_runner_images()
    probes = len(lane.runner.inspections)
    [job_id] = await _jobs(sessions, 1, wait_reason="capacity")
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(wait_reason=None)
        )
        await session.commit()
    await lane.service.mark_waiting(job_id, "run-1")
    [row] = await _rows(sessions, [job_id])
    assert (row.wait_reason, row.runner_image_digest) == ("capacity", DIGEST)
    assert lane.runner.inspections[probes:] == []
    assert lane.builds.started == []


async def test_four_hundred_waiting_rows_are_released_by_one_update(
    lane, sessions
) -> None:
    """Covers R9: one build, one verification probe, one release; no row probes."""
    await _select_policy(lane, sessions)
    await lane.service.prepare_runner_images()
    ids = await _jobs(sessions, 400)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    probes = len(lane.runner.inspections)
    assert all(row.due_at is None for row in await _rows(sessions, ids))

    lane.builds.results["run-1"].set_result(DIGEST)
    verdict = await lane.service.await_preparation(
        lane.request.workflow_id, "runner_image", "run-1"
    )
    woken = await lane.service.settle_preparation(lane.request.workflow_id, *verdict)
    assert sorted(woken) == sorted(ids)
    assert lane.runner.inspections[probes:] == [DIGEST]
    assert all(row.look_at is not None for row in await _rows(sessions, ids))
    check = await _contract_check(sessions)
    assert (check.digest, check.reason) == (DIGEST, None)
    assert check.checked_at is not None

    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is False
    rows = await _rows(sessions, ids)
    assert {(r.wait_reason, r.runner_image_digest) for r in rows} == {(None, DIGEST)}
    assert lane.runner.inspections[probes:] == [DIGEST]
    assert lane.builds.started == ["run-1"]


async def test_stale_runner_contract_probes_cannot_finish_after_rotation(
    lane, sessions
) -> None:
    """The latest claim and A-to-B-to-A policy generation fence older results."""
    reference = lane.runner.runner_image_reference
    workflow_a = lane.request.workflow_id
    workflow_b = replace(lane.request, contract="d" * 16).workflow_id
    identity_a = preparation_identity(workflow_a, reference)
    identity_b = preparation_identity(workflow_b, reference)
    a0 = datetime.now(UTC) - timedelta(seconds=3)
    b1 = a0 + timedelta(seconds=1)
    a2 = a0 + timedelta(seconds=2)
    await _select_policy(
        lane, sessions, workflow_id=workflow_a, reference=reference, updated_at=a0
    )

    async with sessions.begin() as session:
        first_a = await claim_check(
            session, DEPLOYMENT, "gcpbatch", workflow_a, reference
        )
    async with sessions.begin() as session:
        latest_a = await claim_check(
            session, DEPLOYMENT, "gcpbatch", workflow_a, reference
        )
    assert first_a is not None and latest_a is not None and first_a != latest_a

    async with sessions.begin() as session:
        finished = await finish_check(
            session,
            DEPLOYMENT,
            "gcpbatch",
            first_a,
            digest=DIGEST,
            reason=None,
        )
    assert finished is None

    async with sessions.begin() as session:
        await session.execute(
            sa.update(RunnerPreparationPolicy)
            .where(
                RunnerPreparationPolicy.deployment == DEPLOYMENT,
                RunnerPreparationPolicy.environment == "gcpbatch",
            )
            .values(
                preparation_identity=identity_b,
                request_workflow_id=workflow_b,
                updated_at=b1,
            )
        )
    async with sessions.begin() as session:
        await session.execute(
            sa.update(RunnerPreparationPolicy)
            .where(
                RunnerPreparationPolicy.deployment == DEPLOYMENT,
                RunnerPreparationPolicy.environment == "gcpbatch",
            )
            .values(
                preparation_identity=identity_a,
                request_workflow_id=workflow_a,
                updated_at=a2,
            )
        )

    async with sessions.begin() as session:
        stale_after_return = await finish_check(
            session,
            DEPLOYMENT,
            "gcpbatch",
            latest_a,
            digest=DIGEST,
            reason=None,
        )
    assert stale_after_return is None
    check = await _contract_check(sessions)
    assert check.probe_id == latest_a
    assert check.policy_updated_at == a0
    assert check.checked_at is None and check.digest is None and check.reason is None

    async with sessions.begin() as session:
        current_a = await claim_check(
            session, DEPLOYMENT, "gcpbatch", workflow_a, reference
        )
    assert current_a is not None
    async with sessions.begin() as session:
        finished = await finish_check(
            session,
            DEPLOYMENT,
            "gcpbatch",
            current_a,
            digest=DIGEST,
            reason=None,
        )
    assert finished is not None
    check = await _contract_check(sessions)
    assert (check.preparation_identity, check.policy_updated_at, check.digest) == (
        identity_a,
        a2,
        DIGEST,
    )


async def test_a_probe_claim_skips_a_policy_being_removed(lane, sessions) -> None:
    """A claim never waits on the control worker's decision to remove its lane."""
    await _select_policy(lane, sessions)
    async with sessions.begin() as deleting:
        await deleting.execute(
            sa.delete(RunnerPreparationPolicy).where(
                RunnerPreparationPolicy.deployment == DEPLOYMENT,
                RunnerPreparationPolicy.environment == "gcpbatch",
            )
        )
        async with sessions.begin() as session:
            claim = await asyncio.wait_for(
                claim_check(
                    session,
                    DEPLOYMENT,
                    "gcpbatch",
                    lane.request.workflow_id,
                    lane.runner.runner_image_reference,
                ),
                timeout=1,
            )
        assert claim is None


async def test_a_build_settled_before_a_job_registers_lets_it_proceed(
    lane, sessions
) -> None:
    """A job registering after the verdict reads it and does not wait."""
    await lane.service.prepare_runner_images()
    lane.builds.results["run-1"].set_result(DIGEST)
    await lane.service.settle_preparation(lane.request.workflow_id, "ready", DIGEST)
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is False
    [row] = await _rows(sessions, [job_id])
    assert (row.wait_reason, row.runner_image_digest) == (None, DIGEST)


@pytest.mark.parametrize("settled", ["before the re-read", "after the re-read"])
async def test_a_build_settled_while_a_job_registers_still_releases_it(
    lane, sessions, monkeypatch, settled
) -> None:
    """Between the job's registration and its step's end, a settle either is read
    by the job's re-check or releases the job itself; it never misses it."""
    await lane.service.prepare_runner_images()
    [job_id] = await _jobs(sessions, 1)
    original = lane.service._preparation_row
    woken: list[UUID] = []
    calls = 0
    settling: asyncio.Task[Any] | None = None

    async def racing(session, workflow_id, **read):
        """Settle the build at the chosen point of the job's re-read."""
        nonlocal calls, settling
        calls += 1
        if calls != 2:
            return await original(session, workflow_id, **read)
        if settled == "before the re-read":
            woken.extend(
                await lane.service.settle_preparation(workflow_id, "ready", DIGEST)
            )
            return await original(session, workflow_id, **read)
        building = await original(session, workflow_id, **read)
        # The re-read's shared lock holds this settle until the job's step commits.
        settling = asyncio.create_task(
            lane.service.settle_preparation(workflow_id, "ready", DIGEST)
        )
        return building

    monkeypatch.setattr(lane.service, "_preparation_row", racing)
    waiting = await lane.service.prepare_wait(job_id, "run-1")
    if settling is not None:
        woken.extend(await settling)
    assert woken == [job_id]
    [row] = await _rows(sessions, [job_id])
    if settled == "before the re-read":
        assert waiting is False and row.runner_image_digest == DIGEST
    else:
        assert waiting is True and row.look_at is not None


async def test_a_job_registering_during_a_settle_waits_for_its_outcome(
    lane, sessions
) -> None:
    """A settle's release cannot see a registration it raced, and the job cannot see
    the settle's uncommitted verdict: the re-read waits out the settle instead."""
    await lane.service.prepare_runner_images()
    [job_id] = await _jobs(sessions, 1)
    async with sessions() as settling:
        verdict = await settling.get(
            PreparationBuild,
            (DEPLOYMENT, lane.request.workflow_id),
            with_for_update=True,
        )
        assert verdict is not None
        verdict.state, verdict.digest = "ready", DIGEST
        await settling.flush()
        look = asyncio.create_task(lane.service.prepare_wait(job_id, "run-1"))
        await asyncio.sleep(0.5)
        assert not look.done()
        await settling.commit()
    assert await look is False
    [row] = await _rows(sessions, [job_id])
    assert row.runner_image_digest == DIGEST


async def test_a_timed_out_attempt_restarts_the_build_and_its_rows_keep_waiting(
    lane, sessions
) -> None:
    """A build that times out restarts, and its rows keep waiting."""
    await lane.service.prepare_runner_images()
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        await lane.service.prepare_wait(job_id, "run-1")
    lane.builds.results["run-1"].set_exception(
        WorkflowFailureError(
            cause=TemporalTimeoutError(
                "Workflow timed out",
                type=TimeoutType.START_TO_CLOSE,
                last_heartbeat_details=[],
            )
        )
    )
    verdict, detail = await lane.service.await_preparation(
        lane.request.workflow_id, "runner_image", "run-1"
    )
    assert verdict == "restart"
    before = datetime.now(UTC)
    assert detail is not None
    assert await lane.service.restart_preparation(lane.request.workflow_id, detail) == (
        "run-2"
    )
    row = await _verdict(sessions, lane.request.workflow_id)
    assert (row.state, row.run_id, row.error) == ("building", "run-2", detail)
    for job in await _rows(sessions, ids):
        assert job.wait_reason == "runner_image"
        assert job.runner_image_run_id == "run-2"
        assert job.runner_image_error is None
        assert job.runner_image_started_at is not None
        assert job.runner_image_started_at >= before - timedelta(seconds=1)
        assert job.last_error is not None and "Workflow timed out" in job.last_error


async def test_a_build_whose_own_steps_failed_fails_every_waiting_row(
    lane, sessions
) -> None:
    """A build's own failure fails each row waiting on it."""
    await lane.service.prepare_runner_images()
    ids = await _jobs(sessions, 3)
    for job_id in ids:
        await lane.service.prepare_wait(job_id, "run-1")
    lane.builds.results["run-1"].set_exception(
        WorkflowFailureError(
            cause=ApplicationError("Dockerfile step 7 failed", type="build_failed")
        )
    )
    verdict = await lane.service.await_preparation(
        lane.request.workflow_id, "runner_image", "run-1"
    )
    assert verdict[0] == "failed"
    woken = await lane.service.settle_preparation(lane.request.workflow_id, *verdict)
    assert sorted(woken) == sorted(ids)
    for job_id in ids:
        await lane.service.prepare_wait(job_id, "run-1")
    rows = await _rows(sessions, ids)
    assert {row.status for row in rows} == {RunStatus.FAILED}
    assert all("Dockerfile step 7 failed" in (row.last_error or "") for row in rows)


async def test_an_unreachable_build_cluster_is_retried_and_fails_no_row(
    lane, sessions
) -> None:
    """An unreachable cluster raises for a retry and fails no row."""
    await lane.service.prepare_runner_images()
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        await lane.service.prepare_wait(job_id, "run-1")
    lane.builds.results["run-1"].set_exception(
        RPCError("connection refused", RPCStatusCode.UNAVAILABLE, b"")
    )
    with pytest.raises(RPCError):
        await lane.service.await_preparation(
            lane.request.workflow_id, "runner_image", "run-1"
        )
    assert (await _verdict(sessions, lane.request.workflow_id)).state == "building"
    rows = await _rows(sessions, ids)
    assert {(r.status, r.wait_reason) for r in rows} == {
        (RunStatus.PENDING, "runner_image")
    }


async def test_a_finished_dataset_publish_releases_its_waiting_rows(
    lane, sessions
) -> None:
    """A finished dataset publish releases every row waiting on it."""
    ids = await _jobs(sessions, 2, wait_reason="image_publish")
    workflow_id = "dataset-images/plain/acme"
    async with sessions() as session:
        await lane.service._await_publish(session, workflow_id)
        await session.commit()
    assert (await _verdict(sessions, workflow_id)).state == "building"
    lane.builds.published.set()
    verdict = await lane.service.await_preparation(workflow_id, "image_publish", None)
    woken = await lane.service.settle_preparation(workflow_id, *verdict)
    assert sorted(woken) == sorted(ids)
    assert all(row.look_at is not None for row in await _rows(sessions, ids))


async def test_each_dispatcher_pass_starts_awaiters_with_use_existing(lane) -> None:
    """A second pass re-sends the same id with USE_EXISTING, so one awaiter runs."""
    from temporalio.common import WorkflowIDConflictPolicy

    from ge_core.config import TemporalSettings
    from ge_worker.activities import JobActivities

    await lane.service.prepare_runner_images()
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    starts: list[tuple[str, Any]] = []

    class Client:
        """A Temporal client that records each start."""

        async def start_workflow(self, name: str, request: Any, **kwargs: Any) -> None:
            """Record the workflow id and conflict policy."""
            starts.append((kwargs["id"], kwargs["id_conflict_policy"]))

    activities = JobActivities(
        lane.service, Client(), TemporalSettings(), host_queue=None
    )  # type: ignore[arg-type]
    await activities.start_awaiters()
    await activities.start_awaiters()
    # Deployments on one namespace each wait on their own row, from their own queue.
    assert DEPLOYMENT in starts[0][0]
    expected = (
        awaiter_workflow_id(DEPLOYMENT, lane.request.workflow_id),
        WorkflowIDConflictPolicy.USE_EXISTING,
    )
    assert starts == [expected, expected]


async def test_the_awaiter_restarts_once_after_its_backoff_then_settles() -> None:
    """The awaiter restarts after its backoff, then settles on the next outcome."""
    calls: list[tuple[str, Any]] = []
    outcomes = [
        AwaiterOutcome("restart", "Workflow timed out"),
        AwaiterOutcome("ready", DIGEST),
    ]

    @activity.defn(name="preparation_await")
    async def await_build(request: AwaiterInput) -> AwaiterOutcome:
        """Record the attempt and return the next outcome."""
        calls.append(
            ("await", (request.run_id, activity.info().current_attempt_scheduled_time))
        )
        return outcomes.pop(0)

    @activity.defn(name="preparation_restart")
    async def restart(request: AwaiterInput) -> str | None:
        """Record the restart and name the new run."""
        calls.append(("restart", request.outcome))
        return "run-2"

    @activity.defn(name="preparation_settle")
    async def settle(request: AwaiterInput) -> int:
        """Record the settled outcome."""
        calls.append(("settle", request.outcome))
        return 0

    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"awaiter-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[PreparationAwaiterWorkflow],
            activities=[await_build, restart, settle],
        ):
            result = await env.client.execute_workflow(
                PreparationAwaiterWorkflow.run,
                AwaiterInput(
                    workflow_id="runner-image/v2/x", kind="runner_image", run_id="run-1"
                ),
                id=awaiter_workflow_id(DEPLOYMENT, "runner-image/v2/x"),
                task_queue=queue,
            )
    assert result == "ready"
    assert [name for name, _ in calls] == ["await", "restart", "await", "settle"]
    (first_run, first_at), (second_run, second_at) = calls[0][1], calls[2][1]
    assert (first_run, second_run) == ("run-1", "run-2")
    assert second_at - first_at >= RESTART_BACKOFF
    assert calls[3][1] == AwaiterOutcome("ready", DIGEST)


async def test_a_moved_runner_contract_starts_its_own_build_and_keeps_the_old_verdict(
    lane, sessions
) -> None:
    """A deploy that moves the toolchain builds the new contract at worker start."""
    lane.runner.reasons = []
    await lane.service.prepare_runner_images()
    old = lane.request.workflow_id
    lane.runner.request = replace(lane.request, contract="d" * 16)
    lane.runner.reasons = ["runner_image_behind_contract: old"]
    await lane.service.prepare_runner_images()
    assert lane.runner.request.workflow_id != old
    assert (await _verdict(sessions, old)).state == "ready"
    moved = await _verdict(sessions, lane.runner.request.workflow_id)
    assert (moved.state, moved.run_id) == ("building", "run-1")


async def test_an_unreadable_registry_holds_a_queued_row_without_failing_it(
    lane, sessions
) -> None:
    """With no verdict and the registry down, the held head owns the retry deadline."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    [row] = await _rows(sessions, [job_id])
    assert row.status is RunStatus.PENDING and row.runner_image_error is None
    assert row.last_error == "Preparing runner image: waiting for registry"
    assert row.runner_image_held_at is not None
    assert row.due_at is not None and row.runner_image_retry_at == row.due_at
    assert lane.builds.started == []


async def test_one_held_row_per_contract_retries_and_its_success_wakes_the_rest(
    lane, sessions
) -> None:
    """Covers SC1 in an outage: 3 held rows cost one look per pass, not three."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 3)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    heads = await lane.service.held_preparation_heads()
    assert len(heads) == 1 and heads[0] in ids
    probes = len(lane.runner.inspections)

    lane.runner.reasons = []
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == heads[0])
            .values(runner_image_retry_at=sa.func.now(), due_at=sa.func.now())
        )
        await session.commit()
    assert await lane.service.prepare_wait(heads[0], "run-1") is False
    assert len(lane.runner.inspections) == probes + 1
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[heads[0]].runner_image_held_at is None
    others = [rows[job_id] for job_id in ids if job_id != heads[0]]
    assert all(row.look_at is not None for row in others)
    assert all(row.runner_image_held_at is None for row in others)
    assert await lane.service.held_preparation_heads() == []


class _SignalClient:
    """A Temporal client that records each workflow it is asked to wake."""

    def __init__(self) -> None:
        """Nothing woken yet."""
        self.woken: list[str] = []

    def get_workflow_handle(self, workflow_id: str) -> Any:
        """A handle whose `signal` records *workflow_id*."""
        woken = self.woken

        class Handle:
            """Signals one workflow."""

            async def signal(self, name: str) -> None:
                """Record the wake."""
                woken.append(workflow_id)

        return Handle()

    async def start_workflow(self, *args: Any, **kwargs: Any) -> None:
        """Accept an awaiter start."""


async def test_held_runner_image_rows_are_not_retried_by_an_ordinary_dispatcher_pass(
    lane, sessions
) -> None:
    """Every unrelated wake runs `start_awaiters`; a down registry is retried by its own
    row, so a busy hour no longer probes it at pass rate."""
    from ge_core.config import TemporalSettings
    from ge_worker.activities import JobActivities, job_workflow_id

    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 3)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service,
        client,  # type: ignore[arg-type]
        TemporalSettings(),
        host_queue=None,
    )

    for _ in range(3):
        await activities.start_awaiters()
    assert client.woken == []

    [head] = await lane.service.held_preparation_heads()
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head)
            .values(runner_image_retry_at=sa.func.now(), due_at=sa.func.now())
        )
        await session.commit()
    assert await activities.retry_held_preparation() == 1
    assert client.woken == [job_workflow_id(head)]


async def test_a_released_row_that_proceeds_wakes_no_one(lane, sessions) -> None:
    """Rows the awaiter released are not held: their looks start no cascade."""
    await lane.service.prepare_runner_images()
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    assert await lane.service.held_preparation_heads() == []
    woken = await lane.service.settle_preparation(
        lane.request.workflow_id, "ready", DIGEST
    )
    assert sorted(woken) == sorted(ids)
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id.in_(ids))
            .values(look_at=None)
        )
        await session.commit()
    assert await lane.service.prepare_wait(ids[0], "run-1") is False
    [other] = await _rows(sessions, [ids[1]])
    assert other.look_at is None
