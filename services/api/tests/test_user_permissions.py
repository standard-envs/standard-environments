"""Each account's stored read keys follow its grants, benchmarks, role and status."""

import asyncio
import re
from contextlib import suppress
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_benchmark_sharing_authoring_locks import _wait_locked

from ge_api.db.tables import CustomBenchmark, Identity, IdentityDeletion, User
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import user_permissions as stored
from ge_core.ports.identity import ADMIN_ROLES, Role

OWNER, READER = "permissions-owner", "permissions-reader"


def _account_keys(user_id: str) -> list[str]:
    """What a signed-in account with no benchmark holds."""
    return ["audience:public", "audience:signed_in", f"user:{user_id}"]


async def _accounts(session: AsyncSession) -> None:
    """Store the owner and the reader as contributors."""
    session.add_all(
        [User(user_id=user_id, role=Role.CONTRIBUTOR) for user_id in (OWNER, READER)]
    )
    await session.flush()


async def _benchmark(session: AsyncSession, owner: str = OWNER) -> UUID:
    """Store a private benchmark of *owner*, as the create route writes one."""
    benchmark = CustomBenchmark(
        owner_id=owner,
        name=f"Permissions {uuid4()}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    return benchmark.benchmark_id


async def _held(session: AsyncSession, user_id: str) -> tuple[list[str], int]:
    """The account's stored keys and their generation, read from its row."""
    keys, generation = (
        await session.execute(
            sa.select(User.permissions, User.permissions_generation).where(
                User.user_id == user_id
            )
        )
    ).one()
    return list(keys), generation


async def test_a_new_account_holds_its_audiences_and_its_own_key(session) -> None:
    """An account's row carries its keys from the statement that stored it."""
    await _accounts(session)

    keys, generation = await _held(session, READER)

    assert keys == _account_keys(READER)
    assert generation == 1


async def test_a_grant_adds_the_benchmark_and_its_revoke_removes_it(session) -> None:
    """A share and its revoke each rewrite the grantee's keys and its generation."""
    await _accounts(session)
    benchmark = await _benchmark(session)
    before, generation = await _held(session, READER)
    share = CustomBenchmarkShare(
        benchmark_id=benchmark, user_id=READER, granted_by=OWNER
    )

    session.add(share)
    await session.flush()
    granted = await _held(session, READER)
    await session.delete(share)
    await session.flush()

    assert granted == ([*before, f"bench:{benchmark}"], generation + 1)
    assert await _held(session, READER) == (before, generation + 2)


async def test_an_owner_holds_both_keys_and_a_transfer_moves_them(session) -> None:
    """The owner holds the benchmark's owner and read keys until it changes hands."""
    await _accounts(session)
    benchmark = await _benchmark(session)
    owned = [f"bench_owner:{benchmark}", f"bench:{benchmark}"]
    first, _ = await _held(session, OWNER)

    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == benchmark)
        .values(owner_id=READER)
    )

    assert first == [*_account_keys(OWNER), *owned]
    assert (await _held(session, OWNER))[0] == _account_keys(OWNER)
    assert (await _held(session, READER))[0] == [*_account_keys(READER), *owned]


async def test_deleting_a_benchmark_takes_its_keys_from_owner_and_grantee(
    session,
) -> None:
    """The delete, and the share rows it cascades to, clear both accounts' keys."""
    await _accounts(session)
    benchmark = await _benchmark(session)
    session.add(
        CustomBenchmarkShare(benchmark_id=benchmark, user_id=READER, granted_by=OWNER)
    )
    await session.flush()

    await session.execute(
        sa.delete(CustomBenchmark).where(CustomBenchmark.benchmark_id == benchmark)
    )

    assert (await _held(session, OWNER))[0] == _account_keys(OWNER)
    assert (await _held(session, READER))[0] == _account_keys(READER)


@pytest.mark.parametrize("role", ADMIN_ROLES)
async def test_an_operator_holds_the_evidence_audience_and_no_benchmark_key(
    session, role
) -> None:
    """A role change rewrites the keys: an operator reads by audience, not by grant."""
    await _accounts(session)
    benchmark = await _benchmark(session)
    contributor, _ = await _held(session, OWNER)

    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(role=role)
    )
    operator, _ = await _held(session, OWNER)
    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(role=Role.CONTRIBUTOR)
    )

    assert operator == [
        "audience:public",
        "audience:signed_in",
        "audience:evidence",
        f"user:{OWNER}",
    ]
    assert f"bench:{benchmark}" in contributor
    assert (await _held(session, OWNER))[0] == contributor


async def test_a_deactivated_account_holds_nothing_until_it_is_active_again(
    session,
) -> None:
    """Deactivating empties the keys; activating again restores them."""
    await _accounts(session)
    await _benchmark(session)
    active, _ = await _held(session, OWNER)

    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(is_active=False)
    )
    inactive, _ = await _held(session, OWNER)
    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(is_active=True)
    )

    assert inactive == []
    assert (await _held(session, OWNER))[0] == active


async def test_a_tombstoned_identity_empties_its_account(session) -> None:
    """A provider deletion of any of the account's identities empties its keys."""
    await _accounts(session)
    session.add(Identity(provider="workos:test", subject="user_gone", user_id=READER))
    await session.flush()
    mapped, _ = await _held(session, READER)

    session.add(
        IdentityDeletion(
            provider="workos:test",
            subject="user_gone",
            event_id="event_01",
            deleted_at=datetime.now(UTC),
        )
    )
    await session.flush()

    assert mapped == _account_keys(READER)
    assert (await _held(session, READER))[0] == []
    assert (await _held(session, OWNER))[0] == _account_keys(OWNER)


async def test_an_identity_already_tombstoned_empties_the_account_it_joins(
    session,
) -> None:
    """A deletion recorded before its subject signs in empties the account it joins."""
    await _accounts(session)
    session.add(
        IdentityDeletion(
            provider="workos:test",
            subject="user_gone",
            event_id="event_01",
            deleted_at=datetime.now(UTC),
        )
    )
    await session.flush()

    session.add(Identity(provider="workos:test", subject="user_gone", user_id=READER))
    await session.flush()

    assert (await _held(session, READER))[0] == []


async def test_a_write_that_moves_no_key_leaves_the_generation(session) -> None:
    """A profile save, a renamed benchmark and a changed grant level rewrite nothing."""
    await _accounts(session)
    benchmark = await _benchmark(session)
    session.add(
        CustomBenchmarkShare(benchmark_id=benchmark, user_id=READER, granted_by=OWNER)
    )
    await session.flush()
    before = [await _held(session, user_id) for user_id in (OWNER, READER)]

    await session.execute(sa.update(User).values(display_name="Renamed"))
    await session.execute(sa.update(CustomBenchmark).values(name="Renamed"))
    await session.execute(sa.update(CustomBenchmarkShare).values(can_edit=True))

    assert [await _held(session, user_id) for user_id in (OWNER, READER)] == before


async def test_the_database_holds_the_functions_and_triggers_this_module_states(
    session,
) -> None:
    """The migrated database's function bodies and triggers are this module's own, so a
    change to either alone fails."""
    statements = stored.permission_sql()
    bodies = {
        re.match(r"CREATE FUNCTION (\w+)\(", statement)[1]: statement.split("$$")[1]
        for statement in statements
        if statement.startswith("CREATE FUNCTION")
    }
    triggers = {
        re.match(r"CREATE TRIGGER (\w+) AFTER (\w+) ON (\w+)", statement).groups()
        for statement in statements
        if statement.startswith("CREATE TRIGGER")
    }

    installed = await session.execute(
        sa.text("SELECT proname, prosrc FROM pg_proc WHERE proname = ANY(:names)"),
        {"names": list(bodies)},
    )
    fired = await session.execute(
        sa.text(
            "SELECT trigger_name, event_manipulation, event_object_table"
            " FROM information_schema.triggers"
            " WHERE trigger_name LIKE 'user_permissions_%'"
            " AND action_orientation = 'STATEMENT'"
        )
    )

    assert len(bodies) + len(triggers) == len(statements)
    assert dict(installed.tuples().all()) == bodies
    assert set(fired.tuples().all()) == triggers
    assert {table for _name, _event, table in triggers} == {
        table for table, _accounts_named, _columns in stored.SOURCES
    }


async def test_two_grants_at_once_both_reach_the_account(isolated_engine) -> None:
    """A grant committed while another waits on the account's row is in the keys the
    waiting one writes."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup:
        await _accounts(setup)
        benchmarks = [await _benchmark(setup), await _benchmark(setup)]
        await setup.commit()
    pending = None
    async with factory() as first, factory() as second, factory() as observer:
        try:
            first.add(
                CustomBenchmarkShare(
                    benchmark_id=benchmarks[0], user_id=READER, granted_by=OWNER
                )
            )
            await first.flush()
            pid = await second.scalar(sa.text("SELECT pg_backend_pid()"))
            second.add(
                CustomBenchmarkShare(
                    benchmark_id=benchmarks[1], user_id=READER, granted_by=OWNER
                )
            )
            pending = asyncio.create_task(second.flush())
            await _wait_locked(observer, pid, pending)
            await first.commit()
            await asyncio.wait_for(pending, 5)
            await second.commit()

            keys, _ = await _held(observer, READER)
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await second.rollback()
            await first.rollback()

    assert keys == [
        *_account_keys(READER),
        *sorted(f"bench:{benchmark}" for benchmark in benchmarks),
    ]
