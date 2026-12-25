"""Delete call records without trusting their sanitized owner prefix."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from google.api_core.exceptions import NotFound
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables.gateway_routes import (
    GatewayCallDeletion,
    GatewayCallRecord,
    GatewayCallWork,
)
from ge_api.db.tables.identity import Identity, IdentityDeletion
from ge_api.services.se_key_access import (
    FIRST_BACKOFF_SECONDS,
    SYNC_RECONCILE_SUBJECT,
    SYNC_SUBJECT,
    settle_ask,
)
from ge_api.services.worker_wakes import wait_for_change, worker_wakes
from ge_cli_core.scrubber import scrub
from ge_core.config import Settings
from ge_core.live_relay import workflow_prefix, workflow_run_prefix
from ge_worker.call_record_config import bucket_name_for_subscription
from ge_worker.gateway_key_runs import COUNTED_COLUMNS, apply_call_changes
from ge_worker.settings import WorkerSettings

logger = logging.getLogger(__name__)


def _owner_prefix(user_id: str) -> str:
    """Return the storage prefix of one owner's call-record objects."""
    return f"users/{re.sub(r'[^A-Za-z0-9._-]', '_', user_id)}/"


def delete_owner_objects(
    bucket: Any, user_id: str, cutoff: datetime | None
) -> Iterator[str]:
    """Delete owned objects, yielding each removed name; with a cutoff, one missing its
    owner metadata, creation time or generation fails the pass after the rest go."""
    # Review (#3191), shown invalid: storage sets each object's time and generation and
    # the gateway sets its owner, so this list holds only objects another writer added,
    # and no measured cost backs a memory fix (Evidence rule 4).
    refused = 0
    first_refused: str | None = None
    for blob in bucket.list_blobs(prefix=_owner_prefix(user_id)):
        owner = (blob.metadata or {}).get("user_id")
        if not owner:
            # Skipping it would settle a request with an object left under the owner's
            # prefix, and deleting it could remove a colliding owner's record.
            refused += 1
            first_refused = first_refused or f"object {blob.name} has no owner metadata"
            continue
        if owner != user_id:
            continue
        if cutoff is not None:
            if blob.time_created is None:
                refused += 1
                first_refused = (
                    first_refused or f"object {blob.name} has no creation time"
                )
                continue
            if blob.time_created > cutoff:
                continue
        if blob.generation is None:
            refused += 1
            first_refused = first_refused or f"object {blob.name} has no generation"
            continue
        with suppress(NotFound):
            blob.delete(if_generation_match=blob.generation)
        yield str(blob.name)
    if refused:
        raise ValueError(f"{refused} object(s) refused, first: {first_refused}")


def _missing_indexed_objects(bucket: Any, user_id: str, names: list[str]) -> list[str]:
    """Find indexed names whose object is gone, including partial prior attempts."""
    prefix = _owner_prefix(user_id)
    present = {
        blob.name
        for blob in bucket.list_blobs(prefix=prefix, fields="items(name),nextPageToken")
    }
    missing: list[str] = []
    for name in names:
        if name.startswith(prefix):
            if name not in present:
                missing.append(name)
        elif exact_object(bucket, name) is None:
            missing.append(name)
    return missing


def exact_object(bucket: Any, name: str) -> Any:
    """List metadata and accept only the exact name, not a longer prefix match."""
    return next(
        (blob for blob in bucket.list_blobs(prefix=name) if blob.name == name), None
    )


def _delete_objects(bucket: Any, user_id: str, cutoff: datetime | None) -> None:
    """Consume the listing without retaining deleted object names in memory."""
    for _ in delete_owner_objects(bucket, user_id, cutoff):
        pass


def missing_rows_delete(user_id: str, names: list[str]) -> Any:
    """Drop absent index rows using one array parameter for any history size."""
    return (
        sa.delete(GatewayCallRecord)
        .where(
            GatewayCallRecord.user_id == user_id,
            GatewayCallRecord.object_name
            == sa.any_(sa.literal(names, sa.ARRAY(sa.Text))),
        )
        .returning(*COUNTED_COLUMNS)
    )


async def settle_deletion(session: AsyncSession, user_id: str, bucket: Any) -> None:
    """Remove objects, then index rows whose object is gone, and settle only the
    request observed, queueing a newer one that arrived mid-pass."""
    request = await session.get(GatewayCallDeletion, user_id)
    if request is None or not request.pending:
        return
    if bucket is None:
        raise RuntimeError("call-record bucket is not configured")
    cutoff = request.cutoff
    account_deleted = request.account_deleted
    generation = request.generation
    await session.commit()
    scope = None if account_deleted else cutoff
    refused: ValueError | None = None
    try:
        await asyncio.to_thread(_delete_objects, bucket, user_id, scope)
    except ValueError as exc:
        # Deleted objects lose their index rows before a refused object fails the pass.
        refused = exc
    created = GatewayCallRecord.object_created_at
    # Review (#3097), shown invalid: a page size here is a cap no measured incident
    # needs (Code rule 12), the names last this pass only (Code rule 13), and key
    # revocations run apart from this consumer, as
    # test_slow_record_work_does_not_hold_gateway_revocations shows.
    names = list(
        await session.scalars(
            sa.select(GatewayCallRecord.object_name).where(
                GatewayCallRecord.user_id == user_id,
                sa.true() if scope is None else created.is_(None) | (created <= scope),
            )
        )
    )
    await session.commit()
    missing = await asyncio.to_thread(_missing_indexed_objects, bucket, user_id, names)
    if missing:
        # An index row whose object is gone is stale under any request, so a newer
        # request arriving mid-pass does not undo this pass's cleanup.
        removed = await session.execute(missing_rows_delete(user_id, missing))
        # Review (#4014), shown invalid: batching is a cap no measured incident needs
        # (Code rule 12); the rows carry only the counted columns, for this pass only.
        await apply_call_changes(
            session, [dict(row) for row in removed.mappings().all()], []
        )
        await session.commit()
    if refused is not None:
        raise refused
    result = await session.execute(
        sa.update(GatewayCallDeletion)
        .where(
            GatewayCallDeletion.user_id == user_id,
            GatewayCallDeletion.cutoff == cutoff,
            GatewayCallDeletion.account_deleted == account_deleted,
            GatewayCallDeletion.generation == generation,
            GatewayCallDeletion.pending.is_(True),
        )
        .values(pending=False)
    )
    if cast(CursorResult[Any], result).rowcount != 1:
        # The drain deletes the ask this pass read, so the newer request gets its own
        # rather than a failure retry that would repeat this whole pass.
        await session.execute(
            insert(GatewayCallWork).values(kind="delete", subject=user_id)
        )


async def settle_storage_work(
    session: AsyncSession,
    kind: str,
    subject: str,
    settings: WorkerSettings,
    core: Settings,
) -> None:
    """Route workflow deletes and ended-run saves without needing a gateway bucket."""
    if kind == "workflow":
        from ge_api.deps import build_workflow_trace_store

        parts = json.loads(subject)
        store = build_workflow_trace_store(core)
        try:
            if len(parts) == 3:
                from ge_core.gcp_batch.objects import WorkflowSaveStore
                from ge_worker.run_save import settle_run_save

                await settle_run_save(session, subject, cast(WorkflowSaveStore, store))
            elif len(parts) == 4:
                owner, workflow, lane, folder = parts
                await store.delete_prefix(
                    workflow_run_prefix(owner, UUID(workflow), lane, folder)
                )
            else:
                owner, workflow = parts
                await store.delete_prefix(workflow_prefix(owner, UUID(workflow)))
        finally:
            if hasattr(store, "close"):
                await store.close()
        return

    # Review (pre-push), shown invalid: a client per ask has no measured cost to fix
    # (Evidence rule 4); record work drains one subject at a time.
    bucket = await bucket_for_subscription(
        settings.gateway_calls_subscription,
        core,
        settings.gateway_calls_bucket,
    )
    # Review (pre-push), shown invalid: with no bucket, records stay in GCS
    # unindexed, so the request stays pending instead of reading as done; a failed
    # pass backs off, then retries once at each reconcile wake.
    if bucket is None:
        raise RuntimeError("call-record bucket is not configured")
    await settle_record_work(
        session, kind, subject, bucket, settings.gateway_calls_retention_days
    )


async def settle_record_work(
    session: AsyncSession, kind: str, subject: str, bucket: Any, days: int | None
) -> None:
    """Settle one recorded ask by its kind, then close the bucket's client: a dropped
    client sits in reference cycles and keeps its sockets until a full collection."""
    try:
        if kind == "delete":
            await settle_deletion(session, subject, bucket)
        elif kind == "backfill":
            await backfill_creation_times(session, bucket)
        elif kind == "expiry":
            cutoff = (
                datetime.now(UTC) - timedelta(days=days) if days is not None else None
            )
            await settle_expiry(session, subject, bucket, cutoff)
        else:
            raise ValueError(f"unknown call-record work kind {kind!r}")
    finally:
        bucket.client.close()


async def bucket_for_subscription(
    subscription: str | None, settings: Any, explicit_bucket: str | None = None
) -> Any:
    """Open the gateway bucket as the configured batch worker, when named."""
    name = bucket_name_for_subscription(subscription, explicit_bucket)
    if name is None:
        return None
    from google.cloud import storage

    from ge_core.adapters.factory import gcp_worker_credentials

    credentials = await gcp_worker_credentials(settings)
    return storage.Client(
        project=name.removesuffix("-gateway-calls"), credentials=credentials
    ).bucket(name)


def expiry_asks(cutoff: datetime, *, names: list[str] | None = None) -> Any:
    """Queue expired index rows with no outstanding expiry ask."""
    # Review (2026-12-01): a cap has no measured incident; this single DB statement
    # holds no rows in the worker and does not scan the bucket (Code rule 12).
    asked = sa.exists().where(
        GatewayCallWork.kind == "expiry",
        GatewayCallWork.subject == GatewayCallRecord.object_name,
    )
    due = sa.select(sa.literal("expiry"), GatewayCallRecord.object_name).where(
        GatewayCallRecord.object_created_at < cutoff, ~asked
    )
    if names is not None:
        due = due.where(
            GatewayCallRecord.object_name
            == sa.any_(sa.literal(names, sa.ARRAY(sa.Text)))
        )
    return insert(GatewayCallWork).from_select(["kind", "subject"], due)


async def backfill_creation_times(session: AsyncSession, bucket: Any) -> None:
    """Fill legacy NULL times from GCS, retaining failures for the existing retry."""
    # Review (#3097), shown invalid: a batch size here is a cap no measured incident
    # needs (Code rule 12), and the rows are held only for this backfill pass
    # (Code rule 13).
    rows = (
        await session.execute(
            sa.select(GatewayCallRecord.object_name, GatewayCallRecord.user_id).where(
                GatewayCallRecord.object_created_at.is_(None)
            )
        )
    ).all()
    await session.commit()
    failed = False
    for name, owner in rows:
        try:
            blob = await asyncio.to_thread(exact_object, bucket, name)
            predicate = sa.and_(
                GatewayCallRecord.object_name == name,
                GatewayCallRecord.object_created_at.is_(None),
            )
            if blob is None:
                removed = await session.execute(
                    sa.delete(GatewayCallRecord)
                    .where(predicate)
                    .returning(*COUNTED_COLUMNS)
                )
                await apply_call_changes(
                    session, [dict(row) for row in removed.mappings().all()], []
                )
            elif (blob.metadata or {}).get("user_id") != owner:
                raise ValueError("object owner does not match its index row")
            elif blob.time_created is None or blob.time_created.tzinfo is None:
                raise ValueError("object has no valid creation time")
            else:
                await session.execute(
                    sa.update(GatewayCallRecord)
                    .where(predicate)
                    .values(object_created_at=blob.time_created)
                )
            await session.commit()
        except Exception:  # noqa: BLE001 -- preserve failed names for the queue retry
            await session.rollback()
            failed = True
    if failed:
        raise RuntimeError("call-record metadata backfill is still pending")


async def settle_expiry(
    session: AsyncSession, name: str, bucket: Any, cutoff: datetime | None
) -> None:
    """Delete an expired named object and only its matching index row."""
    record = await session.get(GatewayCallRecord, name)
    if (
        record is None
        or cutoff is None
        or record.object_created_at is None
        or record.object_created_at >= cutoff
    ):
        return
    created, owner = record.object_created_at, record.user_id
    await session.commit()
    blob = await asyncio.to_thread(exact_object, bucket, name)
    if blob is not None:
        if (
            blob.time_created != created
            or (blob.metadata or {}).get("user_id") != owner
        ):
            raise RuntimeError("call-record object changed since indexing")
        if blob.generation is None:
            raise RuntimeError("call-record object has no generation")
        with suppress(NotFound):
            await asyncio.to_thread(blob.delete, if_generation_match=blob.generation)
    removed = await session.execute(
        sa.delete(GatewayCallRecord)
        .where(
            GatewayCallRecord.object_name == name,
            GatewayCallRecord.object_created_at == created,
        )
        .returning(*COUNTED_COLUMNS)
    )
    await apply_call_changes(
        session, [dict(row) for row in removed.mappings().all()], []
    )


async def queue_tombstone_owners(session: AsyncSession, owners: list[str]) -> None:
    """Make each tombstoned owner's durable deletion pending and wake its worker."""
    if not owners:
        return
    now = datetime.now(UTC)
    stmt = insert(GatewayCallDeletion).values(
        [{"user_id": owner, "cutoff": now, "account_deleted": True} for owner in owners]
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[GatewayCallDeletion.user_id],
            set_={
                "cutoff": sa.func.greatest(GatewayCallDeletion.cutoff, now),
                "account_deleted": True,
                "pending": True,
            },
        )
    )


def tombstoned_owners() -> sa.Select[tuple[str]]:
    """Owners whose identity has a durable provider deletion."""
    return (
        sa.select(Identity.user_id)
        .join(
            IdentityDeletion,
            sa.and_(
                Identity.provider == IdentityDeletion.provider,
                Identity.subject == IdentityDeletion.subject,
            ),
        )
        .distinct()
    )


def tombstones_requiring_recovery() -> sa.Select[tuple[str]]:
    """Recover an unasked tombstone or an indexed record left after deletion."""
    # A later upload's finalize notice requeues the pass. With no notice and no
    # lifecycle rule, an unindexed object stays until an operator removes it.
    request = sa.exists().where(GatewayCallDeletion.user_id == Identity.user_id)
    completed = sa.exists().where(
        GatewayCallDeletion.user_id == Identity.user_id,
        GatewayCallDeletion.pending.is_(False),
    )
    indexed = sa.exists().where(GatewayCallRecord.user_id == Identity.user_id)
    return tombstoned_owners().where(sa.or_(~request, sa.and_(completed, indexed)))


async def reconcile_tombstones(session: AsyncSession) -> int:
    """Recover missed tombstone asks and surviving rows on the existing pass."""
    owners = list(await session.scalars(tombstones_requiring_recovery()))
    await queue_tombstone_owners(session, owners)
    return len(owners)


def _is_run_save_ask(kind: str, subject: str) -> bool:
    """True when a `GatewayCallWork` ask is a 3-element ended-run save."""
    if kind != "workflow":
        return False
    try:
        parsed = json.loads(subject)
    except ValueError:
        return False
    return isinstance(parsed, list) and len(parsed) == 3


async def drain_record_work(
    sessions: async_sessionmaker[AsyncSession],
    handle: Callable[[AsyncSession, str, str], Awaitable[None]],
) -> tuple[bool, bool]:
    """Settle non-save asks first and again before each save so deletions wait at most
    one save; each subject settles separately, retaining failures for the retry."""
    asked = sa.select(
        GatewayCallWork.kind,
        GatewayCallWork.subject,
        sa.func.array_agg(GatewayCallWork.work_id),
    ).group_by(GatewayCallWork.kind, GatewayCallWork.subject)

    async def read_rows() -> list[Any]:
        """Read grouped work asks in a short read-only session."""
        async with sessions() as session:
            return list((await session.execute(asked)).all())

    async def settle_one(row: Any) -> bool:
        """Settle one grouped record-work row through the shared ask helper."""
        return await settle_ask(
            sessions,
            row,
            GatewayCallWork.work_id,
            lambda session, item: handle(session, item[0], item[1]),
            lambda _row, exc: logger.warning(
                "gateway call-record work still pending: %s", scrub(str(exc))
            ),
        )

    rows = await read_rows()
    if not rows:
        return False, False
    other = [row for row in rows if not _is_run_save_ask(row[0], row[1])]
    saves = [row for row in rows if _is_run_save_ask(row[0], row[1])]
    failed = False
    failed_other: set[tuple[str, str]] = set()
    ran_work = False

    async def drain_other(batch: list[Any]) -> None:
        """Settle non-save rows not already failed in this drain pass."""
        nonlocal failed, ran_work
        for row in batch:
            key = (row[0], row[1])
            if key in failed_other:
                continue
            ran_work = True
            if await settle_one(row):
                failed_other.add(key)
                failed = True

    async def drain_pending_other() -> None:
        """Re-read and settle newly queued non-save asks before the next save."""
        pending = [
            row
            for row in await read_rows()
            if not _is_run_save_ask(row[0], row[1])
            and (row[0], row[1]) not in failed_other
        ]
        await drain_other(pending)

    await drain_other(other)
    for save in saves:
        if ran_work:
            await drain_pending_other()
        ran_work = True
        if await settle_one(save):
            failed = True
    if failed and saves:
        await drain_pending_other()
    return True, failed


async def run_record_work(
    sessions: async_sessionmaker[AsyncSession],
    stop: asyncio.Event,
    handle: Callable[[AsyncSession, str, str], Awaitable[None]],
) -> None:
    """Wait for the existing gateway wake, separately from key revocation."""
    backoff = FIRST_BACKOFF_SECONDS
    with (
        worker_wakes.subscription([SYNC_SUBJECT, SYNC_RECONCILE_SUBJECT]) as changed,
        worker_wakes.subscription([SYNC_RECONCILE_SUBJECT]) as reconciled,
    ):
        while not stop.is_set():
            changed.clear()
            reconciled.clear()
            delay = None
            if worker_wakes.available:
                try:
                    worked, failed = await drain_record_work(sessions, handle)
                    if failed:
                        delay, backoff = backoff, backoff * 2
                    else:
                        backoff = FIRST_BACKOFF_SECONDS
                        if worked:
                            continue
                except Exception as exc:  # noqa: BLE001 -- retry a failed read
                    logger.warning(
                        "gateway call-record queue failed: %s", scrub(str(exc))
                    )
                    delay, backoff = backoff, backoff * 2
            await wait_for_change(changed if delay is None else reconciled, stop, delay)
