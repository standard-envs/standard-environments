"""Verify carried data against its SHA-256 and retain immutable GCS proofs."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from functools import partial
from itertools import batched
from typing import TYPE_CHECKING, BinaryIO

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from ge_api.db.tables.canonical_datasets import DatasetCasGenerationProof
from ge_api.services.harbor_dataset_import import _offload
from ge_core.ports.storage import GenerationVerifiedStorage
from ge_core.storage_stream import STREAM_CHUNK_BYTES

if TYPE_CHECKING:
    from ge_api.services.harbor_dataset_publish import SessionScope

# Below the asyncpg bind-count limit for the two-column IN predicate and inserts.
_PROOF_BATCH_SIZE = 1_000


async def verify_reader(open_reader: Callable[[], BinaryIO]) -> None:
    """Drain a verified stream without buffering the payload or abandoning a range."""
    with await _offload(open_reader) as reader:
        while await _offload(lambda: reader.read(STREAM_CHUNK_BYTES)):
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

    for digest, generation in missing:
        await verify_reader(
            partial(
                storage.open_generation_reader,
                digest,
                expected_size=expected_sizes[digest],
                generation=generation,
            )
        )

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
