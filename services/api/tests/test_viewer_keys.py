"""PR 15 viewer keys: each writer of an access fact leaves the account's `viewer_keys`
rows equal to `viewer_run_keys` in its own commit."""

from unittest.mock import AsyncMock

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_custom_benchmarks_api import OWNER, STRANGER, _benchmark_with_forks
from test_identity_lifecycle import PROVIDER, event
from test_run_audience_keys import _corpus
from test_run_withheld import _answer_asks
from test_shared_job_walk_up import _lineage

from ge_api.db.tables import (
    CustomBenchmarkTask,
    JobSubmission,
    RunListHold,
    RunListKey,
    User,
    ViewerKey,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmark, CustomBenchmarkShare
from ge_api.services.benchmark_access import benchmark_access
from ge_api.services.benchmark_publishing import set_published
from ge_api.services.custom_benchmarks import set_member_order
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.identity_lifecycle import DeletionEvent, IdentityLifecycle
from ge_api.services.run_list_rows import store_runs
from ge_api.services.run_visibility import (
    run_live_checks,
    viewer_run_extras,
    viewer_run_keys,
)
from ge_api.services.user_roles import set_role
from ge_api.services.visibility import grant_share, revoke_share, set_visibility
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


async def _rows(session, viewer: str) -> set[str]:
    """The keys stored for *viewer*."""
    return set(
        await session.scalars(
            sa.select(ViewerKey.key).where(ViewerKey.viewer == viewer)
        )
    )


async def _rule(session, viewer: str) -> set[str]:
    """The keys `viewer_run_keys` gives *viewer* now; none for a disabled account."""
    principal = await DatabasePrincipalRepository.read_principal(session, viewer)
    return set(await viewer_run_keys(session, principal)) if principal else set()


async def _benchmark_reads(session, viewer: str) -> set[str]:
    """The benchmark ids `benchmark_access(edit=False)` gives *viewer*."""
    principal = await DatabasePrincipalRepository.read_principal(session, viewer)
    if principal is None:
        return set()
    return {
        str(benchmark_id)
        for benchmark_id in await session.scalars(
            sa.select(CustomBenchmark.benchmark_id).where(
                benchmark_access(principal, edit=False)
            )
        )
    }


async def _assert_cb_keys_match(session, viewer: str) -> None:
    """The stored `cb:` rows match `benchmark_access(edit=False)` for *viewer*."""
    actual = {
        key.removeprefix("cb:")
        for key in await _rows(session, viewer)
        if key.startswith("cb:")
    }
    assert actual == await _benchmark_reads(session, viewer)


async def test_a_share_and_its_revoke_add_and_remove_the_grantees_bench_row(
    client, session, users
) -> None:
    """The owner holds the benchmark from its creation; a grantee gets its `bench:` row
    with the share and loses it with the revoke, each matching the rule."""
    benchmark_id, _tasks = await _benchmark_with_forks(session, client, 1)
    assert f"bench_owner:{benchmark_id}" in await _rows(session, OWNER)
    await session.execute(
        sa.update(User).where(User.user_id == STRANGER).values(email="f@example.com")
    )
    path = f"/custom-benchmarks/{benchmark_id}/shares"
    grant = await client.put(
        path, headers=as_user(OWNER), json={"email": "f@example.com", "can_edit": False}
    )
    assert grant.status_code == 204, grant.text
    assert f"bench:{benchmark_id}" in await _rows(session, STRANGER)
    assert await _rows(session, STRANGER) == await _rule(session, STRANGER)
    await _assert_cb_keys_match(session, OWNER)
    await _assert_cb_keys_match(session, STRANGER)

    revoke = await client.delete(f"{path}/{STRANGER}", headers=as_user(OWNER))
    assert revoke.status_code == 204, revoke.text
    assert f"bench:{benchmark_id}" not in await _rows(session, STRANGER)
    assert await _rows(session, STRANGER) == await _rule(session, STRANGER)


async def test_publishing_gives_every_account_the_benchmark_and_unpublishing_takes_it(
    client, session, users
) -> None:
    """A publication is every account's fact, so each one's rows follow it."""
    benchmark_id, _tasks = await _benchmark_with_forks(session, client, 1)
    admin = Principal(user_id="dev-admin", role=Role.ADMIN)
    viewers = list(await session.scalars(sa.select(User.user_id)))

    await set_published(session, admin, benchmark_id, published=True)
    assert f"bench:{benchmark_id}" in await _rows(session, STRANGER)
    for viewer in viewers:
        assert await _rows(session, viewer) == await _rule(session, viewer), viewer
        await _assert_cb_keys_match(session, viewer)

    await set_published(session, admin, benchmark_id, published=False)
    assert f"bench:{benchmark_id}" not in await _rows(session, STRANGER)
    for viewer in viewers:
        assert await _rows(session, viewer) == await _rule(session, viewer), viewer
        await _assert_cb_keys_match(session, viewer)


async def test_a_role_change_rewrites_the_operator_audience_row(session, users) -> None:
    """Made an operator, an account holds `audience:evidence`; made a contributor
    again, it holds it no longer."""
    await set_role(session, STRANGER, Role.ADMIN)
    assert "audience:evidence" in await _rows(session, STRANGER)
    await set_role(session, STRANGER, Role.CONTRIBUTOR)
    assert "audience:evidence" not in await _rows(session, STRANGER)
    assert await _rows(session, STRANGER) == await _rule(session, STRANGER)


async def test_a_new_account_gets_its_rows_and_a_tombstone_takes_them_all(
    isolated_engine,
) -> None:
    """Signing in creates the account with its rows; the provider's deletion event
    leaves it none, in the feed's own transaction."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    alice = await DatabasePrincipalRepository(sessions).resolve(PROVIDER, "user_alice")
    assert alice is not None
    async with sessions() as session:
        assert f"user:{alice.user_id}" in await _rows(session, alice.user_id)

    await IdentityLifecycle(sessions, PROVIDER).reconcile(
        AsyncMock(return_value=[DeletionEvent.model_validate(event())])
    )

    async with sessions() as session:
        assert await _rows(session, alice.user_id) == set()


async def test_task_share_and_visibility_writers_update_live_keys(
    session, users
) -> None:
    """TaskShare, Task visibility, and the next run pass keep live keys current."""
    _jobs, _benchmark, successor = await _corpus(session)
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    grantee = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    assert not await viewer_run_extras(session, grantee)

    await grant_share(session, successor, owner, STRANGER)
    assert not await viewer_run_extras(session, grantee)
    assert await _rows(session, STRANGER) == await _rule(session, STRANGER)

    await set_visibility(session, successor, owner, TaskVisibility.SHARED)
    assert not await viewer_run_extras(session, grantee)
    await store_runs(
        session, list(await session.scalars(sa.select(JobSubmission.job_id)))
    )
    live = set(await viewer_run_extras(session, grantee))
    assert live
    assert {
        key for key in await _rows(session, STRANGER) if key.startswith("live:")
    } == {f"live:{job_id}" for job_id in live}
    assert await _rows(session, STRANGER) == await _rule(session, STRANGER)

    await set_visibility(session, successor, owner, TaskVisibility.PRIVATE)
    assert not await viewer_run_extras(session, grantee)
    assert not any(key.startswith("live:") for key in await _rows(session, STRANGER))

    await set_visibility(session, successor, owner, TaskVisibility.SHARED)
    assert await viewer_run_extras(session, grantee)
    assert await revoke_share(session, successor, owner, STRANGER)
    assert not await viewer_run_extras(session, grantee)
    assert not any(key.startswith("live:") for key in await _rows(session, STRANGER))
    assert await _rows(session, STRANGER) == await _rule(session, STRANGER)


async def test_removing_benchmark_member_removes_persisted_live_run_access(
    session, users
) -> None:
    """A member deletion removes a grantee's stored live key in the same write."""
    jobs, _benchmark, successor = await _lineage(session)
    successor_benchmark = await session.scalar(
        sa.select(CustomBenchmarkTask.benchmark_id).where(
            CustomBenchmarkTask.task_id == successor.task_id
        )
    )
    assert successor_benchmark is not None
    session.add(
        CustomBenchmarkShare(
            benchmark_id=successor_benchmark,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    await session.flush()

    grantee = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    job_ids = [job.job_id for job in jobs.values()]
    target_id = jobs["changed version"].job_id
    await store_runs(session, job_ids)
    live_key = f"live:{target_id}"
    assert target_id in set(await session.scalars(run_live_checks()))
    assert live_key in await _rows(session, STRANGER)
    assert target_id in await viewer_run_extras(session, grantee)
    live_pair = (
        sa.select(RunListKey.job_id)
        .join(ViewerKey, ViewerKey.key == RunListKey.key)
        .where(
            RunListKey.job_id == target_id,
            RunListKey.key == live_key,
            ViewerKey.viewer == STRANGER,
        )
    )
    assert await session.scalar(live_pair) == target_id

    await set_member_order(
        session,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        successor_benchmark,
        [],
        [successor.task_id],
    )
    assert target_id in set(await session.scalars(run_live_checks()))
    assert target_id not in await viewer_run_extras(session, grantee)
    assert target_id in set(await session.scalars(sa.select(RunListHold.job_id)))
    assert not set(
        await session.scalars(
            sa.select(RunListKey.key).where(RunListKey.job_id == target_id)
        )
    )
    assert live_key not in await _rows(session, STRANGER)

    await _answer_asks(session)
    assert target_id not in set(await session.scalars(sa.select(RunListHold.job_id)))
    assert await session.scalar(live_pair) is None


def test_the_migration_backfills_keys_for_existing_accounts(database_url: str) -> None:
    """Accounts that predate `viewer_keys` keep the runs their audience keys open."""
    from alembic import command
    from test_migrations import _alembic_config

    from ge_api.testing import temporary_migrated_database

    with temporary_migrated_database(database_url, purpose="viewer-keys") as url:
        config = _alembic_config(url)
        command.downgrade(config, "3a2668370544")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as connection:
                connection.execute(
                    sa.text(
                        "INSERT INTO users (user_id, role) VALUES "
                        "('existing-contributor', 'contributor'), "
                        "('existing-admin', 'admin')"
                    )
                )
            command.upgrade(config, "head")
            with engine.connect() as connection:
                rows = {
                    viewer: set(keys)
                    for viewer, keys in connection.execute(
                        sa.text(
                            "SELECT viewer, array_agg(key) FROM viewer_keys "
                            "WHERE viewer IN ('existing-contributor', "
                            "'existing-admin') "
                            "GROUP BY viewer"
                        )
                    )
                }
        finally:
            engine.dispose()

    assert rows == {
        "existing-contributor": {
            "audience:public",
            "audience:signed_in",
            "user:existing-contributor",
        },
        "existing-admin": {
            "audience:public",
            "audience:signed_in",
            "audience:evidence",
            "user:existing-admin",
        },
    }
