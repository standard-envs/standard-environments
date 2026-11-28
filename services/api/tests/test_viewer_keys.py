"""PR 15 viewer keys: each writer of an access fact leaves the account's `viewer_keys`
rows equal to `viewer_run_keys` in its own commit."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import NamedTuple
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from run_withheld_test_support import GRANTEE, OPERATOR
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_custom_benchmark_rounds_api import (
    _benchmark as _rounds_benchmark,
)
from test_custom_benchmark_rounds_api import (
    _group as _rounds_group,
)
from test_custom_benchmark_rounds_api import (
    _trial as _rounds_trial,
)
from test_custom_benchmarks_api import (
    OWNER,
    STRANGER,
    _appended,
    _benchmark_with_forks,
    _forks,
)
from test_fork_run_returns import _fork
from test_identity_lifecycle import PROVIDER, event
from test_run_audience_keys import _corpus
from test_run_holds import _filters
from test_run_withheld import _answer_asks, _public_run, _withheld
from test_shared_job_walk_up import _lineage

from ge_api.db.tables import (
    CustomBenchmarkTask,
    JobSubmission,
    RunGroup,
    RunGroupJob,
    RunListHold,
    RunListKey,
    RunListRow,
    ScoreRefreshQueue,
    Task,
    User,
    ViewerKey,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmark, CustomBenchmarkShare
from ge_api.services import owned_run_deletion, run_list_reads
from ge_api.services.benchmark_access import benchmark_access
from ge_api.services.benchmark_publishing import set_published
from ge_api.services.custom_benchmarks import (
    BenchmarkFields,
    append_owned_tasks,
    archive_custom_benchmark,
    create_custom_benchmark,
    replace_owned_tasks,
    repoint_members,
    set_member_order,
)
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.identity_lifecycle import DeletionEvent, IdentityLifecycle
from ge_api.services.lock_order import forget_for_harness
from ge_api.services.run_list_rows import drain_run_asks, store_runs
from ge_api.services.run_visibility import (
    run_live_checks,
    store_benchmark_keys,
    store_live_pairs,
    store_viewer_keys,
    task_live_runs,
    viewer_run_extras,
    viewer_run_grants,
    viewer_run_keys,
)
from ge_api.services.score_projection import drain_queued
from ge_api.services.sync_reads import RunListSelection, readable_run_lists
from ge_api.services.user_roles import set_role
from ge_api.services.visibility import grant_share, revoke_share, set_visibility
from ge_api.testing import as_user, worker_sessions
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import ADMIN_ROLES, Principal, Role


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


@pytest.mark.parametrize("can_edit", [False, True], ids=["view", "edit"])
async def test_a_share_and_its_revoke_add_and_remove_the_grantees_bench_row(
    client, session, users, can_edit
) -> None:
    """The owner holds the benchmark from creation; a View or Edit grantee gets its
    `bench:` row with the share and loses it with the revoke, each matching the rule."""
    benchmark_id, _tasks = await _benchmark_with_forks(session, client, 1)
    assert f"bench_owner:{benchmark_id}" in await _rows(session, OWNER)
    await session.execute(
        sa.update(User).where(User.user_id == STRANGER).values(email="f@example.com")
    )
    path = f"/custom-benchmarks/{benchmark_id}/shares"
    grant = await client.put(
        path,
        headers=as_user(OWNER),
        json={"email": "f@example.com", "can_edit": can_edit},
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

    # The sign-in writes for the `users` fixture's accounts, which it inserts rowless.
    await store_viewer_keys(session)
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


async def test_refresh_does_not_restore_an_operator_role_from_a_cached_user(
    isolated_engine,
) -> None:
    """A refresh after a committed demotion must not re-add operator keys."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as setup, setup.begin():
        setup.add(User(user_id=STRANGER, role=Role.ADMIN))

    async with sessions() as stale:
        cached = await stale.get(User, STRANGER)
        assert cached is not None and cached.role is Role.ADMIN
        async with sessions() as writer, writer.begin():
            current = await writer.get(User, STRANGER)
            assert current is not None
            current.role = Role.CONTRIBUTOR
            await writer.flush()
            await store_viewer_keys(writer, [STRANGER])

        assert "audience:evidence" not in await _rows(stale, STRANGER)
        await store_viewer_keys(stale, [STRANGER])
        assert "audience:evidence" not in await _rows(stale, STRANGER)


async def test_new_private_benchmark_adds_filter_keys_for_existing_operators(
    client, session, users
) -> None:
    """Existing operators receive the filter key for a newly created benchmark."""
    benchmark_id, _tasks = await _benchmark_with_forks(session, client, 1)

    for operator in ("dev-admin", "dev-dev"):
        assert str(benchmark_id) in await _benchmark_reads(session, operator)
        assert f"cb:{benchmark_id}" in await _rows(session, operator)
        await _assert_cb_keys_match(session, operator)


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
    target_keys = sa.select(RunListKey.key).where(RunListKey.job_id == target_id)
    before = set(await session.scalars(target_keys))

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
    assert set(await session.scalars(target_keys)) == _filters(before)
    assert live_key not in await _rows(session, STRANGER)

    await _answer_asks(session)
    assert target_id not in set(await session.scalars(sa.select(RunListHold.job_id)))
    assert await session.scalar(live_pair) is None


async def test_undoing_a_return_refreshes_the_live_grant_for_its_run(
    client, session, users
) -> None:
    """A return removal drops a live key even when the candidate set stays the same."""
    benchmark, tasks = await _rounds_benchmark(session, 1)
    parent = tasks[0]
    parent.visibility = TaskVisibility.BENCHMARK
    group = await _rounds_group(session, benchmark, tasks)
    parent_job, _ = await _rounds_trial(session, group, parent)
    fork = await _fork(session, parent, seed="returned-live-key")
    target, _ = await _rounds_trial(
        session, group, fork, retry_of=parent_job, member=False
    )
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    await session.flush()
    await _answer_asks(session)

    grantee = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    target_id = target.job_id
    live_key = f"live:{target_id}"
    returned = await client.post(
        f"/forks/{fork.task_id}/return-runs", headers=as_user("dev-admin")
    )
    assert returned.status_code == 200, returned.text
    await store_runs(session, [target_id])
    await store_viewer_keys(session, [STRANGER])
    assert target_id in set(await session.scalars(run_live_checks()))
    assert await session.scalar(
        sa.select(RunListRow.live_check).where(RunListRow.job_id == target_id)
    )
    assert live_key in await _rows(session, STRANGER)
    assert target_id in await viewer_run_extras(session, grantee)

    removed = await client.delete(
        f"/forks/{fork.task_id}/return-runs", headers=as_user("dev-admin")
    )
    assert removed.status_code == 204, removed.text

    assert target_id in set(await session.scalars(run_live_checks()))
    assert target_id not in await viewer_run_extras(session, grantee)
    assert live_key in await _rows(session, STRANGER)
    assert target_id in await _withheld(session, grantee)

    await _answer_asks(session)

    assert target_id not in set(await session.scalars(sa.select(RunListHold.job_id)))
    assert await session.scalar(
        sa.select(RunListRow.live_check).where(RunListRow.job_id == target_id)
    )
    assert live_key not in await _rows(session, STRANGER)


def test_the_migration_backfills_keys_for_existing_accounts(database_url: str) -> None:
    """Accounts that predate `viewer_keys` keep the runs their audience keys open; one
    whose identity a provider deleted gets none, as `store_viewer_keys` writes it."""
    from alembic import command
    from test_migrations import _alembic_config

    from ge_api.testing import temporary_migrated_database

    with temporary_migrated_database(database_url, purpose="viewer-keys") as url:
        config = _alembic_config(url)
        command.downgrade(config, "3c5e91a7d2b4")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as connection:
                connection.execute(
                    sa.text(
                        "INSERT INTO users (user_id, role) VALUES "
                        "('existing-contributor', 'contributor'), "
                        "('existing-admin', 'admin'), "
                        "('existing-deleted', 'contributor')"
                    )
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO identities (provider, subject, user_id) "
                        "VALUES ('workos', 'user_deleted', 'existing-deleted')"
                    )
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO identity_deletions "
                        "(provider, subject, event_id, deleted_at) "
                        "VALUES ('workos', 'user_deleted', 'event_deleted', now())"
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
                            "'existing-admin', 'existing-deleted') "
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


async def _assert_every_account_matches(session) -> None:
    """Every account's stored rows equal the full recompute `viewer_run_keys` gives."""
    for viewer in await session.scalars(sa.select(User.user_id)):
        assert await _rows(session, viewer) == await _rule(session, viewer), viewer


async def test_a_live_run_whose_group_moves_benchmark_reaches_the_new_reader(
    session, users
) -> None:
    """A live run moved from B1's group to B2 leaves B1's reader and reaches B2's once
    the pass answers it, though the new reader held none of its keys before."""
    jobs, _first, successor = await _lineage(session)
    second, _tasks = await _rounds_benchmark(session, 1)
    successors = await session.scalar(
        sa.select(CustomBenchmarkTask.benchmark_id).where(
            CustomBenchmarkTask.task_id == successor.task_id
        )
    )
    assert successors is not None
    reader = "moved-run-reader"
    session.add(User(user_id=reader, role=Role.CONTRIBUTOR))
    await session.flush()
    session.add_all(
        CustomBenchmarkShare(
            benchmark_id=benchmark_id, user_id=user_id, granted_by=OWNER, can_edit=False
        )
        for benchmark_id, user_id in (
            (successors, STRANGER),
            (successors, reader),
            (second.benchmark_id, reader),
        )
    )
    await session.flush()
    target = jobs["changed version"].job_id
    await store_runs(session, [job.job_id for job in jobs.values()])
    await store_viewer_keys(session)
    assert f"live:{target}" in await _rows(session, STRANGER)
    assert f"live:{target}" not in await _rows(session, reader)

    group_id = await session.scalar(
        sa.select(RunGroupJob.group_id).where(
            RunGroupJob.job_id == jobs["launched"].job_id
        )
    )
    await session.execute(
        sa.update(RunGroup)
        .where(RunGroup.group_id == group_id)
        .values(custom_benchmark_id=second.benchmark_id)
    )
    await _answer_asks(session)

    assert f"live:{target}" in await _rule(session, reader)
    assert f"live:{target}" not in await _rule(session, STRANGER)
    await _assert_every_account_matches(session)


async def _held_public_pass(session, readers: list[str]) -> int:
    """Add *readers*, hold a public run by making its task private, and return the
    statements the pass issues answering it."""
    session.add_all(User(user_id=reader, role=Role.CONTRIBUTOR) for reader in readers)
    await session.flush()
    job, _trial, task = await _public_run(session)
    await store_viewer_keys(session)
    held = sa.select(RunListKey.key).where(RunListKey.job_id == job.job_id)
    before = set(await session.scalars(held))
    assert "audience:public" in before
    contributor = Principal(user_id=task.contributor_id, role=Role.CONTRIBUTOR)
    await set_visibility(session, task, contributor, TaskVisibility.PRIVATE)
    assert set(await session.scalars(held)) == _filters(before)
    assert job.job_id in set(await session.scalars(sa.select(RunListHold.job_id)))

    # Queued grades first, as `_answer_asks` runs them; only the asks' pass is counted.
    await session.execute(
        sa.update(ScoreRefreshQueue)
        .where(ScoreRefreshQueue.xact_id == sa.func.txid_current_if_assigned())
        .values(xact_id=0)
    )
    await drain_queued(worker_sessions(session))
    statements: list[str] = []

    def count(conn, cursor, statement, parameters, context, executemany) -> None:
        """Record each statement the pass sends."""
        statements.append(statement)

    bind = session.sync_session.bind
    sa.event.listen(bind, "before_cursor_execute", count)
    try:
        await drain_run_asks(worker_sessions(session))
    finally:
        sa.event.remove(bind, "before_cursor_execute", count)
    assert job.job_id not in set(await session.scalars(sa.select(RunListHold.job_id)))
    assert set(await session.scalars(held))
    return len(statements)


async def test_answering_a_held_public_run_costs_the_same_at_5_and_50_accounts(
    session, users
) -> None:
    """Every account holds `audience:public`, so the pass answering a held public run
    must not recompute each one; the statements it sends stay flat as accounts grow."""
    few = await _held_public_pass(session, [f"held-few-{n}" for n in range(5)])
    many = await _held_public_pass(session, [f"held-many-{n}" for n in range(45)])
    print(f"held public pass statements: 5 readers={few} 50 readers={many}")
    assert many == few
    await _assert_every_account_matches(session)


READER = "user_oracleReader"
OUTSIDER = "user_oracleOutsider"
SECOND = "user_oracleSecond"
STRANGER_EMAIL = "oracle-stranger@example.com"
CONTRIBUTOR = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="dev-admin", role=Role.ADMIN)


class Lent(NamedTuple):
    """`_lent`'s scene: the lineage's runs, the runs' benchmark, the changed version and
    its benchmark, and the signed-in reader and outsider."""

    jobs: dict[str, JobSubmission]
    first: CustomBenchmark
    successor: Task
    member: UUID
    reader: str
    outsider: str

    @property
    def changed(self) -> str:
        """The lent run's `live:` key."""
        return f"live:{self.jobs['changed version'].job_id}"


def _email(subject: str) -> str:
    """The email *subject* signs in with."""
    return f"{subject}@example.com"


async def _sign_in(session, subject: str) -> str:
    """Create *subject*'s account as its first sign-in does; returns its user id."""
    sessions = worker_sessions(session)
    principal = await DatabasePrincipalRepository(sessions).resolve(
        PROVIDER, subject, email=_email(subject)
    )
    assert principal is not None
    return principal.user_id


async def _grant(client, benchmark_id: UUID, email: str) -> None:
    """Share *benchmark_id* read-only with the account at *email*, as its owner does."""
    granted = await client.put(
        f"/custom-benchmarks/{benchmark_id}/shares",
        headers=as_user(OWNER),
        json={"email": email, "can_edit": False},
    )
    assert granted.status_code == 204, granted.text


async def _created(session, benchmark: CustomBenchmark) -> None:
    """The key write `create_custom_benchmark` makes, which `_rounds_benchmark` skips:
    the benchmark's own keys and the `live:` pairs of runs crossing its members."""
    members = await session.scalars(
        sa.select(CustomBenchmarkTask.task_id).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id
        )
    )
    await store_benchmark_keys(session, benchmark.benchmark_id)
    await store_live_pairs(session, task_live_runs(list(members)))


async def test_creating_a_benchmark_costs_the_same_whatever_the_operator_count(
    session, users
) -> None:
    """A new private benchmark's create sends as many statements with four more
    operators as without, adds only its own keys, and leaves every operator exact."""
    statements: list[str] = []

    def count(conn, cursor, statement, parameters, context, executemany) -> None:
        """Record each statement the create sends."""
        statements.append(statement)

    async def create(name: str) -> tuple[int, UUID]:
        """Create a private benchmark as OWNER in its own request; its statement count
        and id."""
        forget_for_harness(session)  # stands in for the previous request's commit
        statements.clear()
        bind = session.sync_session.bind
        sa.event.listen(bind, "before_cursor_execute", count)
        try:
            benchmark = await create_custom_benchmark(
                session,
                CONTRIBUTOR,
                BenchmarkFields(
                    name=name,
                    description="",
                    domain_keys=("software_computing",),
                    capability_keys=("coding_software_maintenance",),
                    environment_keys=(),
                    tags=(),
                ),
            )
        finally:
            sa.event.remove(bind, "before_cursor_execute", count)
        return len(statements), benchmark.benchmark_id

    async def pairs() -> set[tuple[str, str]]:
        """Every stored `(viewer, key)` row."""
        found = await session.execute(sa.select(ViewerKey.viewer, ViewerKey.key))
        return {(viewer, key) for viewer, key in found}

    operators = sa.select(User.user_id).where(User.role.in_(ADMIN_ROLES))
    seeded = list(await session.scalars(operators))
    assert seeded
    await store_viewer_keys(session)
    # The first create runs one-time reads; only the next two are compared.
    await create("Operator count warm-up")
    seeded_only, _first = await create("Beside the seeded operators")
    session.add_all(
        User(user_id=f"extra-operator-{n}", role=Role.ADMIN) for n in range(4)
    )
    await session.flush()
    await store_viewer_keys(session)
    before = await pairs()
    four_more, made = await create("Beside four more operators")
    after = await pairs()

    print(f"create statements: seeded={seeded_only} four more={four_more}")
    assert four_more == seeded_only
    viewers = [OWNER, *await session.scalars(operators)]
    assert len(viewers) == len(seeded) + 5
    expected = {(OWNER, f"bench:{made}"), (OWNER, f"bench_owner:{made}")}
    expected |= {(viewer, f"cb:{made}") for viewer in viewers}
    assert after - before == expected
    assert before <= after
    for viewer in viewers:
        assert await _rows(session, viewer) == await _rule(session, viewer), viewer


async def _tombstone(session, subject: str) -> None:
    """Delete *subject*'s identity through the provider's deletion feed."""
    deletion = DeletionEvent.model_validate(
        event(subject, f"event_{subject.removeprefix('user_')}")
    )
    await IdentityLifecycle(worker_sessions(session), PROVIDER).reconcile(
        AsyncMock(return_value=[deletion])
    )


async def _lent(client, session) -> Lent:
    """`_lineage` stored and backfilled; the changed version's benchmark goes to
    STRANGER and READER, who also holds the runs' benchmark, not OUTSIDER; all exact."""
    jobs, first, successor = await _lineage(session)
    member = await session.scalar(
        sa.select(CustomBenchmarkTask.benchmark_id).where(
            CustomBenchmarkTask.task_id == successor.task_id
        )
    )
    assert member is not None
    reader = await _sign_in(session, READER)
    outsider = await _sign_in(session, OUTSIDER)
    await session.execute(
        sa.update(User).where(User.user_id == STRANGER).values(email=STRANGER_EMAIL)
    )
    await _answer_asks(session)
    # The migration's backfill; no case calls this after the writer it checks.
    await store_viewer_keys(session)
    for benchmark_id, email in (
        (member, STRANGER_EMAIL),
        (member, _email(READER)),
        (first.benchmark_id, _email(READER)),
    ):
        await _grant(client, benchmark_id, email)
    scene = Lent(jobs, first, successor, member, reader, outsider)
    assert scene.changed in await _rows(session, STRANGER)
    assert scene.changed in await _rows(session, reader)
    assert scene.changed not in await _rows(session, outsider)
    await _assert_every_account_matches(session)
    return scene


async def test_dropping_a_lent_task_from_its_benchmark_keeps_every_account_exact(
    client, session, users
) -> None:
    """A member drop takes the lent run from both grantees and moves no other key."""
    scene = await _lent(client, session)
    dropped = [scene.successor.task_id]
    await set_member_order(session, CONTRIBUTOR, scene.member, [], dropped)
    await _answer_asks(session)
    assert scene.changed not in await _rule(session, scene.reader)
    await _assert_every_account_matches(session)


async def test_a_task_in_two_benchmarks_stays_lent_through_the_one_still_holding_it(
    client, session, users
) -> None:
    """Owned appends, a drop from one benchmark and a replace each move only the
    grantees of the benchmark that changed."""
    scene = await _lent(client, session)
    other, others = await _rounds_benchmark(session, 1)
    await _created(session, other)
    await _grant(client, other.benchmark_id, _email(READER))
    reference = [(scene.successor.task_id, scene.successor.digest)]
    await append_owned_tasks(session, CONTRIBUTOR, other.benchmark_id, reference)
    await _answer_asks(session)
    await _assert_every_account_matches(session)

    dropped = [scene.successor.task_id]
    await set_member_order(session, CONTRIBUTOR, scene.member, [], dropped)
    await _answer_asks(session)
    assert scene.changed not in await _rule(session, STRANGER)
    assert scene.changed in await _rule(session, scene.reader)
    await _assert_every_account_matches(session)

    replacement = [(task.task_id, task.digest) for task in others]
    await replace_owned_tasks(session, CONTRIBUTOR, other.benchmark_id, replacement)
    await _answer_asks(session)
    assert scene.changed not in await _rule(session, scene.reader)
    await _assert_every_account_matches(session)


async def test_publishing_unpublishing_and_archiving_keep_every_account_exact(
    client, session, users
) -> None:
    """A publication moves every account's benchmark keys and the lent runs' pairs;
    an archive moves only that benchmark's."""
    scene = await _lent(client, session)
    for benchmark_id in (scene.first.benchmark_id, scene.member):
        await set_published(session, ADMIN, benchmark_id, published=True)
        await _answer_asks(session)
        assert f"bench:{benchmark_id}" in await _rule(session, scene.outsider)
        await _assert_every_account_matches(session)
    for benchmark_id in (scene.member, scene.first.benchmark_id):
        await set_published(session, ADMIN, benchmark_id, published=False)
        await _answer_asks(session)
        assert f"bench:{benchmark_id}" not in await _rule(session, scene.outsider)
        await _assert_every_account_matches(session)
    await archive_custom_benchmark(session, CONTRIBUTOR, scene.member)
    await _answer_asks(session)
    await _assert_every_account_matches(session)


async def _delete(client, benchmark_id: UUID) -> str:
    """Preview and confirm the owner's delete; returns the outcome."""
    path = f"/custom-benchmarks/{benchmark_id}/delete"
    preview = await client.post(f"{path}/preview", headers=as_user(OWNER))
    assert preview.status_code == 200, preview.text
    done = await client.post(
        path,
        json={"preview_token": preview.json()["preview_token"]},
        headers=as_user(OWNER),
    )
    assert done.status_code == 200, done.text
    return done.json()["outcome"]


async def test_hard_deleting_either_benchmark_of_a_lent_run_keeps_every_account_exact(
    client, session, users, monkeypatch
) -> None:
    """Deleting the member's benchmark takes the lent run from its grantees; deleting
    the runs' benchmark then takes its keys and its purged runs' pairs."""

    async def nothing(*args) -> int:
        """Report no objects removed, as the delete tests keep cleanup hermetic."""
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", nothing)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", nothing)
    scene = await _lent(client, session)
    assert await _delete(client, scene.member) == "deleted"
    await _answer_asks(session)
    assert scene.changed not in await _rule(session, scene.reader)
    assert f"cb:{scene.member}" not in await _rule(session, STRANGER)
    await _assert_every_account_matches(session)

    assert await _delete(client, scene.first.benchmark_id) == "deleted"
    await _answer_asks(session)
    assert f"bench:{scene.first.benchmark_id}" not in await _rule(session, scene.reader)
    await _assert_every_account_matches(session)


async def test_a_returned_forks_run_follows_its_parents_visibility(
    client, session, users
) -> None:
    """A run on a fork returned to its public parent is lent while the parent stays
    public, so the author making the parent private moves its pair for every account."""
    benchmark, (parent,) = await _rounds_benchmark(session, 1)
    # Imported as `harbor-dataset import` leaves it; no user route sets BENCHMARK.
    parent.visibility = TaskVisibility.BENCHMARK
    group = await _rounds_group(session, benchmark, [parent])
    parent_job, _ = await _rounds_trial(session, group, parent)
    fork = await _fork(session, parent, seed="oracle-returned")
    target, _ = await _rounds_trial(
        session, group, fork, retry_of=parent_job, member=False
    )
    await session.execute(
        sa.update(User).where(User.user_id == STRANGER).values(email=STRANGER_EMAIL)
    )
    await _answer_asks(session)
    await _grant(client, benchmark.benchmark_id, STRANGER_EMAIL)
    returned = await client.post(
        f"/forks/{fork.task_id}/return-runs", headers=as_user("dev-admin")
    )
    assert returned.status_code == 200, returned.text
    await _answer_asks(session)
    # The backfill, after the setup's own pass, so only the writer below is checked.
    await store_viewer_keys(session)
    live = f"live:{target.job_id}"
    assert live in await _rule(session, STRANGER)
    await _assert_every_account_matches(session)

    await set_visibility(session, parent, CONTRIBUTOR, TaskVisibility.PRIVATE)
    await _answer_asks(session)
    assert live not in await _rule(session, STRANGER)
    await _assert_every_account_matches(session)


async def test_repointing_a_lent_member_to_a_new_version_keeps_every_account_exact(
    client, session, users
) -> None:
    """A repoint takes the old version out of the benchmark, so its grantees lose the
    run that crossed it and keep every other key."""
    scene = await _lent(client, session)
    other, (fresh,) = await _rounds_benchmark(session, 1)
    await _created(session, other)
    await repoint_members(session, CONTRIBUTOR, scene.successor, fresh)
    await _answer_asks(session)
    members = sa.select(CustomBenchmarkTask.task_id).where(
        CustomBenchmarkTask.benchmark_id == scene.member
    )
    assert list(await session.scalars(members)) == [fresh.task_id]
    assert scene.changed not in await _rule(session, STRANGER)
    await _assert_every_account_matches(session)


async def test_appending_an_owners_fork_lends_the_run_on_it(
    client, session, users
) -> None:
    """Appending the owner's fork lends the run on it to that benchmark's grantee who
    also reads the run's group, and to no one else."""
    scene = await _lent(client, session)
    (fork,) = await _forks(session, OWNER, 1)
    group_id = await session.scalar(
        sa.select(RunGroupJob.group_id).where(
            RunGroupJob.job_id == scene.jobs["launched"].job_id
        )
    )
    group = await session.get(RunGroup, group_id)
    assert group is not None
    on_fork, _ = await _rounds_trial(
        session, group, fork, retry_of=scene.jobs["under changed version"], member=False
    )
    other, _tasks = await _rounds_benchmark(session, 1)
    await _grant(client, other.benchmark_id, _email(READER))
    await _answer_asks(session)
    # The backfill again, after the new run's pass, so only the append is checked.
    await store_viewer_keys(session)
    live = f"live:{on_fork.job_id}"
    assert live not in await _rule(session, scene.reader)
    await _assert_every_account_matches(session)

    await _appended(session, other, [fork])
    await _answer_asks(session)
    assert live in await _rule(session, scene.reader)
    assert live not in await _rule(session, STRANGER)
    await _assert_every_account_matches(session)


async def test_a_revoke_and_a_tombstone_in_either_order_leave_every_account_exact(
    client, session, users
) -> None:
    """A tombstoned account keeps no key whichever of its revoke and its tombstone
    comes first, and a later pair write gives it none back."""
    scene = await _lent(client, session)
    second = await _sign_in(session, SECOND)
    for benchmark_id in (scene.member, scene.first.benchmark_id):
        await _grant(client, benchmark_id, _email(SECOND))
    assert scene.changed in await _rows(session, second)
    shares = f"/custom-benchmarks/{scene.member}/shares"

    revoked = await client.delete(f"{shares}/{scene.reader}", headers=as_user(OWNER))
    assert revoked.status_code == 204, revoked.text
    assert scene.changed not in await _rule(session, scene.reader)
    await _assert_every_account_matches(session)
    await _tombstone(session, READER)
    assert await _rows(session, scene.reader) == set()

    await _tombstone(session, SECOND)
    assert await _rows(session, second) == set()
    revoked = await client.delete(f"{shares}/{second}", headers=as_user(OWNER))
    assert revoked.status_code == 204, revoked.text
    await _assert_every_account_matches(session)

    await set_published(session, ADMIN, scene.member, published=True)
    await _answer_asks(session)
    assert f"bench:{scene.member}" in await _rule(session, scene.outsider)
    assert await _rows(session, scene.reader) == await _rows(session, second) == set()
    await _assert_every_account_matches(session)


async def _live_extra(session) -> tuple[UUID, UUID]:
    """The audience corpus with its changed task listed, so the benchmark grantee
    reads that run only as a live share; its id and the corpus benchmark's."""
    jobs, benchmark, successor = await _corpus(session)
    successor.visibility = TaskVisibility.LISTED
    successor.state = ReviewState.ACCEPTED
    await session.flush()
    await _answer_asks(session)
    return jobs["changed version"].job_id, benchmark.benchmark_id


@asynccontextmanager
async def _statements(session) -> AsyncIterator[list[str]]:
    """Each statement the session's engine runs inside the block."""
    seen: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:
        """Keep one statement."""
        seen.append(statement)

    engine = (await session.connection()).engine.sync_engine
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)


async def test_both_run_readers_hand_on_a_live_extra_as_the_query_finds_it(
    session, users
) -> None:
    """The runs answer and the REST pages give the grantee's live share as its `live:`
    key and its id, the keys `viewer_run_keys` finds when it reads the set itself."""
    shared, _benchmark = await _live_extra(session)
    found = await viewer_run_keys(session, GRANTEE, include_filter_keys=False)
    assert f"live:{shared}" in found

    run_keys, _resources = await readable_run_lists(
        session, GRANTEE, [RunListSelection()]
    )
    viewer = await run_list_reads._viewer(session, GRANTEE)

    assert sorted(run_keys) == sorted(found)
    assert viewer.keys == [key for key in found if not key.startswith("live:")]
    live = [UUID(key.removeprefix("live:")) for key in found if key.startswith("live:")]
    assert shared in viewer.live
    assert sorted(viewer.live) == sorted(live)


@pytest.mark.parametrize(
    ("principal", "named", "count"),
    [
        (GRANTEE, False, 4),
        (GRANTEE, True, 5),
        (OPERATOR, False, 1),
        (OPERATOR, True, 2),
    ],
    ids=["reader", "reader-named", "operator", "operator-named"],
)
async def test_a_runs_answer_reads_the_live_shares_once(
    session, users, principal, named, count
) -> None:
    """A runs answer spends main's statements: the live-shared set is read once, by
    `viewer_run_grants`, and handed to `viewer_run_keys`."""
    _shared, benchmark = await _live_extra(session)
    lists = [RunListSelection(custom_benchmark_id=benchmark if named else None)]
    async with _statements(session) as seen:
        await readable_run_lists(session, principal, lists)
    assert len(seen) == count


@pytest.mark.parametrize(
    ("principal", "count"), [(GRANTEE, 3), (OPERATOR, 0)], ids=["reader", "operator"]
)
async def test_the_rest_viewer_reads_the_live_shares_once(
    session, users, principal, count
) -> None:
    """The REST pages find a reader's grants in main's statements, the live-shared set
    read once."""
    await _live_extra(session)
    async with _statements(session) as seen:
        await run_list_reads._viewer(session, principal)
    assert len(seen) == count


@pytest.mark.parametrize("include_filter_keys", [False, True], ids=["access", "all"])
@pytest.mark.parametrize("principal", [GRANTEE, OPERATOR], ids=["reader", "operator"])
async def test_a_handed_in_live_set_gives_the_keys_the_query_gives(
    session, users, principal, include_filter_keys
) -> None:
    """`viewer_run_keys` builds the same keys from a handed-in live-shared set as from
    the set it reads itself."""
    shared, _benchmark = await _live_extra(session)
    live, _preference_keys = await viewer_run_grants(session, principal)
    handed = await viewer_run_keys(
        session, principal, include_filter_keys=include_filter_keys, live=live
    )
    read = await viewer_run_keys(
        session, principal, include_filter_keys=include_filter_keys
    )
    assert handed == read
    assert (f"live:{shared}" in handed) is (principal is GRANTEE)
