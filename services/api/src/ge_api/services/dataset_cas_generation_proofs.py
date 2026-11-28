"""Verify carried data against its SHA-256 and retain immutable GCS proofs."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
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
    VerifyingReader,
    run_blocking_to_completion,
)

if TYPE_CHECKING:
    from ge_api.services.harbor_dataset_publish import SessionScope

# 2026-11-28: frontiercs-2's 22,053 digests would use 44,107 binds.
# A local read-only probe reproduced asyncpg's 32,767 limit.
_PROOF_BATCH_SIZE = 1_000
# 2026-11-28: the Beast sample estimated 58 minutes serial. In the fixture,
# 16 in flight lowered cold read time from 93.93 s to 7.73 s.
_VERIFY_CONCURRENCY = 16


async def verify_reader(open_reader: Callable[[], BinaryIO]) -> None:
    """Drain a verified stream without buffering the payload or abandoning a range."""
    with ExitStack() as opened:
        # Register close in the worker so cancellation cannot drop the reader.
        reader = await run_blocking_to_completion(
            lambda: opened.enter_context(open_reader())
        )
        next_chunk: Callable[[], bool | bytes]
        if isinstance(reader, VerifyingReader):
            next_chunk = reader.verify_next_chunk
        else:
            next_chunk = partial(reader.read, STREAM_CHUNK_BYTES)
        while await run_blocking_to_completion(next_chunk):
            pass


async def verify_carried_generations(
    storage: GenerationVerifiedStorage,
    session_scope: SessionScope,
    expected_sizes: Mapping[str, int],
    carried_digests: frozenset[str],
) -> bool:
    """Use exact live metadata for proven generations and verify the misses."""
    generations = await storage.object_generations(expected_sizes)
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
        return True

    for batch in batched(missing, _VERIFY_CONCURRENCY):
        try:
            async with asyncio.TaskGroup() as group:
                for digest, generation in batch:
                    group.create_task(
                        verify_reader(
                            partial(
                                storage.open_generation_reader,
                                digest,
                                expected_size=expected_sizes[digest],
                                generation=generation,
                            )
                        )
                    )
        except ExceptionGroup as errors:
            # TaskGroup has cancelled and joined siblings. Keep the failure's type
            # so the publisher can distinguish corruption from a provider failure.
            raise errors.exceptions[0] from errors

    # The first metadata batch may be old by the end of a cold stream. Check
    # live generations again, including for empty objects that require no GET.
    if await storage.object_generations(expected_sizes) != generations:
        return False

    statement = insert(proof).on_conflict_do_nothing(
        index_elements=[proof.namespace, proof.digest, proof.generation]
    )
    async with session_scope() as session:
        for batch in batched(missing, _PROOF_BATCH_SIZE):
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
    return True
