from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from ge_core.aws_batch.capacity import CapacityAcquirer, ranked_candidates
from ge_core.aws_batch.models import FleetResult, RegionalCapacity, Resources


class Journal:
    def __init__(self):
        self.intents = {}

    async def create(self, intent):
        assert intent.id not in self.intents
        self.intents[intent.id] = intent.model_copy(deep=True)

    async def settle(self, intent):
        self.intents[intent.id] = intent.model_copy(deep=True)


class Fleet:
    def __init__(self, available, journal):
        self.available = available
        self.journal = journal
        self.calls = []
        self.terminated = []

    async def acquire(self, intent):
        assert intent.id in self.journal.intents
        self.calls.append(intent)
        count = min(len(intent.slot_ids), self.available.get(intent.region, 0))
        self.available[intent.region] = self.available.get(intent.region, 0) - count
        return FleetResult(instance_ids=[f"{intent.id}-{i}" for i in range(count)])

    async def terminate(self, region, instance_ids):
        self.terminated.extend(instance_ids)


def region(name, count):
    return RegionalCapacity(
        region=name,
        available_instances=count,
        instance_types=["m6i.xlarge"],
        subnets={"az-1": "subnet-1"},
    )


@pytest.mark.parametrize("count", [1, 10, 500])
async def test_full_parallel_admission_without_sixteen_job_ceiling(count):
    slots = [uuid4() for _ in range(count)]
    journal = Journal()
    fleet = Fleet({"us-east-2": count}, journal)
    result = await CapacityAcquirer(fleet, journal).acquire(
        uuid4(),
        slots,
        Resources(vcpus=4, memory_mib=8192),
        [region("us-east-2", count)],
    )
    assert set(result.assignments) == set(slots)
    assert not result.refused and not result.unknown
    assert len(fleet.calls) == 1


async def test_partial_capacity_is_refused_without_resubmission():
    slots = [uuid4() for _ in range(500)]
    journal = Journal()
    fleet = Fleet({"a": 200, "b": 150}, journal)
    result = await CapacityAcquirer(fleet, journal).acquire(
        uuid4(),
        slots,
        Resources(vcpus=4, memory_mib=8192),
        [region("a", 250), region("b", 250)],
    )
    assert len(result.assignments) == 350
    assert len(result.refused) == 150
    assert len(fleet.calls) == 2
    assert set(result.assignments).isdisjoint(result.refused)


async def test_no_capacity_never_calls_fleet():
    journal = Journal()
    fleet = Fleet({}, journal)
    slots = [uuid4()]
    result = await CapacityAcquirer(fleet, journal).acquire(
        uuid4(), slots, Resources(vcpus=4, memory_mib=8192), [region("a", 0)]
    )
    assert result.refused == slots
    assert fleet.calls == []


async def test_late_allocation_is_terminated():
    now = datetime.now(UTC)
    clock = [now]
    journal = Journal()

    class LateFleet(Fleet):
        async def acquire(self, intent):
            response = await super().acquire(intent)
            clock[0] += timedelta(seconds=31)
            return response

    fleet = LateFleet({"a": 1}, journal)
    result = await CapacityAcquirer(fleet, journal, clock=lambda: clock[0]).acquire(
        uuid4(), [uuid4()], Resources(vcpus=4, memory_mib=8192), [region("a", 1)]
    )
    assert not result.assignments
    assert len(fleet.terminated) == 1
    assert next(iter(journal.intents.values())).state == "released"


def test_home_region_is_only_a_tiebreaker():
    home = region("us-east-2", 1)
    other = region("us-west-2", 1).model_copy(update={"recent_success_rate": 1})
    assert ranked_candidates([home, other], "us-east-2")[0] == other


async def test_expired_global_deadline_never_allocates():
    journal = Journal()
    fleet = Fleet({"a": 1}, journal)
    slot = uuid4()
    result = await CapacityAcquirer(fleet, journal).acquire(
        uuid4(),
        [slot],
        Resources(vcpus=4, memory_mib=8192),
        [region("a", 1)],
        deadline=datetime.now(UTC) - timedelta(seconds=1),
    )
    assert result.refused == [slot]
    assert fleet.calls == []


async def test_deadline_expiring_during_intent_write_never_allocates():
    now = [datetime.now(UTC)]

    class SlowJournal(Journal):
        async def create(self, intent):
            await super().create(intent)
            now[0] += timedelta(seconds=31)

    journal = SlowJournal()
    fleet = Fleet({"a": 1}, journal)
    slot = uuid4()
    result = await CapacityAcquirer(fleet, journal, clock=lambda: now[0]).acquire(
        uuid4(),
        [slot],
        Resources(vcpus=4, memory_mib=8192),
        [region("a", 1)],
    )
    assert result.refused == [slot]
    assert fleet.calls == []
    assert next(iter(journal.intents.values())).state == "released"


async def test_uncertain_intent_write_never_launches_or_refuses_as_known_empty():
    class BrokenJournal(Journal):
        async def create(self, intent):
            await super().create(intent)
            raise TimeoutError("unknown persistence result")

    journal = BrokenJournal()
    fleet = Fleet({"a": 1}, journal)
    slot = uuid4()
    result = await CapacityAcquirer(fleet, journal).acquire(
        uuid4(),
        [slot],
        Resources(vcpus=4, memory_mib=8192),
        [region("a", 1)],
    )
    assert result.unknown == [slot]
    assert result.refused == []
    assert fleet.calls == []


class RejectingFleet(Fleet):
    async def acquire(self, intent):
        from botocore.exceptions import ClientError

        raise ClientError(
            {
                "Error": {
                    "Code": "UnauthorizedOperation",
                    "Message": (
                        "You are not authorized to perform this operation. User: "
                        "arn:aws:iam::076463784618:user/ge-awsbatch-worker is not "
                        "authorized to perform: ec2:CreateFleet on resource: "
                        "arn:aws:ec2:us-east-2:076463784618:instance/* because no "
                        "identity-based policy allows the ec2:CreateFleet action. "
                        "Encoded authorization failure message: QXAhMIyWMZRb"
                    ),
                },
                "ResponseMetadata": {"HTTPStatusCode": 403},
            },
            "CreateFleet",
        )


async def test_a_rejected_fleet_request_is_logged_and_carries_its_aws_code(caplog):
    """Live rerun ee83a4c0 (PR 248): the CreateFleet denial botocore raised above
    vanished into "outcome is unknown"; the shape is the recorded ClientError."""
    import logging

    slot, journal = uuid4(), Journal()
    fleet = RejectingFleet({"us-east-2": 1}, journal)
    # Alembic's fileConfig elsewhere in the suite disables pre-existing loggers;
    # re-enable this one and capture on it directly (see test_verifier_parity).
    target = logging.getLogger("ge_core.aws_batch.capacity")
    target.disabled = False
    target.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.ERROR, logger=target.name):
            result = await CapacityAcquirer(fleet, journal).acquire(
                uuid4(),
                [slot],
                Resources(vcpus=4, memory_mib=6144, disk_gib=100),
                [region("us-east-2", 1)],
            )
    finally:
        target.removeHandler(caplog.handler)
    assert result.unknown == [slot]
    assert result.unknown_reasons[slot] == "UnauthorizedOperation"
    intent = journal.intents[result.allocation_ids[slot]]
    assert intent.state == "unknown"
    assert intent.errors == ["UnauthorizedOperation"]
    message = next(r.getMessage() for r in caplog.records if r.levelno == logging.ERROR)
    assert str(intent.id) in message
    assert "UnauthorizedOperation" in message
    assert "Encoded authorization failure message" in message
