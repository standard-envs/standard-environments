"""Conditional S3 markers prevent duplicate acquisition after ambiguous writes."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from ge_core.aws_batch.journal import S3AllocationJournal
from ge_core.aws_batch.models import AllocationIntent, Resources
from ge_core.gcp_batch.objects import NamedObjectMissing


class Store:
    def __init__(self):
        self.values = {}
        self.versions = {}

    async def create(self, name, data):
        if name in self.values:
            return False
        await self.write(name, data)
        return True

    async def write(self, name, data):
        self.values[name] = data
        self.versions[name] = self.versions.get(name, 0) + 1

    async def read(self, name):
        if name not in self.values:
            raise NamedObjectMissing(name)
        return self.values[name]

    async def read_version(self, name):
        return await self.read(name), str(self.versions[name])

    async def replace(self, name, data, *, etag):
        if str(self.versions[name]) != etag:
            return False
        await self.write(name, data)
        return True

    async def delete(self, name, *, etag=None):
        if etag is not None and str(self.versions.get(name)) != etag:
            return
        self.values.pop(name, None)
        self.versions.pop(name, None)

    async def names(self, prefix):
        for name in list(self.values):
            if name.startswith(prefix):
                yield name


class FlakyDeleteStore(Store):
    """Fails one specific delete, the way a real S3 call can fail transiently."""

    def __init__(self, boom_name):
        super().__init__()
        self.boom_name = boom_name

    async def delete(self, name, *, etag=None):
        if name == self.boom_name:
            raise RuntimeError("S3 delete boom")
        await super().delete(name, etag=etag)


def intent():
    slot = uuid4()
    return AllocationIntent(
        group_id=slot,
        slot_ids=[slot],
        phase="agent",
        region="a",
        resources=Resources(vcpus=4, memory_mib=8192),
        instance_types=["m6i.xlarge"],
        subnets={"az": "subnet"},
        deadline=datetime.now(UTC) + timedelta(seconds=30),
    )


async def test_uncertain_first_intent_cannot_be_replaced():
    journal = S3AllocationJournal(Store())
    first = intent()
    await journal.create(first)
    with pytest.raises(ValueError, match="already has"):
        await journal.create(first.model_copy(update={"id": uuid4()}))
    recovered = await journal.lookup(first.slot_ids[0], "agent")
    assert recovered.id == first.id


async def test_failed_sibling_marker_does_not_poison_a_slot_this_call_won():
    """PR 248 review: if one marker in a multi-slot create() loses to an
    existing non-fallback intent, the markers this call itself wrote must be
    rolled back -- otherwise they permanently point at the failed intent and
    permits_fallback can never admit a later, legitimate retry for that slot."""
    journal = S3AllocationJournal(Store())
    occupied = intent()
    await journal.create(occupied)
    a = occupied.slot_ids[0]
    b = uuid4()
    attempt = AllocationIntent(
        group_id=b,
        slot_ids=[a, b],
        phase="agent",
        region="z",
        resources=Resources(vcpus=4, memory_mib=8192),
        instance_types=["m6i.xlarge"],
        subnets={"az": "subnet"},
        deadline=occupied.deadline,
    )
    with pytest.raises(ValueError, match="already has"):
        await journal.create(attempt)
    assert await journal.lookup(b, "agent") is None
    retry = attempt.model_copy(update={"id": uuid4(), "slot_ids": [b]})
    await journal.create(retry)
    recovered = await journal.lookup(b, "agent")
    assert recovered.id == retry.id


async def test_a_failed_rollback_does_not_hide_the_conflict_or_block_the_others(caplog):
    """PR 283 review round 1: one rollback failing (an S3 error) must not
    propagate past the documented ValueError, nor stop the other markers
    this call wrote from rolling back."""
    deadline = datetime.now(UTC) + timedelta(seconds=30)
    resources = Resources(vcpus=4, memory_mib=8192)
    d, a, b, c = uuid4(), uuid4(), uuid4(), uuid4()

    def built(slot_ids, region):
        return AllocationIntent(
            group_id=slot_ids[0],
            slot_ids=slot_ids,
            phase="agent",
            region=region,
            resources=resources,
            instance_types=["m6i.xlarge"],
            subnets={"az": "subnet"},
            deadline=deadline,
        )

    occupied_d = built([d], "orig")
    prior_b = built([b], "orig")
    store = FlakyDeleteStore(f"jobs/{a}/agent/acquisition.json")
    journal = S3AllocationJournal(store)
    await journal.create(occupied_d)
    await journal.create(prior_b)
    prior_b.state, prior_b.settled_at = "partial", datetime.now(UTC)
    await journal.settle(prior_b)

    attempt = AllocationIntent(
        group_id=uuid4(),
        slot_ids=[d, a, b, c],
        phase="agent",
        region="z",
        resources=resources,
        instance_types=["m6i.xlarge"],
        subnets={"az": "subnet"},
        deadline=deadline,
    )
    with caplog.at_level("WARNING"), pytest.raises(ValueError, match="already has"):
        await journal.create(attempt)
    assert any("rollback failed" in r.message for r in caplog.records)

    recovered_a = await journal.lookup(a, "agent")
    assert recovered_a is not None and recovered_a.id == attempt.id
    recovered_b = await journal.lookup(b, "agent")
    assert recovered_b is not None and recovered_b.id == prior_b.id
    assert await journal.lookup(c, "agent") is None


async def test_confirmed_empty_result_allows_exactly_one_regional_fallback():
    journal = S3AllocationJournal(Store())
    first = intent()
    await journal.create(first)
    first.state, first.settled_at = "partial", datetime.now(UTC)
    await journal.settle(first)
    candidates = [
        first.model_copy(
            update={
                "id": uuid4(),
                "region": region,
                "state": "intended",
                "settled_at": None,
            }
        )
        for region in ("b", "c")
    ]
    results = await asyncio.gather(
        *(journal.create(c) for c in candidates), return_exceptions=True
    )
    assert sum(r is None for r in results) == 1
    assert sum(isinstance(r, ValueError) for r in results) == 1
    recovered = await journal.lookup(first.slot_ids[0], "agent")
    assert recovered.region in {"b", "c"}
    assert recovered.state == "intended"


async def test_raised_marker_waits_for_siblings_and_restores_previous_marker():
    store = Store()
    journal = S3AllocationJournal(store)
    previous = intent()
    await journal.create(previous)
    previous.state, previous.settled_at = "partial", datetime.now(UTC)
    await journal.settle(previous)
    fresh, broken = uuid4(), uuid4()
    original_create = store.create
    landed = asyncio.Event()

    async def create(name, data):
        if name == f"jobs/{broken}/agent/acquisition.json":
            await landed.wait()
            raise RuntimeError("marker write failed")
        result = await original_create(name, data)
        if name == f"jobs/{fresh}/agent/acquisition.json":
            landed.set()
        return result

    store.create = create
    attempt = previous.model_copy(
        update={
            "id": uuid4(),
            "slot_ids": [broken, previous.slot_ids[0], fresh],
            "state": "intended",
            "settled_at": None,
        }
    )
    with pytest.raises(RuntimeError, match="marker write failed"):
        await journal.create(attempt)
    assert await journal.lookup(fresh, "agent") is None
    assert (await journal.lookup(previous.slot_ids[0], "agent")).id == previous.id


@pytest.mark.parametrize("replace_previous", [False, True])
async def test_rollback_preserves_a_marker_changed_after_ownership_check(
    replace_previous,
):
    import json

    store = Store()
    journal = S3AllocationJournal(store)
    previous = intent()
    if replace_previous:
        await journal.create(previous)
        previous.state, previous.settled_at = "partial", datetime.now(UTC)
        await journal.settle(previous)
    occupied = intent()
    await journal.create(occupied)
    slot = previous.slot_ids[0]
    name = f"jobs/{slot}/agent/acquisition.json"
    attempt = previous.model_copy(
        update={
            "id": uuid4(),
            "slot_ids": [slot, occupied.slot_ids[0]],
            "state": "intended",
            "settled_at": None,
        }
    )
    successor = str(uuid4())
    read_version = store.read_version

    async def racing_read(key):
        raw, etag = await read_version(key)
        if key == name and json.loads(raw)["allocation_id"] == str(attempt.id):
            await store.write(key, json.dumps({"allocation_id": successor}).encode())
        return raw, etag

    store.read_version = racing_read
    with pytest.raises(ValueError, match="already has"):
        await journal.create(attempt)
    assert json.loads(await store.read(name))["allocation_id"] == successor


@pytest.mark.parametrize("replace_previous", [False, True])
async def test_response_timeout_rolls_back_the_ambiguously_written_marker(
    replace_previous,
):
    store = Store()
    journal = S3AllocationJournal(store)
    previous = intent()
    if replace_previous:
        await journal.create(previous)
        previous.state, previous.settled_at = "partial", datetime.now(UTC)
        await journal.settle(previous)
    slot = previous.slot_ids[0]
    name = f"jobs/{slot}/agent/acquisition.json"
    operation = "replace" if replace_previous else "create"
    original = getattr(store, operation)
    failed = False

    async def timeout_after_write(key, data, **kwargs):
        nonlocal failed
        result = await original(key, data, **kwargs)
        if key == name and result and not failed:
            failed = True
            raise TimeoutError("S3 response lost after write")
        return result

    setattr(store, operation, timeout_after_write)
    fresh = uuid4()
    attempt = previous.model_copy(
        update={
            "id": uuid4(),
            "slot_ids": [slot, fresh],
            "state": "intended",
            "settled_at": None,
        }
    )
    with pytest.raises(TimeoutError, match="response lost"):
        await journal.create(attempt)
    assert await journal.lookup(fresh, "agent") is None
    recovered = await journal.lookup(slot, "agent")
    if replace_previous:
        assert recovered.id == previous.id
    else:
        assert recovered is None
