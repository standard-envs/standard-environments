"""Verify carried data against its SHA-256 and retain immutable GCS proofs."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from functools import partial
from itertools import batched
from typing import TYPE_CHECKING, BinaryIO

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from ge_api.db.tables.canonical_datasets import DatasetCasGenerationProof
from ge_core.ports.storage import GenerationVerifiedStorage
from ge_core.storage_stream import (
    STREAM_CHUNK_BYTES,
    CorruptObject,
    VerifyingReader,
    run_pooled_to_completion,
)

if TYPE_CHECKING:
    from ge_api.services.harbor_dataset_publish import SessionScope

logger = logging.getLogger(__name__)

# Keep proof lookups and inserts within asyncpg's per-statement bind limit.
_PROOF_BATCH_SIZE = 1_000


async def verify_reader(open_reader: Callable[[], BinaryIO]) -> None:
    """Drain a verified stream without buffering the payload or abandoning a range."""
    with ExitStack() as opened:
        # Register close in the worker so cancellation cannot drop the reader.
        reader = await run_pooled_to_completion(
            lambda: opened.enter_context(open_reader())
        )
        next_chunk: Callable[[], bool | bytes]
        if isinstance(reader, VerifyingReader):
            next_chunk = reader.verify_next_chunk
        else:
            next_chunk = partial(reader.read, STREAM_CHUNK_BYTES)
        while await run_pooled_to_completion(next_chunk):
            pass


async def _verify_generations(
    storage: GenerationVerifiedStorage,
    expected_sizes: Mapping[str, int],
    missing: Sequence[tuple[str, int]],
    proven: list[tuple[str, int]],
) -> None:
    """Read each missed generation, `upload_concurrency` at once, listing successes."""
    waiting = deque(missing)

    async def read_waiting() -> None:
        """Take one object at a time; a failed read leaves none for any reader."""
        while waiting:
            digest, generation = waiting.popleft()
            try:
                await verify_reader(
                    partial(
                        storage.open_generation_reader,
                        digest,
                        expected_size=expected_sizes[digest],
                        generation=generation,
                    )
                )
            except BaseException:
                waiting.clear()
                raise
            proven.append((digest, generation))

    try:
        async with asyncio.TaskGroup() as group:
            for _ in range(min(storage.upload_concurrency, len(missing))):
                group.create_task(read_waiting())
    except ExceptionGroup as errors:
        # A collected `CorruptObject` wins over a provider failure, which only retries.
        # A read the group cancels mid-flight reports nothing; a retry rereads it.
        content = (e for e in errors.exceptions if isinstance(e, CorruptObject))
        raise next(content, errors.exceptions[0]) from errors
    if len(proven) != len(missing):
        # A TaskGroup passes over a task cancelled from inside; its read is unproven.
        raise RuntimeError("a carried read ended without verifying")


async def _record_proofs(
    session_scope: SessionScope,
    namespace: str,
    expected_sizes: Mapping[str, int],
    generations: Sequence[tuple[str, int]],
) -> None:
    """Insert in the given key order; a concurrent verifier's row stands."""
    proof = DatasetCasGenerationProof
    statement = insert(proof).on_conflict_do_nothing(
        index_elements=[proof.namespace, proof.digest, proof.generation]
    )
    async with session_scope() as session:
        for batch in batched(generations, _PROOF_BATCH_SIZE):
            await session.execute(
                statement,
                [
                    {
                        "namespace": namespace,
                        "digest": digest,
                        "generation": generation,
                        "size_bytes": expected_sizes[digest],
                    }
                    for digest, generation in batch
                ],
            )


async def verify_carried_generations(
    storage: GenerationVerifiedStorage,
    session_scope: SessionScope,
    expected_sizes: Mapping[str, int],
    carried_digests: frozenset[str],
    *,
    observed: Mapping[str, int] | None = None,
) -> bool:
    """Use exact live metadata for proven generations and verify the misses."""
    generations = (
        dict(observed)
        if observed is not None
        else await storage.object_generations(expected_sizes)
    )
    if generations is None:
        return False
    namespace = storage.generation_namespace
    proof = DatasetCasGenerationProof
    candidates = [(digest, generations[digest]) for digest in sorted(carried_digests)]
    verified: set[tuple[str, int]] = set()
    async with session_scope() as session:
        for batch in batched(candidates, _PROOF_BATCH_SIZE):
            rows = await session.execute(
                sa.select(proof.digest, proof.generation, proof.size_bytes).where(
                    proof.namespace == namespace,
                    sa.tuple_(proof.digest, proof.generation).in_(batch),
                )
            )
            verified.update(
                (digest, generation)
                for digest, generation, size in rows
                if expected_sizes[digest] == size
            )
    missing = [key for key in candidates if key not in verified]
    if not missing:
        # No second metadata read here: it only moves the moment checked, and a
        # replacement just after either read goes equally unseen. Reads precede locks.
        return True

    proven: list[tuple[str, int]] = []
    try:
        await _verify_generations(storage, expected_sizes, missing, proven)
        # The first metadata batch may be old by the end of a cold stream. Check
        # live generations again, including for empty objects that require no GET.
        live = await storage.object_generations(expected_sizes)
    except Exception:
        # A finished conditional read proves its generation for good: a retry skips it.
        try:
            await _record_proofs(
                session_scope, namespace, expected_sizes, sorted(proven)
            )
        except Exception:
            logger.warning("proofs not saved after a failed pass", exc_info=True)
        raise
    if live != generations:
        return False
    await _record_proofs(session_scope, namespace, expected_sizes, missing)
    return True
