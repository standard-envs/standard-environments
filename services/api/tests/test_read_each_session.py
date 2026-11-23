"""A reading session leaves no transaction open after any read call, and what it read
stays usable."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.read_each import reading
from ge_api.db.tables import User
from ge_api.testing import worker_sessions
from ge_core.ports.identity import Role


@pytest.mark.parametrize("call", ["execute", "scalar", "scalars", "get", "refresh"])
async def test_no_read_call_leaves_a_transaction_open(isolated_engine, call):
    """Each way a rebuild reads leaves its backend outside a transaction, and the rows
    it returned still read afterwards."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="reader", role=Role.CONTRIBUTOR, display_name="Reader"))
        await seed.commit()
    async with reading(factory)() as session:
        select = sa.select(User).where(User.user_id == "reader")
        if call == "execute":
            found = (await session.execute(select)).scalars().one()
        elif call == "scalar":
            found = await session.scalar(select)
        elif call == "scalars":
            found = (await session.scalars(select)).one()
        else:
            found = await session.get(User, "reader")
            if call == "refresh":
                await session.refresh(found)
        async with isolated_engine.connect() as probe:
            idle = await probe.scalar(
                sa.text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE pid <> pg_backend_pid() AND datname = current_database()"
                    " AND state = 'idle in transaction'"
                )
            )
        assert idle == 0
        assert found is not None and found.display_name == "Reader"


async def test_a_factory_bound_to_one_connection_is_returned_as_it_is(session):
    """A test's connection owns its transaction, so a read there joins it."""
    sessions = worker_sessions(session)
    assert reading(sessions) is sessions


async def test_a_reading_factory_keeps_the_session_class_it_was_made_from(
    isolated_engine,
):
    """A factory made from a session subclass reads with that subclass."""

    class Mine(AsyncSession):
        """A session class of the caller's own."""

    factory = async_sessionmaker(isolated_engine, class_=Mine, expire_on_commit=False)
    async with reading(factory)() as session:
        assert isinstance(session, Mine)
