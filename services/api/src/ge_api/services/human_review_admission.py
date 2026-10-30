"""Database-wide preparation reservations without transactions during artifact I/O."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from ge_api.db.tables.human_reviews import HumanReviewPreparation

MAX_ACTIVE_PREPARATIONS = 4
MAX_PRINCIPAL_PREPARATIONS = 1
_ADMISSION_LOCK = 615733231


def orphaned_preparations() -> sa.sql.elements.TextClause:
    """Retain a live PID when its start time is hidden from the current DB role."""
    return sa.text(
        "NOT EXISTS (SELECT 1 FROM pg_stat_activity AS a "
        "WHERE a.pid = human_review_preparations.backend_pid "
        "AND (a.backend_start IS NULL OR "
        "a.backend_start = human_review_preparations.backend_started_at))"
    )


@asynccontextmanager
async def preparation_reservation(
    session: AsyncSession,
    principal_id: str,
    group_id: UUID,
    task_id: UUID,
    policy_version: str,
) -> AsyncIterator[bool]:
    """Reserve a live backend; reclaim disconnected owners on admission."""
    bind = session.bind
    assert isinstance(bind, (AsyncEngine, AsyncConnection))
    engine = bind if isinstance(bind, AsyncEngine) else bind.engine
    token = uuid4()
    table = HumanReviewPreparation
    async with engine.connect() as connection:
        async with connection.begin():
            await connection.execute(
                sa.select(sa.func.pg_advisory_xact_lock(_ADMISSION_LOCK))
            )
            await connection.execute(sa.delete(table).where(orphaned_preparations()))
            active, principal_active = (
                await connection.execute(
                    sa.select(
                        sa.func.count(),
                        sa.func.count().filter(table.principal_id == principal_id),
                    ).select_from(table)
                )
            ).one()
            admitted = False
            if (
                active < MAX_ACTIVE_PREPARATIONS
                and principal_active < MAX_PRINCIPAL_PREPARATIONS
            ):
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
                        group_id=group_id,
                        task_id=task_id,
                        policy_version=policy_version,
                        principal_id=principal_id,
                        token=token,
                        backend_pid=backend.pid,
                        backend_started_at=backend.backend_start,
                    )
                    .on_conflict_do_nothing()
                    .returning(table.token)
                )
                admitted = claimed == token
        try:
            yield admitted
        finally:
            if admitted:
                async with connection.begin():
                    await connection.execute(
                        sa.delete(table).where(table.token == token)
                    )
