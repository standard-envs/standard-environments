"""A resumed no-VM preparation hold reacquires the shared durable VM ceiling."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_durability import FakeRunner, make_service
from test_runner_preparation_capacity_recovery import _held_handle

from ge_api.db.tables import JobSubmission, RunnerHandle, RunnerPreparationPolicy
from ge_api.services.runner_handles import PostgresHandleStore
from ge_api.testing import HANG_GUARD_S
from ge_core.gcp_batch.handle import GcpBatchHandle
from ge_core.ports.runner import RunStatus
from ge_core.runner_images import (
    RunnerPreparationPending,
    prepare_before_launch,
)
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings
from ge_worker.testing import (
    select_runner_policy,
    synthetic_preparation_identity,
    synthetic_runner_request,
)


class SlotCrash(BaseException):
    """Crash after the durable claim and before an external VM is created."""


async def _rows(factory, *, quota=False):
    """Commit two no-VM holds and one replacement admitted against their vacancy."""
    ids = []
    async with factory() as session:
        for index in range(3):
            row = await store.enqueue(
                session, harbor_job_config={}, environment="gcpbatch"
            )
            row.status = RunStatus.RUNNING if index < 2 else RunStatus.PENDING
            row.workflow_run_id = f"owner-{index}"
            if index < 2:
                row.external_ref = _held_handle(row.job_id, quota=quota)
            else:
                row.wait_reason = "capacity"
                row.runner_image_workflow_id = synthetic_preparation_identity()
                row.runner_image_digest = "registry.test/ge/runner@sha256:" + "a" * 64
            ids.append(row.job_id)
        await session.commit()
        admission = make_service(
            session, FakeRunner(), WorkerSettings(max_concurrent_vms=1)
        )
        admission._services = replace(
            admission._services, runners={"gcpbatch": FakeRunner()}
        )
        admission._sessionmaker = factory
        await select_runner_policy(
            session,
            admission.deployment,
            synthetic_runner_request(),
            "registry.test/ge/runner:main",
        )
        await session.commit()
        assert await admission.admit() == [ids[2]]
    return ids


async def _cleanup(factory, ids):
    """Remove only committed rows this physical transaction test owns."""
    async with factory() as session:
        await session.execute(
            sa.delete(RunnerHandle).where(RunnerHandle.job_id.in_(ids))
        )
        await session.execute(
            sa.delete(JobSubmission).where(JobSubmission.job_id.in_(ids))
        )
        await session.execute(
            sa.delete(RunnerPreparationPolicy).where(
                RunnerPreparationPolicy.deployment == "local",
                RunnerPreparationPolicy.environment == "gcpbatch",
            )
        )
        await session.commit()


class PhaseCapacityAdapter:
    """Delegate lease serialization to the production GCP provider capability."""

    from ge_core.adapters.gcp_batch_runner import GcpBatchRunner as _Gcp

    def __init__(self, handles):
        """Share the durable handle rows across independent worker instances."""
        self.handles = handles

    def inspect_preparation_slot(self, external_ref):
        """Use the real provider's phase allocation inspection."""
        return self._Gcp.inspect_preparation_slot(external_ref)

    def claim_preparation_slot(self, external_ref, acquired_at):
        """Use the real provider's immutable slot serialization."""
        return self._Gcp.claim_preparation_slot(external_ref, acquired_at)

    async def restore_preparation_slot(self, external_ref):
        """Commit the slot claim through the same store as the production adapter."""
        typed = GcpBatchHandle.model_validate_json(external_ref)
        await self.handles.save(typed.job_id, "gcpbatch", external_ref)


def _service(factory, creates, *, crash=True):
    """Use the actual poll callback and owner fencing with an observable provider."""
    service = JobService.__new__(JobService)
    service._sessionmaker = factory
    service._settings = WorkerSettings(max_concurrent_vms=1)
    adapter = PhaseCapacityAdapter(PostgresHandleStore(factory))
    service._services = SimpleNamespace(runner_for=lambda _, kind=None: adapter)
    service._prepare_runner_image = AsyncMock(return_value=None)
    service._schedule_live_preview = lambda _: None
    service._retire_live_if_terminal = lambda *_: None

    async def phase_status(job, handle, *, session=None):
        """GCP adopts existing jobs first; this absent intended job must prepare."""
        try:
            await prepare_before_launch()
        except RunnerPreparationPending:
            return handle
        async with factory() as reader:
            durable = await reader.get(JobSubmission, job.job_id)
            typed = GcpBatchHandle.model_validate_json(durable.external_ref)
            saved = await PostgresHandleStore(factory).load(job.job_id)
            assert saved is not None
            stored = GcpBatchHandle.model_validate_json(saved)
            assert (
                stored.live().runner_preparation_slot_acquired_at
                == typed.live().runner_preparation_slot_acquired_at
            )
            creates.append(
                (
                    job.job_id,
                    getattr(typed.live(), "runner_preparation_slot_acquired_at", None),
                )
            )
        if crash:
            raise SlotCrash()
        live = typed.live().model_copy(
            update={"job_name": "new-grader", "runner_preparation_held_at": None}
        )
        return handle.model_copy(
            update={
                "external_ref": typed.model_copy(
                    update={typed.phase.value: live}
                ).model_dump_json()
            }
        )

    service._runner_status = phase_status
    return service


@pytest.mark.parametrize("quota", [False, True])
async def test_vm_slot_blocks_held_resume_then_serializes_two_physical_callbacks(
    engine, quota
):
    """A replacement blocks resume; after release only one racing hold can claim."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    ids = await _rows(factory, quota=quota)
    creates = []
    services = [_service(factory, creates), _service(factory, creates)]
    try:
        results = await asyncio.gather(
            *(s.poll_once(ids[i], f"owner-{i}") for i, s in enumerate(services)),
            return_exceptions=True,
        )
        assert creates == []
        assert results == [True, True]
        async with factory() as session:
            replacement = await session.get(JobSubmission, ids[2])
            replacement.status = RunStatus.CANCELLED
            await session.commit()
        results = await asyncio.gather(
            *(s.poll_once(ids[i], f"owner-{i}") for i, s in enumerate(services)),
            return_exceptions=True,
        )
        assert len(creates) == 1
        assert creates[0][1] is not None
        assert sum(isinstance(value, SlotCrash) for value in results) == 1
        async with factory() as reader:
            assert await store.running_count(reader, environments=["gcpbatch"]) == 2
            assert (
                await store.quota_waiting_count(
                    reader, environments=["gcpbatch"], include_runner_preparation=True
                )
                == 1
            )
            held = await reader.get(JobSubmission, creates[0][0])
            typed = GcpBatchHandle.model_validate_json(held.external_ref)
            assert typed.live().runner_preparation_held_at is not None
            assert typed.live().runner_preparation_slot_acquired_at == creates[0][1]
        winner = ids.index(creates[0][0])
        recovered = _service(factory, creates, crash=False)
        assert await recovered.poll_once(ids[winner], f"owner-{winner}")
        assert len(creates) == 2
        assert creates[1][1] == creates[0][1]
    finally:
        await _cleanup(factory, ids)


async def test_vm_slot_owner_loss_after_commit_refuses_provider_create(
    engine, monkeypatch
):
    """A replacement workflow taking ownership after the claim prevents creation."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    ids = await _rows(factory)
    creates = []
    service = _service(factory, creates)
    original = AsyncSession.scalar

    async def takeover(session, statement, **kwargs):
        """Take over only after the slot checkpoint releases its row lock."""
        if statement._for_update_arg is None and statement.get_execution_options().get(
            "populate_existing"
        ):
            async with factory() as replacement:
                row = await replacement.get(JobSubmission, ids[0])
                row.workflow_run_id = "new-owner"
                await replacement.commit()
        return await original(session, statement, **kwargs)

    monkeypatch.setattr(AsyncSession, "scalar", takeover)
    try:
        async with factory() as session:
            row = await session.get(JobSubmission, ids[2])
            row.status = RunStatus.CANCELLED
            await session.commit()
        with pytest.raises(store.StaleRun):
            await service.poll_once(ids[0], "owner-0")
        assert creates == []
    finally:
        await _cleanup(factory, ids)


@pytest.mark.parametrize("quota", [False, True])
async def test_vm_slot_marker_prevents_double_deduction_of_overlapping_holds(
    session, quota
):
    """Neither a quota hold nor a preparation hold can deduct a claimed VM slot."""
    row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
    row.status = RunStatus.RUNNING
    typed = GcpBatchHandle.model_validate_json(_held_handle(row.job_id, quota=quota))
    live = typed.live().model_copy(
        update={"runner_preparation_slot_acquired_at": datetime.now(UTC)}
    )
    row.external_ref = typed.model_copy(
        update={typed.phase.value: live}
    ).model_dump_json()
    await session.flush()
    assert (
        await store.quota_waiting_count(
            session, environments=["gcpbatch"], include_runner_preparation=True
        )
        == 0
    )


async def test_resumed_agent_group_observer_completes_under_slot_owner_lock(
    isolated_engine,
):
    """The real observer's decider FK cannot deadlock its owning poll session."""
    from test_run_group_concurrency import _seed_capped_group

    from ge_api.db.tables import User
    from ge_core.gcp_batch.handle import BatchPhase
    from ge_core.gcp_batch.placement import DEFAULT_US_PLACEMENTS, as_eligible
    from ge_core.ports.identity import Role
    from ge_worker.placement_observer import PlacementDecisionObserver
    from ge_worker.run_group_concurrency import run_group_concurrency_for_tick

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        session.add(User(user_id="slot-observer-owner", role=Role.ADMIN))
        await session.flush()
        group_id, jobs = await _seed_capped_group(
            session, submitted_by="slot-observer-owner", max_concurrency=1, count=2
        )
        job, sibling = jobs
        job.status = RunStatus.RUNNING
        job.workflow_run_id = "group-owner"
        job.external_ref = _held_handle(job.job_id, phase=BatchPhase.AGENT)
        job_id, sibling_id = job.job_id, sibling.job_id
        await store.seed_placement_decision(
            session,
            group_id=group_id,
            candidate_index=0,
            region=DEFAULT_US_PLACEMENTS[0].region,
            zone=DEFAULT_US_PLACEMENTS[0].zones[0],
            machine_type="e2-standard-4",
        )
        await session.commit()

    async def fit(*_, **__):
        """A real group decision moves to the next declared eligible candidate."""
        return as_eligible(1, DEFAULT_US_PLACEMENTS[1], "e2-standard-4"), None, 0.0, 0.0

    observer = PlacementDecisionObserver(
        factory,
        job_id=job_id,
        placements=DEFAULT_US_PLACEMENTS,
        group_eligible_from=fit,
    )
    creates = []
    service = _service(factory, creates, crash=False)

    async def phase_status(job, handle, *, session=None):
        """Run the real observer after the actual worker slot callback."""
        await prepare_before_launch()
        await observer.attempt_started(
            0,
            DEFAULT_US_PLACEMENTS[0].region,
            DEFAULT_US_PLACEMENTS[0].zones[0],
            "e2-standard-4",
            0,
            phase="agent",
        )
        creates.append(job.job_id)
        return handle.model_copy(update={"external_ref": job.external_ref})

    service._runner_status = phase_status
    # Review (2026-11-24), shown invalid: HANG_GUARD_S is the shared hang
    # guard for awaited work, not a projection budget. PROJECTION_HANG_S is
    # absent from the tree. The observer uses this guard on purpose.
    assert await asyncio.wait_for(
        service.poll_once(job_id, "group-owner"), timeout=HANG_GUARD_S
    )
    assert creates == [job_id]
    async with factory() as session:
        decision = await store.placement_decision(session, group_id, for_update=False)
        assert decision.candidate_index == 1
        admission = await run_group_concurrency_for_tick(
            session, candidate_job_ids={sibling_id}
        )
        assert sibling_id in admission.blocked_job_ids


async def test_slot_checkpoint_releases_lock_and_fences_owner_update(engine):
    """An owner update commits while `owned` is open, yet cannot authorize the
    captured phase."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    ids = await _rows(factory)
    service = _service(factory, [])
    try:
        async with factory() as session:
            replacement = await session.get(JobSubmission, ids[2])
            replacement.status = RunStatus.CANCELLED
            await session.commit()
        async with service._owned_session(ids[0], "owner-0") as owned:
            row = await owned.get(JobSubmission, ids[0])
            assert await service._reacquire_prepared_vm_slot(owned, row)
            async with factory() as challenger:
                # NOWAIT fails at once if `owned` holds the job row. The trigger's
                # run_list_asks row is new, so it can't be locked; `owned` writes none.
                await challenger.execute(
                    sa.select(JobSubmission.job_id)
                    .where(JobSubmission.job_id == ids[0])
                    .with_for_update(nowait=True, key_share=True)
                )
                await challenger.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == ids[0])
                    .values(workflow_run_id="new-owner")
                )
                await challenger.commit()
                assert (
                    await challenger.get(JobSubmission, ids[0])
                ).workflow_run_id == "new-owner"
            with pytest.raises(store.StaleRun):
                await service._checkpoint_runner_preparation(
                    owned, row, row.external_ref, False
                )
    finally:
        await _cleanup(factory, ids)


async def test_deducted_idle_phase_without_capacity_capability_fails_before_create(
    engine,
):
    """An adapter cannot consume a vacated slot without the durable lease protocol."""
    from ge_core.ports.runner import RunHandle
    from ge_worker.service import PollOutcome

    factory = async_sessionmaker(engine, expire_on_commit=False)
    ids = await _rows(factory)
    creates = []
    service = _service(factory, creates)
    service._services = SimpleNamespace(
        runner_for=lambda _, kind=None: SimpleNamespace()
    )
    service._runner_cancel = AsyncMock(
        return_value=RunHandle(job_id=ids[0], status=RunStatus.CANCELLED)
    )
    service._claim_and_finish_observed_terminal = AsyncMock(
        return_value=PollOutcome(job_id=ids[0], status=RunStatus.FAILED)
    )
    try:
        assert not await service.poll_once(ids[0], "owner-0")
        assert creates == []
        service._runner_cancel.assert_awaited_once()
        async with factory() as reader:
            assert (
                await reader.get(JobSubmission, ids[0])
            ).runner_image_error == "VM runner lacks phase capacity capability"
    finally:
        await _cleanup(factory, ids)


async def test_ordinary_future_vm_handle_stays_counted_without_gcp_parsing(
    engine, monkeypatch
):
    """A future VM that never vacated its slot needs no GCP handle or lease API."""
    import ge_worker.service as service_module

    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        row = await store.enqueue(session, harbor_job_config={}, environment="futurevm")
        row.status = RunStatus.RUNNING
        row.workflow_run_id = "future-owner"
        row.external_ref = '{"allocation":"provider-live"}'
        job_id = row.job_id
        await session.commit()
    monkeypatch.setattr(
        service_module, "VM_LANES", {*service_module.VM_LANES, "futurevm"}
    )
    service = _service(factory, [], crash=False)
    service._services = SimpleNamespace(
        runner_for=lambda _, kind=None: SimpleNamespace()
    )
    called = []

    async def future_status(job, handle, *, session=None):
        """The provider's own opaque JSON handle survives its ordinary phase gate."""
        await prepare_before_launch()
        called.append(job.job_id)
        return handle

    service._runner_status = future_status
    parser = AsyncMock(side_effect=AssertionError("future VM was parsed as GCP"))
    monkeypatch.setattr(GcpBatchHandle, "model_validate_json", parser)
    try:
        assert await service.poll_once(job_id, "future-owner")
        assert called == [job_id]
        parser.assert_not_called()
        async with factory() as reader:
            assert await store.running_count(reader, environments=["futurevm"]) == 1
            assert (
                await store.quota_waiting_count(
                    reader, environments=["futurevm"], include_runner_preparation=True
                )
                == 0
            )
    finally:
        await _cleanup(factory, [job_id])


@pytest.mark.parametrize("change", ["clear_claim", "advance_phase"])
async def test_same_owner_checkpoint_ref_change_blocks_actual_gcp_placement(
    engine, tmp_path, monkeypatch, change
):
    """A changed same-owner handle cannot authorize the old captured GCP phase."""
    from ge_core.gcp_batch.handle import BatchPhase, PhaseRecord
    from ge_core.gcp_batch.testing import Harness
    from ge_core.runner_images import runner_launch_preparation

    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
        row.status = RunStatus.RUNNING
        row.workflow_run_id = "same-owner"
        job_id = row.job_id
        await session.commit()
    h = Harness(tmp_path)
    h.runner._handles = PostgresHandleStore(factory)

    async def pending():
        """Build a real prepared manifest/secret handle with an idle agent phase."""
        raise RunnerPreparationPending()

    with runner_launch_preparation(pending):
        held = await h.launch(h.spec(job_id))
    assert h.batch.requests == []
    async with factory() as session:
        row = await session.get(JobSubmission, job_id)
        row.external_ref = held.external_ref
        await session.commit()
    service = _service(factory, [], crash=False)
    service._services = SimpleNamespace(runner_for=lambda _, kind=None: h.runner)
    original_read = AsyncSession.scalar
    changed_ref = []
    observed = []
    original_create = h.batch.create_job

    async def change_after_checkpoint(session, statement, **kwargs):
        """Replace only the handle after commit; the workflow owner stays identical."""
        if (
            statement._for_update_arg is None
            and statement.get_execution_options().get("populate_existing")
            and not changed_ref
        ):
            async with factory() as writer:
                current = await writer.get(JobSubmission, job_id)
                typed = GcpBatchHandle.model_validate_json(current.external_ref)
                if typed.live().runner_preparation_slot_acquired_at is None:
                    return await original_read(session, statement, **kwargs)
                assert typed.live().runner_preparation_slot_acquired_at is not None
                if change == "clear_claim":
                    live = typed.live().model_copy(
                        update={"runner_preparation_slot_acquired_at": None}
                    )
                    typed = typed.model_copy(update={typed.phase.value: live})
                else:
                    typed = typed.model_copy(
                        update={
                            "phase": BatchPhase.GRADER,
                            "grader": PhaseRecord(runner_preparation_held_at=h.now),
                        }
                    )
                current.external_ref = typed.model_dump_json()
                changed_ref.append(current.external_ref)
                assert current.workflow_run_id == "same-owner"
                await writer.commit()
        return await original_read(session, statement, **kwargs)

    async def create(request):
        """Record the durable capacity census at actual GCP provider creation."""
        async with factory() as reader:
            current = await reader.get(JobSubmission, job_id)
            typed = GcpBatchHandle.model_validate_json(current.external_ref)
            counted = await store.running_count(reader, environments=["gcpbatch"])
            counted -= await store.quota_waiting_count(
                reader, environments=["gcpbatch"], include_runner_preparation=True
            )
            observed.append(
                (
                    request.labels["ge-phase"],
                    typed.phase.value,
                    typed.live().runner_preparation_slot_acquired_at,
                    counted,
                )
            )
        return await original_create(request)

    async def actual_status(_, handle, *, session=None):
        """Exercise real _place beneath the actual worker preparation callback."""
        return await h.runner.status(handle)

    monkeypatch.setattr(AsyncSession, "scalar", change_after_checkpoint)
    service._runner_status = actual_status
    h.batch.create_job = create
    try:
        try:
            await service.poll_once(job_id, "same-owner")
        except store.StaleRun:
            pass
        else:
            pytest.fail(f"stale GCP placement reached the provider: {observed}")
        assert h.batch.requests == []
        assert observed == []
        async with factory() as reader:
            current = await reader.get(JobSubmission, job_id)
            assert current.external_ref == changed_ref[0]
            assert current.workflow_run_id == "same-owner"
    finally:
        await _cleanup(factory, [job_id])


async def test_vm_slot_handle_store_sql_failure_prevents_provider_create(engine):
    """A failed durable handle save cannot authorize an uncheckpointed allocation."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    ids = await _rows(factory)
    creates = []
    service = _service(factory, creates)

    class FailedHandleStore(PostgresHandleStore):
        """An incompatible store schema refuses the actual physical SQL write."""

        async def save(self, job_id, provider, handle):
            """Execute a write the installed schema cannot commit."""
            async with factory() as session, session.begin():
                await session.execute(
                    sa.text(
                        "INSERT INTO runner_handles "
                        "(job_id, provider, handle, unsupported_handle_column) "
                        "VALUES (:job_id, :provider, :handle, NULL)"
                    ),
                    {"job_id": job_id, "provider": provider, "handle": handle},
                )

    adapter = PhaseCapacityAdapter(FailedHandleStore(factory))
    service._services = SimpleNamespace(runner_for=lambda _, kind=None: adapter)

    async def phase_status(job, handle, *, session=None):
        """The provider would create immediately after its preparation callback."""
        await prepare_before_launch()
        creates.append(job.job_id)
        return handle

    service._runner_status = phase_status
    try:
        async with factory() as session:
            replacement = await session.get(JobSubmission, ids[2])
            replacement.status = RunStatus.CANCELLED
            await session.commit()
        assert await service.poll_once(ids[0], "owner-0") is True
        assert creates == []
        async with factory() as session:
            current = await session.get(JobSubmission, ids[0])
            typed = GcpBatchHandle.model_validate_json(current.external_ref)
            assert typed.live().runner_preparation_slot_acquired_at is not None
            counted = await store.running_count(session, environments=["gcpbatch"])
            counted -= await store.quota_waiting_count(
                session,
                environments=["gcpbatch"],
                include_runner_preparation=True,
            )
            assert counted == 1
        assert await PostgresHandleStore(factory).load(ids[0]) is None
    finally:
        await _cleanup(factory, ids)
