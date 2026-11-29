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
from ge_api.services.benchmark_publishing import set_published
from ge_api.services.identity_lifecycle import (
    DeletionEvent,
    IdentityLifecycle,
    OwnerMapping,
    identity_lock,
)
from ge_api.services.public_benchmarks import STRANGER
from ge_api.services.run_visibility import viewer_run_keys
from ge_core.ports.identity import ADMIN_ROLES, Principal, Role

OWNER, READER = "permissions-owner", "permissions-reader"
PUBLISHER = "permissions-publisher"
PROVIDER = "permissions-provider"


def _account_keys(user_id: str) -> list[str]:
    """What a signed-in account with no benchmark holds."""
    return [
        "audience:public",
        "audience:signed_in",
        f"user:{user_id}",
        "bench:open",
    ]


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
    """An account's row holds its keys from the statement that stored it."""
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
    """The owner holds the benchmark's owner and read keys until its owner changes."""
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
    assert {"bench:open", f"bench:{benchmark}"} <= set(contributor)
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
        re.match(r"CREATE TRIGGER (\w+) (\w+) (\w+) ON (\w+)", statement).groups()
        for statement in statements
        if statement.startswith("CREATE TRIGGER")
    }

    installed = await session.execute(
        sa.text("SELECT proname, prosrc FROM pg_proc WHERE proname = ANY(:names)"),
        {"names": list(bodies)},
    )
    fired = await session.execute(
        sa.text(
            "SELECT trigger_name, action_timing, event_manipulation,"
            " event_object_table FROM information_schema.triggers"
            " WHERE trigger_name LIKE 'user_permissions_%'"
        )
    )

    assert len(bodies) + len(triggers) == len(statements)
    assert dict(installed.tuples().all()) == bodies
    assert set(fired.tuples().all()) == triggers
    assert {table for _name, _timing, _event, table in triggers} == {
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


async def test_a_reader_with_no_account_holds_its_audiences_and_its_own_key(
    session,
) -> None:
    """The public listing's reader is stored nowhere and reads as a signed-in
    stranger, less the open key no reader matches by yet."""
    held = await viewer_run_keys(session, STRANGER)
    assert [*held, "bench:open"] == _account_keys(STRANGER.user_id)


@pytest.mark.parametrize("closed", ["deactivated", "tombstoned"])
async def test_an_account_holding_nothing_reads_no_published_benchmark(
    session, closed
) -> None:
    """An account whose stored list is empty gets no key from a published benchmark
    that an active account reads."""
    await _accounts(session)
    session.add(User(user_id=PUBLISHER, role=Role.ADMIN))
    await session.flush()
    benchmark = await set_published(
        session,
        Principal(user_id=PUBLISHER, role=Role.ADMIN),
        await _benchmark(session),
        published=True,
    )
    if closed == "deactivated":
        await session.execute(
            sa.update(User).where(User.user_id == OWNER).values(is_active=False)
        )
    else:
        gone = {"provider": "workos:test", "subject": "user_gone"}
        session.add(Identity(**gone, user_id=OWNER))
        await session.flush()
        session.add(
            IdentityDeletion(**gone, event_id="event_01", deleted_at=datetime.now(UTC))
        )
    await session.flush()
    owner, reader = (
        Principal(user_id=user_id, role=Role.CONTRIBUTOR) for user_id in (OWNER, READER)
    )

    assert await viewer_run_keys(session, owner) == []
    assert f"bench:{benchmark.benchmark_id}" in await viewer_run_keys(session, reader)


# Review (Codex #2983, polling) invalid: PostgreSQL emits no lock-wait event, so this
# bounded 5 s check counts waiters as `_wait_locked` does for one, and `runtime_source`
# in `scripts/polling_guard/common.py` excludes `tests/` from Code rule 10.
async def _waiting(observer: AsyncSession, count: int, *settled: asyncio.Task) -> None:
    """Return once *count* of this database's sessions wait on a PostgreSQL lock, or
    every task in *settled* has ended."""
    probe = sa.text(
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    for _ in range(500):
        waiting = await observer.scalar(probe)
        await observer.rollback()
        if waiting >= count or (settled and all(task.done() for task in settled)):
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{count} sessions did not wait on a PostgreSQL lock")


def _deleted(*subjects: str) -> list[DeletionEvent]:
    """One WorkOS deletion event for each subject, in the order given."""
    return [
        DeletionEvent.model_validate(
            {
                "id": f"event_{subject.removeprefix('user_')}",
                "event": "user.deleted",
                "created_at": "2026-11-28T00:00:00Z",
                "data": {"id": subject},
            }
        )
        for subject in subjects
    ]


async def _finish(*tasks: asyncio.Task) -> list[object]:
    """Each task's result or the error it raised, cancelling what outlives 10 s."""
    try:
        return await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), 10
        )
    finally:
        for task in tasks:
            task.cancel()


async def test_a_tombstone_and_a_mapping_of_one_subject_both_finish(
    isolated_engine,
) -> None:
    """The feed takes the account before the identity, as `map_owners` does, so the
    mapping waits for the tombstone and is then refused."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup:
        await _accounts(setup)
        setup.add(Identity(provider=PROVIDER, subject="user_1", user_id=OWNER))
        await setup.commit()
    lifecycle = IdentityLifecycle(factory, PROVIDER)

    async def page(_cursor: str | None) -> list[DeletionEvent]:
        """The one deletion the feed reads."""
        return _deleted("user_1")

    async with factory() as holder, factory() as observer:
        await identity_lock(holder, f"{PROVIDER}\nuser_1")
        tombstone = asyncio.create_task(lifecycle.drain(page))
        await _waiting(observer, 1)
        mapping = asyncio.create_task(
            lifecycle.map_owners([OwnerMapping(subject="user_1", user_id=OWNER)])
        )
        await _waiting(observer, 2)
        await holder.rollback()
        read, refused = await _finish(tombstone, mapping)
        keys, _ = await _held(observer, OWNER)

    assert read == 1
    assert isinstance(refused, ValueError)
    assert str(refused) == "Deleted subject: user_1"
    assert keys == []


async def test_a_page_of_tombstones_and_a_grant_to_its_accounts_both_finish(
    isolated_engine,
) -> None:
    """A page's tombstones are one statement, so its accounts lock in id order like the
    grant that names them both."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    granter = "permissions-granter"
    async with factory() as setup:
        await _accounts(setup)
        setup.add(User(user_id=granter, role=Role.CONTRIBUTOR))
        # Subject order is the reverse of the accounts' id order.
        setup.add_all(
            Identity(provider=PROVIDER, subject=subject, user_id=user_id)
            for subject, user_id in (("user_1", READER), ("user_2", OWNER))
        )
        await setup.flush()
        benchmark = await _benchmark(setup, granter)
        await setup.commit()
    lifecycle = IdentityLifecycle(factory, PROVIDER)

    async def page(_cursor: str | None) -> list[DeletionEvent]:
        """Both deletions in one page."""
        return _deleted("user_1", "user_2")

    async def grant() -> None:
        """Grant the benchmark to both accounts in one statement."""
        async with factory.begin() as session:
            await session.execute(
                sa.insert(CustomBenchmarkShare).values(
                    [
                        {
                            "benchmark_id": benchmark,
                            "user_id": user_id,
                            "granted_by": granter,
                        }
                        for user_id in (OWNER, READER)
                    ]
                )
            )

    async with factory() as holder, factory() as observer:
        await identity_lock(holder, f"{PROVIDER}\nuser_2")
        tombstones = asyncio.create_task(lifecycle.drain(page))
        await _waiting(observer, 1)
        granted = asyncio.create_task(grant())
        await _waiting(observer, 2, granted)
        await holder.rollback()
        results = await _finish(tombstones, granted)
        held = [(await _held(observer, user_id))[0] for user_id in (OWNER, READER)]

    assert results == [2, None]
    assert held == [[], []]


async def test_two_benchmark_deletes_crossing_owner_and_grantee_both_finish(
    isolated_engine,
) -> None:
    """A delete locks its owner and grantees in id order before its cascade, so two
    benchmarks whose owners hold each other's grant delete one after the other."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    early = "permissions-early"
    async with factory() as setup:
        await _accounts(setup)
        setup.add(User(user_id=early, role=Role.CONTRIBUTOR))
        await setup.flush()
        crossing = []
        for owner, grantees in ((OWNER, (early, READER)), (READER, (OWNER,))):
            benchmark = await _benchmark(setup, owner)
            setup.add_all(
                CustomBenchmarkShare(
                    benchmark_id=benchmark, user_id=grantee, granted_by=owner
                )
                for grantee in grantees
            )
            crossing.append(benchmark)
        await setup.commit()

    async def delete(benchmark: UUID) -> None:
        """Delete the benchmark as its own transaction."""
        async with factory.begin() as session:
            await session.execute(
                sa.delete(CustomBenchmark).where(
                    CustomBenchmark.benchmark_id == benchmark
                )
            )

    async with factory() as holder, factory() as observer:
        # Unordered, the first delete would hold its owner and wait here on a grantee
        # while the second took the reader's row and then waited on that owner.
        await holder.execute(
            sa.select(User.user_id).where(User.user_id == early).with_for_update()
        )
        first = asyncio.create_task(delete(crossing[0]))
        await _waiting(observer, 1)
        second = asyncio.create_task(delete(crossing[1]))
        await _waiting(observer, 2, second)
        await holder.rollback()
        results = await _finish(first, second)
        held = [(await _held(observer, user_id))[0] for user_id in (OWNER, READER)]

    assert results == [None, None]
    assert held == [_account_keys(OWNER), _account_keys(READER)]
