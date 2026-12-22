"""Drain independent inventory entries before retrying transient failures."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from ge_api.services.dataset_upload_inventory import (
    INVENTORY_BATCH,
    InventoryConflict,
    UploadInventory,
)
from ge_core.ports.storage import StoredObject
from ge_core.publish_progress import file_done
from ge_core.storage_stream import upload_ordered
from ge_core.thread_work import joined

logger = logging.getLogger(__name__)


class DeferredUploads(OSError):
    """Only these keys need a later attempt, including work held by another worker."""

    def __init__(self, outstanding: set[str]) -> None:
        """Keep the full set local and a bounded message for Temporal history."""
        self.digests = tuple(sorted(outstanding))
        super().__init__(
            f"{len(outstanding)} dataset uploads pending, first {self.digests[0]}"
        )


async def transfer_objects(
    inventory: UploadInventory,
    sizes: Mapping[str, int],
    upload: Callable[[str], Awaitable[StoredObject]],
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, StoredObject]:
    """Give each digest the adapter's original retry budget across ordered passes."""
    storage = inventory.storage
    remaining = sorted(sizes)
    held: set[str] = set()
    receipts: dict[str, StoredObject] = {}
    for attempt in range(storage.upload_attempts):
        if attempt:
            logger.info(
                "Retrying dataset objects pass=%d count=%d", attempt + 1, len(remaining)
            )
            await sleep(random.uniform(0, 0.05 * (2 ** (attempt - 1))))
        remaining = await _pass(
            inventory,
            remaining,
            sizes,
            upload,
            receipts,
            held,
            last=attempt + 1 == storage.upload_attempts,
        )
        if not remaining:
            break
    if held or remaining:
        raise DeferredUploads(held.union(remaining))
    return {key: receipts[key] for key in sorted(sizes)}


@dataclass(slots=True)
class _Batch:
    """Short-lived lease metadata shared by workers in a single pass."""

    token: UUID
    claimed: set[str]
    left: int
    completed: set[str] = field(default_factory=set)
    errors: dict[str, str] = field(default_factory=dict)
    deferred: set[str] = field(default_factory=set)


async def _pass(
    inventory: UploadInventory,
    keys: list[str],
    sizes: Mapping[str, int],
    upload: Callable[[str], Awaitable[StoredObject]],
    receipts: dict[str, StoredObject],
    held: set[str],
    *,
    last: bool,
) -> list[str]:
    """Acquire batches on demand. Workers continue across batch boundaries."""
    storage = inventory.storage
    batches: dict[int, _Batch] = {}
    acquiring = asyncio.Lock()
    retry: list[str] = []
    fatal: Exception | None = None
    cancelled = False

    async def lease(start: int) -> _Batch:
        """Share one claim transaction across all workers entering the batch."""
        nonlocal cancelled
        async with acquiring:
            if cancelled:
                raise asyncio.CancelledError
            if start not in batches:
                group = keys[start : start + INVENTORY_BATCH]
                objects = tuple(
                    key for key in group if key != inventory.manifest_digest
                )
                token = uuid4()
                try:
                    claimed = await inventory.claim(objects, token)
                except BaseException:
                    # The claim may have committed. Cleanup filters by token.
                    cancelled = True
                    batches[start] = _Batch(token, set(objects), len(group))
                    raise
                held.update(set(objects) - claimed)
                batches[start] = _Batch(token, claimed, len(group))
            return batches[start]

    async def settle(batch: _Batch) -> None:
        """Persist completed outcomes and release untouched keys by token."""
        await inventory.settle(
            batch.token,
            batch.completed,
            batch.errors,
            keys=batch.claimed,
            deferred=batch.deferred,
        )

    async def send(index: int) -> None:
        """Stage only after getting a worker and keep transient failures local."""
        nonlocal fatal, cancelled
        if cancelled:
            raise asyncio.CancelledError
        key = keys[index]
        start = index - index % INVENTORY_BATCH
        batch = await lease(start)
        if key in batch.claimed or key == inventory.manifest_digest:
            try:
                with storage.single_attempt():
                    receipt = await upload(key)
                if receipt.digest != key or receipt.size_bytes != sizes[key]:
                    raise InventoryConflict(f"wrong upload receipt for {key}")
            except asyncio.CancelledError:
                cancelled = True
                raise
            except Exception as error:
                batch.errors[key] = type(error).__name__
                if isinstance(error, ValueError):
                    conflict = InventoryConflict(f"invalid stored content for {key}")
                    conflict.__cause__ = error
                    fatal = conflict
                elif storage.is_transient(error):
                    retry.append(key)
                    if last:
                        batch.deferred.add(key)
                elif fatal is None:
                    fatal = error
            else:
                receipts[key] = receipt
                if key in batch.claimed:
                    batch.completed.add(key)
                file_done()
        batch.left -= 1
        if not batch.left:
            await joined(asyncio.create_task(settle(batch)))
            del batches[start]

    try:
        await upload_ordered(range(len(keys)), send, storage.upload_concurrency)
    except BaseException:
        for batch in batches.values():
            try:
                await joined(asyncio.create_task(settle(batch)))
            except Exception:
                logger.exception("Could not release interrupted batch %s", batch.token)
        raise
    if fatal is not None:
        raise fatal
    return sorted(retry)
