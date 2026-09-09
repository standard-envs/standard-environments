"""Write-ahead allocation records in the platform-owned control prefix."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from uuid import UUID

from ge_core.aws_batch.models import AllocationIntent
from ge_core.aws_batch.objects import S3NamedObjectStore
from ge_core.gcp_batch.objects import NamedObjectMissing


class S3AllocationJournal:
    def __init__(self, store: S3NamedObjectStore) -> None:
        self.store = store

    async def create(self, intent: AllocationIntent) -> None:
        if not await self.store.create(
            f"allocations/{intent.id}.json", intent.model_dump_json().encode()
        ):
            raise ValueError("allocation identity already exists")
        semaphore = asyncio.Semaphore(32)
        # slot -> bytes this call overwrote (None if the marker was new), so a
        # losing sibling can be rolled back without poisoning permits_fallback
        # for slots this call actually won.
        written: dict[UUID, bytes | None] = {}

        async def mark(slot: UUID) -> bool:
            async with semaphore:
                name = f"jobs/{slot}/{intent.phase}/acquisition.json"
                data = json.dumps(
                    {
                        "allocation_id": str(intent.id),
                        "region": intent.region,
                        "deadline": intent.deadline.isoformat(),
                        "resources": intent.resources.model_dump(),
                    }
                ).encode()
                if await self.store.create(name, data):
                    written[slot] = None
                    return True
                raw, etag = await self.store.read_version(name)
                previous = AllocationIntent.model_validate_json(
                    await self.store.read(
                        f"allocations/{json.loads(raw)['allocation_id']}.json"
                    )
                )
                if not previous.permits_fallback(slot, intent.deadline):
                    return False
                if await self.store.replace(name, data, etag=etag):
                    written[slot] = raw
                    return True
                return False

        if not all(await asyncio.gather(*(mark(slot) for slot in intent.slot_ids))):

            async def rollback(slot: UUID, raw: bytes | None) -> None:
                name = f"jobs/{slot}/{intent.phase}/acquisition.json"
                if raw is None:
                    await self.store.delete(name)
                else:
                    await self.store.write(name, raw)

            await asyncio.gather(*(rollback(s, r) for s, r in written.items()))
            raise ValueError("an execution already has an acquisition intent")

    async def settle(self, intent: AllocationIntent) -> None:
        await self.store.write(
            f"allocations/{intent.id}.json", intent.model_dump_json().encode()
        )

    async def lookup(self, job_id: UUID, phase: str) -> AllocationIntent | None:
        try:
            marker = json.loads(
                await self.store.read(f"jobs/{job_id}/{phase}/acquisition.json")
            )
            return AllocationIntent.model_validate_json(
                await self.store.read(f"allocations/{marker['allocation_id']}.json")
            )
        except NamedObjectMissing:
            return None

    async def intents(self) -> AsyncIterator[AllocationIntent]:
        async for name in self.store.names("allocations/"):
            yield AllocationIntent.model_validate_json(await self.store.read(name))
