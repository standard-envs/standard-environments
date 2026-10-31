"""Shared retained-review reservations without transactions during artifact I/O."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from ge_api.db.tables.human_reviews import (
    HumanReviewPreparation,
    HumanReviewReadReservation,
)
from ge_api.services.async_owned_work import (
    complete_owned_work as complete_owned_work,
)

MAX_ACTIVE_PREPARATIONS = 4
MAX_PRINCIPAL_PREPARATIONS = 1
_ADMISSION_LOCK = 615733231
_TABLES = (HumanReviewPreparation, HumanReviewReadReservation)
_RESERVATION_OWNER = "human_review_reservation_owner"


def _orphaned_reservations(
    table: type[HumanReviewPreparation] | type[HumanReviewReadReservation],
) -> sa.sql.elements.TextClause:
    """Retain live owners even when the current role cannot see backend start times."""
    name = table.__tablename__
    return sa.text(
        "NOT EXISTS (SELECT 1 FROM pg_stat_activity AS a "
        f"WHERE a.pid = {name}.backend_pid "
        "AND (a.backend_start IS NULL OR "
        f"a.backend_start = {name}.backend_started_at))"
    )


def orphaned_preparations() -> sa.sql.elements.TextClause:
    """Preserve the preparation-specific predicate for existing operational callers."""
    return _orphaned_reservations(HumanReviewPreparation)


def owns_review_reservation(session: AsyncSession, principal_id: str) -> bool:
    """Reuse retained I/O capacity only within its original actor, session and task."""
    owner = session.info.get(_RESERVATION_OWNER)
    return (
        owner is not None
        and owner[0] == principal_id
        and owner[1] is asyncio.current_task()
    )


@asynccontextmanager
async def review_reservation(
    session: AsyncSession,
    principal_id: str,
    table: type[HumanReviewPreparation] | type[HumanReviewReadReservation],
    values: dict[str, Any],
    *,
    max_active: int,
    max_principal: int,
) -> AsyncIterator[bool]:
    """Count both resource kinds and retain their committed live backend ownership."""
    bind = session.bind
    assert isinstance(bind, (AsyncEngine, AsyncConnection))
    engine = bind if isinstance(bind, AsyncEngine) else bind.engine
    token = uuid4()
    admitted = False
    async with engine.connect() as connection:

        async def acquire() -> None:
            """Reap, count and claim atomically, then release every transaction lock."""
            nonlocal admitted
            async with connection.begin():
                await connection.execute(
                    sa.select(sa.func.pg_advisory_xact_lock(_ADMISSION_LOCK))
                )
                for resource in _TABLES:
                    await connection.execute(
                        sa.delete(resource).where(_orphaned_reservations(resource))
                    )
                active_rows = sa.union_all(
                    *(sa.select(resource.principal_id) for resource in _TABLES)
                ).subquery()
                active, principal_active = (
                    await connection.execute(
                        sa.select(
                            sa.func.count(),
                            sa.func.count().filter(
                                active_rows.c.principal_id == principal_id
                            ),
                        ).select_from(active_rows)
                    )
                ).one()
                if active >= max_active or principal_active >= max_principal:
                    return
                backend = (
                    await connection.execute(
                        sa.text(
                            "SELECT pid, backend_start FROM pg_stat_activity "
                            "WHERE pid = pg_backend_pid()"
                        )
                    )
                ).one()
                claimed = await connection.scalar(
                    insert(table)
                    .values(
                        **values,
                        principal_id=principal_id,
                        token=token,
                        backend_pid=backend.pid,
                        backend_started_at=backend.backend_start,
                    )
                    .on_conflict_do_nothing()
                    .returning(table.token)
                )
                admitted = claimed == token

        async def release() -> None:
            """Remove only this executor's ownership after retained I/O ends."""
            if admitted:
                async with connection.begin():
                    await connection.execute(
                        sa.delete(table).where(table.token == token)
                    )

        previous_owner = session.info.get(_RESERVATION_OWNER)
        owner = (principal_id, asyncio.current_task(), token)
        try:
            await complete_owned_work(asyncio.create_task(acquire()))
            if admitted:
                session.info[_RESERVATION_OWNER] = owner
            yield admitted
        finally:
            try:
                await complete_owned_work(asyncio.create_task(release()))
            finally:
                if session.info.get(_RESERVATION_OWNER) is owner:
                    if previous_owner is None:
                        session.info.pop(_RESERVATION_OWNER)
                    else:
                        session.info[_RESERVATION_OWNER] = previous_owner


@asynccontextmanager
async def preparation_reservation(
    session: AsyncSession,
    principal_id: str,
    group_id: UUID,
    task_id: UUID,
    policy_version: str,
) -> AsyncIterator[bool]:
    """Preserve cohort uniqueness while sharing principal and global read budgets."""
    async with review_reservation(
        session,
        principal_id,
        HumanReviewPreparation,
        {"group_id": group_id, "task_id": task_id, "policy_version": policy_version},
        max_active=MAX_ACTIVE_PREPARATIONS,
        max_principal=MAX_PRINCIPAL_PREPARATIONS,
    ) as admitted:
        yield admitted
