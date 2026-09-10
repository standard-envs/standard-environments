"""Write-ahead allocation records in the platform-owned control prefix."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from uuid import UUID

from ge_core.aws_batch.models import AllocationIntent
from ge_core.aws_batch.objects import S3NamedObjectStore
from ge_core.gcp_batch.objects import NamedObjectMissing

logger = logging.getLogger(__name__)


class S3AllocationJournal:
    def __init__(self, store: S3NamedObjectStore) -> None:
        self.store = store

    async def create(self, intent: AllocationIntent) -> None:
        if not await self.store.create(
            f"allocations/{intent.id}.json", intent.model_dump_json().encode()
        ):
            raise ValueError("allocation identity already exists")
        semaphore = asyncio.Semaphore(32)
        # Record prior state before a write: S3 may accept it even if the
        # client loses the response. Rollback checks ownership before changing it.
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
                written[slot] = None
                if await self.store.create(name, data):
                    return True
                raw, etag = await self.store.read_version(name)
                previous = AllocationIntent.model_validate_json(
                    await self.store.read(
                        f"allocations/{json.loads(raw)['allocation_id']}.json"
                    )
                )
                if not previous.permits_fallback(slot, intent.deadline):
                    return False
                written[slot] = raw
                return await self.store.replace(name, data, etag=etag)

        results = await asyncio.gather(
            *(mark(slot) for slot in intent.slot_ids), return_exceptions=True
        )
        errors = [result for result in results if isinstance(result, BaseException)]
        if errors or not all(results):

            async def rollback(slot: UUID, raw: bytes | None) -> None:
                name = f"jobs/{slot}/{intent.phase}/acquisition.json"
                try:
                    current, etag = await self.store.read_version(name)
                except NamedObjectMissing:
                    return
                if json.loads(current)["allocation_id"] != str(intent.id):
                    return
                if raw is None:
                    await self.store.delete(name, etag=etag)
                else:
                    await self.store.replace(name, raw, etag=etag)

            slots = list(written)
            # Best-effort: one slot's rollback failing must not stop the
            # others or hide the real error behind an S3 exception (229b).
            outcomes = await asyncio.gather(
                *(rollback(s, written[s]) for s in slots), return_exceptions=True
            )
            for slot, outcome in zip(slots, outcomes, strict=True):
                if isinstance(outcome, BaseException):
                    logger.warning("rollback failed for slot %s: %s", slot, outcome)
            if errors:
                raise errors[0]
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
