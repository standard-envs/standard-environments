"""The reconciler settles what it retires and survives one failing allocation."""

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from botocore.exceptions import ClientError

from ge_core.adapters.aws_batch_runner import AwsBatchRunner
from ge_core.aws_batch.handle import AwsBatchHandle, AwsPhaseRecord
from ge_core.aws_batch.models import AllocationIntent, FleetResult, Resources
from ge_core.ports.runner import RuntimeState


class Journal:
    """Yields rows the way ge_worker.aws_batch_journal._intent builds them."""

    def __init__(self, *intents):
        self.rows = list(intents)
        self.settled = []

    async def intents(self):
        for intent in self.rows:
            yield intent.model_copy(deep=True)

    async def settle(self, intent):
        self.settled.append(intent.model_copy(deep=True))
        self.rows = [intent if r.id == intent.id else r for r in self.rows]

    async def lookup(self, job_id, phase):
        return None


def intent(job_id, *, state, instance_ids, age_seconds):
    return AllocationIntent(
        group_id=job_id,
        phase="agent",
        region="us-east-2",
        slot_ids=[job_id],
        resources=Resources(vcpus=4, memory_mib=6144, disk_gib=100),
        instance_types=[],
        subnets={},
        deadline=datetime.now(UTC) - timedelta(seconds=age_seconds),
        settled_at=datetime.now(UTC) - timedelta(seconds=age_seconds + 20),
        state=state,
        instance_ids=instance_ids,
    )


def make_runner(journal, *, load=None):
    runner = object.__new__(AwsBatchRunner)
    runner.registry_credentials = None
    runner.settings = SimpleNamespace(startup_seconds=300)
    runner.regions = {"us-east-2": SimpleNamespace(bucket="bucket")}
    runner._allocation_journal = journal
    runner.fleet = SimpleNamespace(
        recover=AsyncMock(return_value=FleetResult()), terminate=AsyncMock()
    )
    runner._load = AsyncMock(return_value=load)
    runner._retire_instance = AsyncMock(return_value=True)
    runner._stop = AsyncMock()
    runner.runtime_state = AsyncMock(return_value=RuntimeState.INACTIVE)
    runner._delete_secrets = AsyncMock(return_value=[])
    return runner


async def test_retired_hosts_settle_their_intent_so_the_next_sweep_skips_it():
    """Live rerun (PR 248): four settled acquisitions were re-terminated every tick."""
    job_id = uuid4()
    journal = Journal(
        intent(job_id, state="acquired", instance_ids=["i-058d3b8f"], age_seconds=4000)
    )
    runner = make_runner(journal)
    report = await runner.reconcile([], [job_id])
    assert report.released_instances == ["i-058d3b8f"]
    assert journal.settled[-1].state == "released"
    await runner.reconcile([], [job_id])
    assert runner._retire_instance.await_count == 1


async def test_a_host_still_leased_by_an_active_job_keeps_its_intent_open():
    job_id = uuid4()
    typed = AwsBatchHandle(
        job_id=job_id,
        resources=Resources(vcpus=4, memory_mib=6144, disk_gib=100),
        agent=AwsPhaseRecord(
            region="us-east-2",
            bucket="bucket",
            instance_id="i-0374d08c",
            allocation_id=uuid4(),
        ),
    )
    journal = Journal(
        intent(job_id, state="acquired", instance_ids=["i-0374d08c"], age_seconds=4000)
    )
    runner = make_runner(journal, load=typed)
    await runner.reconcile([job_id], [job_id])
    assert journal.settled == []
    runner._retire_instance.assert_not_awaited()


async def test_released_intents_are_left_alone():
    job_id = uuid4()
    journal = Journal(
        intent(job_id, state="released", instance_ids=["i-01fbe9f2"], age_seconds=4000)
    )
    runner = make_runner(journal)
    await runner.reconcile([], [job_id])
    runner.fleet.recover.assert_not_awaited()
    runner.fleet.terminate.assert_not_awaited()
    assert journal.settled == []


async def test_a_settled_job_is_skipped_on_the_next_reconcile_sweep():
    """229a #3: reconciliation revisited every historical job on every
    sweep forever; a settled marker on the handle must let it skip a job
    whose cleanup already proved inactive."""
    job_id = uuid4()
    typed = AwsBatchHandle(
        job_id=job_id,
        resources=Resources(vcpus=4, memory_mib=6144, disk_gib=100),
        agent=AwsPhaseRecord(
            region="us-east-2",
            bucket="bucket",
            instance_id="i-1",
            allocation_id=uuid4(),
        ),
    )
    journal = Journal()
    runner = make_runner(journal, load=typed)
    runner._save = AsyncMock()
    await runner.reconcile([], [job_id])
    assert typed.reconcile_settled is True
    runner._stop.assert_awaited_once()
    await runner.reconcile([], [job_id])
    runner._stop.assert_awaited_once()


async def test_one_failing_allocation_does_not_stop_the_sweep(caplog):
    first, second = uuid4(), uuid4()
    journal = Journal(
        intent(first, state="unknown", instance_ids=[], age_seconds=60),
        intent(second, state="unknown", instance_ids=[], age_seconds=60),
    )
    runner = make_runner(journal)
    denied = ClientError(
        {
            "Error": {
                "Code": "UnauthorizedOperation",
                "Message": "You are not authorized to perform this operation.",
            }
        },
        "TerminateInstances",
    )
    runner.fleet.terminate = AsyncMock(side_effect=[denied, None])
    target = logging.getLogger("ge_core.adapters.aws_batch_runner")
    # Alembic's fileConfig in the suite disables pre-existing loggers.
    target.disabled = False
    target.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.ERROR, logger=target.name):
            report = await runner.reconcile([], [first, second])
    finally:
        target.removeHandler(caplog.handler)
    assert report.failed == [str(journal.rows[0].id)]
    assert [s.state for s in journal.settled] == ["released"]
    assert journal.settled[0].slot_ids == [second]
    assert any(str(journal.rows[0].id) in r.getMessage() for r in caplog.records)
