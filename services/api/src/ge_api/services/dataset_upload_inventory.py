"""Run-independent CAS receipts for a validated, retained dataset envelope."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from itertools import batched
from typing import TYPE_CHECKING
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from ge_api.db.tables.dataset_pipelines import DatasetUploadObject as Object
from ge_api.db.tables.dataset_pipelines import DatasetUploadRun as Binding
from ge_api.services.dataset_cas_generation_proofs import verify_carried_generations
from ge_core.ports.storage import InventoryStorage
from ge_core.storage_stream import CorruptObject

if TYPE_CHECKING:
    from ge_api.services.harbor_dataset_import import HarborDatasetManifestV1
    from ge_api.services.harbor_dataset_publish import SessionScope

_BATCH = 500
logger = logging.getLogger(__name__)


class InventoryConflict(CorruptObject):
    """A receipt or run binding conflicts with the declared inventory."""


class UploadInventory:
    """Track sources by envelope digest. Only proven live generations skip staging."""

    def __init__(
        self, storage: InventoryStorage, sessions: SessionScope, manifest_digest: str
    ) -> None:
        """Share the object inventory across runs of the same immutable input."""
        self.storage = storage
        self.sessions = sessions
        self.manifest_digest = manifest_digest
        self.namespace = storage.generation_namespace
        self.scope = sa.and_(
            Object.namespace == self.namespace,
            Object.manifest_digest == manifest_digest,
        )

    async def declare(self, run_id: UUID, manifest: HarborDatasetManifestV1) -> None:
        """Commit the binding and complete declaration together before any transfer."""
        binding = insert(Binding).values(
            run_id=run_id,
            namespace=self.namespace,
            manifest_digest=self.manifest_digest,
        )
        async with self.sessions() as session:
            await session.execute(
                binding.on_conflict_do_update(
                    index_elements=[Binding.run_id],
                    set_={"namespace": self.namespace},
                    where=Binding.manifest_digest == self.manifest_digest,
                )
            )
            # A run's manifest is immutable. A bucket change gets a separate inventory.
            bound = await session.scalar(
                sa.select(Binding.manifest_digest).where(Binding.run_id == run_id)
            )
            if bound != self.manifest_digest:
                raise InventoryConflict("upload manifest changed")
            for batch in batched(
                sorted(manifest.objects, key=lambda row: row.digest), _BATCH
            ):
                await session.execute(
                    insert(Object).on_conflict_do_nothing(),
                    [
                        dict(
                            namespace=self.namespace,
                            manifest_digest=self.manifest_digest,
                            digest=row.digest,
                            size_bytes=row.size_bytes,
                            kind=row.kind,
                        )
                        for row in batch
                    ],
                )

    @asynccontextmanager
    async def recording(
        self, run_id: UUID, manifest: HarborDatasetManifestV1
    ) -> AsyncIterator[None]:
        """Batch short receipt transactions. No DB checkout waits on a storage call."""
        await self.declare(run_id, manifest)
        expected = {row.digest: row.size_bytes for row in manifest.objects}
        pending: set[str] = set()
        lock = asyncio.Lock()

        async def flush() -> None:
            """Mark each distinct, previously unconfirmed object once."""
            if not pending:
                return
            async with self.sessions() as session:
                await session.execute(
                    sa.update(Object)
                    .where(
                        self.scope,
                        Object.digest.in_(sorted(pending)),
                        Object.confirmed_at.is_(None),
                    )
                    .values(
                        confirmed_at=sa.func.now(),
                        attempts=Object.attempts + 1,
                        error_class=None,
                        retry_at=None,
                        claim_id=None,
                        claim_until=None,
                    )
                )
            pending.clear()

        async def record(digest: str, size: int) -> None:
            """Buffer only declared objects of the expected size."""
            if digest not in expected:
                return  # The envelope header itself is outside its object inventory.
            if size != expected[digest]:
                raise InventoryConflict(f"unexpected receipt size for {digest}")
            async with lock:
                pending.add(digest)
                if len(pending) >= _BATCH:
                    await flush()

        try:
            with self.storage.upload_receipts(record):
                yield
        except BaseException:
            # Keep the transfer failure if the last checkpoint also fails.
            try:
                await flush()
            except Exception:
                logger.exception("Could not flush upload receipts for run %s", run_id)
            raise
        else:
            await flush()

    async def recover(self, manifest: HarborDatasetManifestV1) -> frozenset[str] | None:
        """Reconcile even unacknowledged creates; never trust a timestamp as proof."""
        if manifest.apps:
            return None  # Component trees still require full validation.
        async with self.sessions() as session:
            declared = await session.scalar(
                sa.select(sa.func.count()).select_from(Object).where(self.scope)
            )
        if not declared:
            return None
        sizes = {row.digest: row.size_bytes for row in manifest.objects}
        if declared != len(sizes):
            raise InventoryConflict("upload inventory differs from manifest")
        live = await self.storage.available_generations(sizes)
        available = frozenset(live)
        if live and not await verify_carried_generations(
            self.storage,
            self.sessions,
            {d: sizes[d] for d in live},
            available,
            observed=live,
        ):
            raise OSError("CAS generation changed while recovering uploads")
        await self._checkpoint(sizes, live)
        return available

    async def _checkpoint(
        self, sizes: Mapping[str, int], live: Mapping[str, int]
    ) -> None:
        """Set each exact generation, clearing obsolete receipts for deleted keys."""
        for group in batched(sorted(sizes), _BATCH):
            values = sa.values(
                sa.column("key", sa.Text),
                sa.column("version", sa.BigInteger),
                name="observed",
            ).data([(key, live.get(key)) for key in group])
            version = sa.cast(values.c.version, sa.BigInteger)
            present = version.is_not(None)
            async with self.sessions() as session:
                await session.execute(
                    sa.update(Object)
                    .where(
                        self.scope,
                        Object.digest == values.c.key,
                        sa.or_(
                            Object.generation.is_distinct_from(version),
                            Object.confirmed_at.is_not(None) != present,
                        ),
                    )
                    .values(
                        generation=version,
                        confirmed_at=sa.case(
                            (
                                present,
                                sa.func.coalesce(Object.confirmed_at, sa.func.now()),
                            )
                        ),
                        retry_at=sa.case((~present, Object.retry_at)),
                        error_class=sa.case((~present, Object.error_class)),
                    )
                    .execution_options(synchronize_session=False)
                )
