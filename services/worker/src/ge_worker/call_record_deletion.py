"""Delete call records without trusting their sanitized owner prefix."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any, cast

import sqlalchemy as sa
from google.api_core.exceptions import NotFound
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.gateway_routes import GatewayCallDeletion, GatewayCallRecord
from ge_api.db.tables.identity import Identity, IdentityDeletion


def bucket_name_for_subscription(subscription: str | None) -> str | None:
    """The bucket and its subscription share the gateway Terraform project."""
    parts = (subscription or "").split("/")
    if len(parts) != 4 or parts[0] != "projects" or parts[2] != "subscriptions":
        return None
    return f"{parts[1]}-gateway-calls" if parts[1] and parts[3] else None


def delete_owner_objects(
    bucket: Any, user_id: str, cutoff: datetime | None
) -> Iterator[str]:
    """Delete owned objects created by the cutoff, yielding each removed name."""
    owner_path = re.sub(r"[^A-Za-z0-9._-]", "_", user_id)
    for blob in bucket.list_blobs(prefix=f"users/{owner_path}/"):
        owner = (blob.metadata or {}).get("user_id")
        if not owner:
            raise ValueError(f"object {blob.name} has no owner metadata")
        if owner != user_id:
            continue
        if cutoff is not None:
            if blob.time_created is None:
                raise ValueError(f"object {blob.name} has no creation time")
            if blob.time_created > cutoff:
                continue
        if blob.generation is None:
            raise ValueError(f"object {blob.name} has no generation")
        with suppress(NotFound):
            blob.delete(if_generation_match=blob.generation)
        yield str(blob.name)


def delete_expired_objects(bucket: Any, cutoff: datetime | None) -> Iterator[str]:
    """Remove dated objects older than the configured cutoff, if one is set."""
    if cutoff is None:
        return
    for blob in bucket.list_blobs(prefix="users/"):
        if blob.time_created is None or blob.time_created >= cutoff:
            continue
        if blob.generation is None:
            raise ValueError(f"object {blob.name} has no generation")
        with suppress(NotFound):
            blob.delete(if_generation_match=blob.generation)
        yield str(blob.name)


def _missing_indexed_objects(bucket: Any, names: list[str]) -> list[str]:
    """Find indexed names whose object is gone, including partial prior attempts."""
    return [name for name in names if bucket.get_blob(name) is None]


def _delete_objects(bucket: Any, user_id: str, cutoff: datetime | None) -> None:
    """Consume the listing without retaining deleted object names in memory."""
    for _ in delete_owner_objects(bucket, user_id, cutoff):
        pass


async def settle_deletion(session: AsyncSession, user_id: str, bucket: Any) -> None:
    """Remove objects first, then missing index rows and only the request observed."""
    request = await session.get(GatewayCallDeletion, user_id)
    if request is None or not request.pending:
        return
    if bucket is None:
        raise RuntimeError("call-record bucket is not configured")
    cutoff = request.cutoff
    account_deleted = request.account_deleted
    generation = request.generation
    await asyncio.to_thread(
        _delete_objects, bucket, user_id, None if account_deleted else cutoff
    )
    names = list(
        await session.scalars(
            sa.select(GatewayCallRecord.object_name).where(
                GatewayCallRecord.user_id == user_id
            )
        )
    )
    missing = await asyncio.to_thread(_missing_indexed_objects, bucket, names)
    if missing:
        await session.execute(
            sa.delete(GatewayCallRecord).where(
                GatewayCallRecord.user_id == user_id,
                GatewayCallRecord.object_name.in_(missing),
            )
        )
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
        raise RuntimeError("call-record deletion changed during cleanup")


async def settle_from_subscription(
    session: AsyncSession, user_id: str, subscription: str | None, settings: Any
) -> None:
    """Build a worker-identity bucket for the subscription's gateway project."""
    bucket = await bucket_for_subscription(subscription, settings)
    await settle_deletion(session, user_id, bucket)


async def bucket_for_subscription(subscription: str | None, settings: Any) -> Any:
    """Open the gateway bucket as the configured batch worker, when named."""
    name = bucket_name_for_subscription(subscription)
    if name is None:
        return None
    from google.cloud import storage

    from ge_core.adapters.factory import gcp_worker_credentials

    credentials = await gcp_worker_credentials(settings)
    return storage.Client(
        project=name.removesuffix("-gateway-calls"), credentials=credentials
    ).bucket(name)


def _delete_expired(bucket: Any, cutoff: datetime) -> None:
    """Consume an expiration pass without retaining its deleted names."""
    for _ in delete_expired_objects(bucket, cutoff):
        pass


async def purge_retention(session: AsyncSession, bucket: Any, cutoff: datetime) -> None:
    """Delete expired objects, then drop any index entries whose object is gone."""
    await asyncio.to_thread(_delete_expired, bucket, cutoff)
    names = list(
        await session.scalars(
            sa.select(GatewayCallRecord.object_name).where(
                sa.or_(
                    GatewayCallRecord.object_created_at.is_(None),
                    GatewayCallRecord.object_created_at < cutoff,
                )
            )
        )
    )
    missing = await asyncio.to_thread(_missing_indexed_objects, bucket, names)
    if missing:
        await session.execute(
            sa.delete(GatewayCallRecord).where(
                GatewayCallRecord.object_name.in_(missing)
            )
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
