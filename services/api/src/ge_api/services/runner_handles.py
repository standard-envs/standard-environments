"""SN-U10: remote-runner handles as `runner_handles` rows, one short transaction
per call so a save never waits on the job row its caller holds."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import RunnerHandle


class PostgresHandleStore:
    """`HandleStore` over `runner_handles`, shared by every replica."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        """Read and write handles through *sessions*, one short transaction each."""
        self._sessions = sessions

    async def load(self, job_id: UUID) -> str | None:
        """The job's handle JSON, or None when none was saved."""
        async with self._sessions() as session:
            return await session.scalar(
                sa.select(RunnerHandle.handle).where(RunnerHandle.job_id == job_id)
            )

    async def save(self, job_id: UUID, provider: str, handle: str) -> None:
        """Replace the job's handle and commit before returning."""
        statement = pg_insert(RunnerHandle).values(
            job_id=job_id, provider=provider, handle=handle
        )
        statement = statement.on_conflict_do_update(
            index_elements=[RunnerHandle.job_id],
            set_={
                "provider": statement.excluded.provider,
                "handle": statement.excluded.handle,
                "updated_at": sa.func.now(),
            },
        )
        async with self._sessions() as session, session.begin():
            await session.execute(statement)
