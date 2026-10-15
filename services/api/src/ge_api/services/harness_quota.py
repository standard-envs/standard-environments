"""Reserve durable owner capacity before writing immutable harness archives."""

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import HarnessVersion, User
from ge_api.db.tables.harness_library import HarnessReservation
from ge_api.settings import ApiSettings


async def lock_owner(session: AsyncSession, owner: str) -> None:
    """Serialize short quota transactions across API processes for one owner."""
    await session.execute(
        sa.select(User.user_id).where(User.user_id == owner).with_for_update()
    )


async def reserve(
    session: AsyncSession,
    owner: str,
    name: str,
    digest: str,
    provenance: str,
    size_bytes: int,
    settings: ApiSettings,
) -> HarnessVersion | None:
    """Return a saved duplicate or commit reusable capacity before any CAS write."""
    await lock_owner(session, owner)
    identity = dict(owner_id=owner, name=name, digest=digest, provenance=provenance)
    existing = await session.scalar(sa.select(HarnessVersion).filter_by(**identity))
    if existing is not None:
        await session.commit()
        return existing
    pending = await session.scalar(sa.select(HarnessReservation).filter_by(**identity))
    if pending is None:
        retained = sa.union_all(
            sa.select(HarnessVersion.size_bytes).where(
                HarnessVersion.owner_id == owner
            ),
            sa.select(HarnessReservation.size_bytes).where(
                HarnessReservation.owner_id == owner
            ),
        ).subquery()
        count, total = (
            await session.execute(
                sa.select(
                    sa.func.count(),
                    sa.func.coalesce(sa.func.sum(retained.c.size_bytes), 0),
                ).select_from(retained)
            )
        ).one()
        if (
            count >= settings.harness_max_versions
            or total + size_bytes > settings.harness_max_bytes
        ):
            await session.commit()
            raise HTTPException(
                409,
                f"Harness storage limit reached: {settings.harness_max_versions} "
                f"versions or {settings.harness_max_bytes} bytes per user. "
                "Existing versions are preserved; retrying the same unfinished "
                "save does not consume another slot.",
            )
        session.add(HarnessReservation(**identity, size_bytes=size_bytes))
        await session.flush()
    await session.commit()
    return None
