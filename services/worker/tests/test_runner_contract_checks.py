"""Selected runner contract checks and startup verdicts."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_preparation_awaiter import (
    DEPLOYMENT,
    DIGEST,
    REPOSITORY,
    _contract_check,
    _jobs,
    _rows,
    _select_policy,
    _verdict,
)
from test_preparation_awaiter import lane as lane  # noqa: F811
from test_preparation_awaiter import sessions as sessions  # noqa: F811

from ge_api.db.tables import (
    JobSubmission,
    PreparationBuild,
    RunnerContractCheck,
    RunnerPreparationPolicy,
)
from ge_core.ports.runner import RunStatus
from ge_core.runner_images import RunnerImageRequest
from ge_worker.runner_contract_checks import claim_check, finish_check
from ge_worker.runner_policy import preparation_identity


async def test_rejected_selected_build_replaces_ready_contract_check(
    lane, sessions, monkeypatch
) -> None:
    """A rejected selected build cannot leave its policy marked ready."""
    await _select_policy(lane, sessions)
    async with sessions() as session:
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
        await session.commit()

    lane.runner.reasons = []
    assert await lane.service.prepare_runner_images() is False
    before = await _contract_check(sessions)
    assert (before.digest, before.reason) == (DIGEST, None)
    assert before.checked_at is not None
    build = await _verdict(sessions, lane.request.workflow_id)
    assert (build.state, build.run_id) == ("building", "run-1")

    refusal = "runner_image_behind_contract: selected contract changed"
    inspect = lane.runner.inspect_runner_image

    async def reject_published_image(reference: str | None = None):
        """Permanently refuse the exact build under the current policy."""
        if reference == DIGEST:
            lane.runner.inspections.append(reference)
            return [refusal], None
        return await inspect(reference)

    monkeypatch.setattr(lane.runner, "inspect_runner_image", reject_published_image)
    assert (
        await lane.service.settle_preparation(lane.request.workflow_id, "ready", DIGEST)
        == []
    )

    expected_error = f"prepared runner image is incompatible: {refusal}"
    settled = await _verdict(sessions, lane.request.workflow_id)
    assert (settled.state, settled.error) == ("failed", expected_error)
    current = await _contract_check(sessions)
    assert current.preparation_identity == lane.identity
    assert current.digest is None
    assert current.reason == expected_error
    assert current.checked_at is not None and current.checked_at >= before.checked_at
    assert lane.runner.inspections == [None, DIGEST]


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
