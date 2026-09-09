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

    async def names(self, prefix):
        for name in list(self.values):
            if name.startswith(prefix):
                yield name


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
