"""Helpers for tests of the round identity migration."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from dataset_reads_api_support import _member, _publication
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ge_api.db.tables.identity import User
from ge_core.ports.identity import Role


async def _dataset(url: str) -> UUID:
    """One published dataset the completed-round rows may reference."""
    engine = create_async_engine(url)
    try:
        async with async_sessionmaker(engine)() as session:
            session.add(User(user_id="dev-admin", role=Role.ADMIN))
            await session.flush()
            dataset = await _publication(session, name="pb", seed="pb", task_count=2)
            for ordinal in range(2):
                await _member(session, dataset, ordinal=ordinal, seed="pb")
            # A committed dataset must bind each app identity; these tasks name none.
            await session.execute(
                sa.text("UPDATE canonical_dataset_tasks SET app_identities = '{}'")
            )
            await session.commit()
            return dataset
    finally:
        await engine.dispose()
