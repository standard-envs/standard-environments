"""Run-independent CAS receipts for a validated, retained dataset envelope."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import timedelta
from itertools import batched
from typing import TYPE_CHECKING
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from ge_api.db.tables.dataset_pipelines import DatasetPipelineRun
from ge_api.db.tables.dataset_pipelines import DatasetUploadObject as Object
from ge_api.db.tables.dataset_pipelines import DatasetUploadRun as Binding
from ge_api.services.dataset_cas_generation_proofs import verify_carried_generations
from ge_core.ports.storage import InventoryStorage
from ge_core.storage_stream import CorruptObject

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.services.harbor_dataset_import import HarborDatasetManifestV1
    from ge_api.services.harbor_dataset_publish import SessionScope

INVENTORY_BATCH = 500
RETRY_DELAY = timedelta(minutes=2)
logger = logging.getLogger(__name__)


class InventoryUnavailable(OSError):
    """Storage could not confirm the generations yet."""


class InventoryConflict(CorruptObject):
    """A receipt or run binding conflicts with the declared inventory."""


class UploadInventory:
    """Track sources by envelope digest. Only proven live generations skip staging."""

    def __init__(
        self,
        storage: InventoryStorage,
        sessions: SessionScope,
        manifest_digest: str,
        *,
        run_id: UUID | None = None,
    ) -> None:
        """Share the object inventory across runs of the same immutable input."""
        self.run_id = run_id
        self._next_summary = 0.0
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
                sorted(manifest.objects, key=lambda row: row.digest), INVENTORY_BATCH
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
            await self._refresh()

        async def record(digest: str, size: int) -> None:
            """Buffer only declared objects of the expected size."""
            if digest not in expected:
                return  # The envelope header itself is outside its object inventory.
            if size != expected[digest]:
                raise InventoryConflict(f"unexpected receipt size for {digest}")
            async with lock:
                pending.add(digest)
                if len(pending) >= INVENTORY_BATCH:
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

    async def claim(self, keys: tuple[str, ...], token: UUID) -> set[str]:
        """Lease only due, uncontested keys. Worker death expires with its heartbeat."""
        if not keys:
            return set()
        due = (
            sa.select(Object.digest)
            .where(
                self.scope,
                Object.digest.in_(keys),
                sa.or_(
                    Object.claim_until.is_(None), Object.claim_until <= sa.func.now()
                ),
                sa.or_(Object.retry_at.is_(None), Object.retry_at <= sa.func.now()),
            )
            .order_by(Object.digest)
            .with_for_update(skip_locked=True)
        )
        async with self.sessions() as session:
            owned = await session.scalars(
                sa.update(Object)
                .where(self.scope, Object.digest.in_(due))
                .values(
                    claim_id=token, claim_until=sa.func.now() + timedelta(minutes=10)
                )
                .returning(Object.digest)
                .execution_options(synchronize_session=False)
            )
            return set(owned)

    async def settle(
        self,
        token: UUID,
        completed: set[str],
        errors: Mapping[str, str],
        *,
        keys: set[str],
        deferred: set[str],
    ) -> None:
        """Fence late results by token and release untouched leases on cancellation."""
        if not keys:
            return
        async with self.sessions() as session:
            leased = sa.update(Object).where(self.scope, Object.claim_id == token)
            if completed:
                await session.execute(
                    leased.where(Object.digest.in_(completed)).values(
                        attempts=Object.attempts + 1,
                        confirmed_at=sa.func.now(),
                        generation=None,
                        error_class=None,
                        retry_at=None,
                        claim_id=None,
                        claim_until=None,
                    )
                )
            failures = {key: errors[key] for key in keys.intersection(errors)}
            if failures:
                await session.execute(
                    leased.where(Object.digest.in_(failures.keys())).values(
                        attempts=Object.attempts + 1,
                        confirmed_at=None,
                        generation=None,
                        error_class=sa.case(failures, value=Object.digest),
                        retry_at=sa.case(
                            (
                                Object.digest.in_(deferred),
                                sa.func.now() + RETRY_DELAY,
                            )
                        ),
                        claim_id=None,
                        claim_until=None,
                    )
                )
            unstarted = keys - completed - failures.keys()
            if unstarted:
                await session.execute(
                    leased.where(Object.digest.in_(unstarted)).values(
                        claim_id=None, claim_until=None
                    )
                )

        await self._refresh(force=bool(deferred))

    async def _refresh(self, *, force: bool = False) -> None:
        """Commit receipts first and limit aggregate reads during a busy pass."""
        now = time.monotonic()
        if self.run_id is None or (not force and now < self._next_summary):
            return
        self._next_summary = now + 5
        try:
            async with asyncio.timeout(5), self.sessions() as session:
                await self._project(session)
        except Exception:
            logger.exception("Upload summary unavailable for run=%s", self.run_id)

    async def _project(self, session: AsyncSession) -> None:
        """Refresh the active run from durable rows, including prior attempts."""
        if self.run_id is None:
            return
        run = DatasetPipelineRun
        live = sa.and_(
            run.run_id == self.run_id,
            run.finished_at.is_(None),
            run.manifest_digest == self.manifest_digest,
        )
        # Serialize summaries before taking a fresh READ COMMITTED aggregate.
        await session.execute(sa.select(run.run_id).where(live).with_for_update())
        present = Object.confirmed_at.is_not(None)
        failed = Object.error_class.is_not(None) & ~present
        progress = (
            sa.select(
                sa.func.json_build_object(
                    "declared",
                    sa.func.count(),
                    "confirmed",
                    sa.func.count().filter(present),
                    "pending",
                    sa.func.count().filter(~present),
                    "retrying",
                    sa.func.count().filter(failed & Object.retry_at.is_not(None)),
                    "failed",
                    sa.func.count().filter(failed & Object.retry_at.is_(None)),
                    "verified_bytes",
                    sa.func.coalesce(
                        sa.func.sum(Object.size_bytes).filter(
                            present & Object.generation.is_not(None)
                        ),
                        0,
                    ),
                    "last_progress",
                    sa.func.max(Object.confirmed_at),
                    "next_retry",
                    sa.func.min(Object.retry_at).filter(failed),
                    "error_class",
                    sa.select(Object.error_class)
                    .where(self.scope, failed)
                    .order_by(Object.digest)
                    .limit(1)
                    .correlate(None)
                    .scalar_subquery(),
                    "failed_digest",
                    sa.func.min(Object.digest).filter(failed),
                )
            )
            .select_from(Object)
            .where(self.scope)
        )
        await session.execute(
            sa.update(run)
            .where(live)
            .values(upload_progress=progress.scalar_subquery())
            .execution_options(synchronize_session=False)
        )

    async def recover(self, manifest: HarborDatasetManifestV1) -> frozenset[str] | None:
        """Reconcile even unacknowledged creates; never trust a timestamp as proof."""
        async with self.sessions() as session:
            declared = await session.scalar(
                sa.select(sa.func.count()).select_from(Object).where(self.scope)
            )
        if not declared:
            return None
        sizes = {row.digest: row.size_bytes for row in manifest.objects}
        if declared != len(sizes):
            raise InventoryConflict("upload inventory differs from manifest")
        return await self._reconcile(sizes)

    async def outstanding(
        self, manifest: HarborDatasetManifestV1, *, header_size: int
    ) -> set[str]:
        """Require the exact declaration and prove the header and all dependencies."""
        sizes = {row.digest: row.size_bytes for row in manifest.objects}
        expected = {(row.digest, row.size_bytes, row.kind) for row in manifest.objects}
        async with self.sessions() as session:
            declared = await session.execute(
                sa.select(Object.digest, Object.size_bytes, Object.kind).where(
                    self.scope
                )
            )
            if set(declared) != expected:
                raise InventoryConflict("upload inventory differs from manifest")
        live = await self._reconcile(sizes, header_size=header_size)
        return (set(sizes) | {self.manifest_digest}) - live

    async def _reconcile(
        self, sizes: dict[str, int], *, header_size: int | None = None
    ) -> frozenset[str]:
        """Defer transport failures without hiding corrupt input or database errors."""
        try:
            return await self._verify_live(sizes, header_size=header_size)
        except CorruptObject:
            raise
        except Exception as exc:
            if self.storage.is_transient(exc) is True:
                raise InventoryUnavailable("inventory unavailable") from exc
            raise

    async def _verify_live(
        self, sizes: dict[str, int], *, header_size: int | None
    ) -> frozenset[str]:
        """Trust only live content. The header has no inventory row to checkpoint."""
        requested = (
            sizes
            if header_size is None
            else {**sizes, self.manifest_digest: header_size}
        )
        live = await self.storage.available_generations(requested)
        available = frozenset(live)
        try:
            verified = not live or await verify_carried_generations(
                self.storage,
                self.sessions,
                {d: requested[d] for d in live},
                available,
                observed=live,
            )
        except CorruptObject as exc:
            # Conditional reads can lose a race with replacement or deletion.
            # A failed hash against the same live generation is a hard conflict.
            try:
                current = await self.storage.available_generations(requested)
            except CorruptObject as resized:
                # Size matched on the first read. A persistent mismatch will
                # still fail the initial metadata check on the next attempt.
                raise InventoryUnavailable(
                    "CAS size changed during verification"
                ) from resized
            if current == live:
                raise
            raise InventoryUnavailable(
                "CAS generation changed during verification"
            ) from exc
        if not verified:
            raise InventoryUnavailable(
                "CAS generation changed while recovering uploads"
            )
        await self._checkpoint(sizes, live)
        await self._refresh(force=True)
        return available

    async def _checkpoint(
        self, sizes: Mapping[str, int], live: Mapping[str, int]
    ) -> None:
        """Set each exact generation, clearing obsolete receipts for deleted keys."""
        for group in batched(sorted(sizes), INVENTORY_BATCH):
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
