"""Unit contracts for the shared member-fork worker projection."""

import importlib.util
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from ge_api.schemas import ForkOriginRead, TaskRead
from ge_api.services import member_fork_facts, task_reads
from ge_core.ports.identity import Principal, Role


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("viewer", "superseded", "latest_version", "runnable_version", "expected"),
    [
        ("owner", False, 7, 7, True),
        ("sharee", False, 7, 7, False),
        ("owner", True, 7, 7, False),
        ("owner", False, 7, 6, False),
        ("owner", False, None, None, False),
    ],
)
async def test_origin_ids_follow_only_the_viewers_visible_latest_version(
    viewer, superseded, latest_version, runnable_version, expected
) -> None:
    """Reuse the REST origin query and retain the exact version ids for key gates."""
    fork_id, origin_id, latest_id = uuid4(), uuid4(), uuid4()
    own = TaskRead.model_construct(
        task_id=fork_id,
        forked_from_digest="parent",
        contributor_id="owner",
        superseded_by_task_id=uuid4() if superseded else None,
    )
    latest_id = latest_id if latest_version is not None else None
    row = (fork_id, 2, latest_version, runnable_version, origin_id, latest_id)
    session = AsyncMock()
    session.execute.return_value = Mock(tuples=lambda: [row])
    ids = await task_reads.attach_fork_origin(
        session,
        Principal(user_id=viewer, role=Role.CONTRIBUTOR),
        [own],
        retain_ids=True,
    )
    assert own.fork_origin == ForkOriginRead(
        version=2, latest_version=latest_version, can_update=expected
    )
    assert ids == {fork_id: (origin_id, latest_id)}
    sql = str(session.execute.await_args.args[0])
    assert "latest_task_id" in sql and "origin_task_id" in sql
    assert "fork_origin.org" in sql and "fork_origin.name" in sql
    assert "fork_origin.version" in sql and "max(tasks.version)" in sql


@pytest.mark.asyncio
async def test_refresh_separates_viewers_and_prunes_unpinned_tasks(monkeypatch) -> None:
    """Lock pending facts first; explicit null never copies another viewer's origin."""
    task_id, gone, visible_origin, latest = uuid4(), uuid4(), uuid4(), uuid4()
    read = TaskRead.model_construct(task_id=task_id, forked_from_digest="parent")
    session = AsyncMock()
    session.scalars.side_effect = [
        Mock(all=lambda: [task_id, gone]),
        Mock(all=lambda: [object()]),
    ]
    viewers = Mock(
        all=lambda: [("owner", Role.CONTRIBUTOR), ("hidden", Role.CONTRIBUTOR)]
    )
    session.execute.side_effect = [viewers, None, None, None, None]
    monkeypatch.setattr(member_fork_facts.TaskRead, "model_validate", lambda _: read)

    async def source(_session, reads):
        """The shared lineage reader names the nearest publication."""
        reads[0].source_benchmark = "org/public"

    async def origin(_session, principal, reads, *, retain_ids):
        """One viewer may open the latest, the next cannot open the origin at all."""
        assert retain_ids is True
        if principal.user_id == "owner":
            reads[0].fork_origin = ForkOriginRead(
                version=1, latest_version=2, can_update=True
            )
            return {task_id: (visible_origin, latest)}
        return {}

    monkeypatch.setattr(member_fork_facts, "attach_source_benchmark", source)
    monkeypatch.setattr(member_fork_facts, "attach_fork_origin", origin)
    assert await member_fork_facts.refresh_member_fork_facts(session)
    lock, members = [call.args[0] for call in session.scalars.await_args_list]
    assert (
        "FOR UPDATE" in str(lock) and "ORDER BY" in str(lock) and "ready" in str(lock)
    )
    assert "canonical_dataset_tasks" in str(
        members
    ) and "custom_benchmark_tasks" in str(members)
    statements = session.execute.await_args_list
    assert "users.is_active" in str(statements[0].args[0])
    assert "DELETE FROM benchmark_member_fork_origins" in str(statements[1].args[0])
    stored = {row["viewer_id"]: row for row in statements[2].args[1]}
    assert stored["owner"] == {
        "task_id": task_id,
        "viewer_id": "owner",
        "origin_task_id": visible_origin,
        "latest_task_id": latest,
        "origin": {"version": 1, "latest_version": 2, "can_update": True},
    }
    assert stored["hidden"] == {
        "task_id": task_id,
        "viewer_id": "hidden",
        "origin_task_id": None,
        "latest_task_id": None,
        "origin": None,
    }
    assert statements[3].args[1] == [
        {"task_id": task_id, "source_benchmark": "org/public", "ready": True}
    ]
    assert "DELETE FROM benchmark_member_fork_facts" in str(statements[4].args[0])
    assert gone in next(iter(statements[4].args[0].compile().params.values()))


@pytest.mark.asyncio
async def test_empty_pending_projection_makes_no_other_reads() -> None:
    """An idle drain does not scan tasks or users and waits for the next ask."""
    session = AsyncMock()
    session.scalars.return_value = Mock(all=lambda: [])
    assert not await member_fork_facts.refresh_member_fork_facts(session)
    session.scalars.assert_awaited_once()
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_postcommit_replay_resolves_membership_that_landed_mid_write(
    monkeypatch,
) -> None:
    """A writer found no member; its durable seed makes the next drain converge."""
    from ge_api.services import behind_fork_state

    target, origin = uuid4(), uuid4()
    ask = SimpleNamespace(
        ask_id=42, source="tasks", rows=[{"task_id": str(origin), "digest": "old"}]
    )
    bench, replay, refresh = AsyncMock(), AsyncMock(), AsyncMock()
    bench.execute.return_value = Mock(scalars=lambda: Mock(all=lambda: []))
    replay.scalars.return_value = Mock(all=lambda: [ask])
    # The committed selector sees the membership that landed after the writer's read.
    replay.execute.side_effect = [
        Mock(scalars=lambda: Mock(all=lambda: [target])),
        None,
        None,
    ]
    committed: list[object] = []

    @asynccontextmanager
    async def transaction(session):
        """Commit each part before the next transaction can observe its pending rows."""
        yield
        committed.append(session)

    @asynccontextmanager
    async def factory():
        """Use separate sessions for benchmark flags, replay and pending refresh."""
        session = (bench, replay, refresh)[len(committed)]
        session.begin = Mock(return_value=transaction(session))
        yield session

    async def read_pending(stmt):
        """The fork is pending only after the replay transaction commits."""
        assert committed == [bench, replay]
        rows = [target] if "FOR UPDATE" in str(stmt) else [object()]
        return Mock(all=lambda: rows)

    refresh.scalars.side_effect = read_pending
    refresh.execute.side_effect = [
        Mock(all=lambda: [("viewer", Role.CONTRIBUTOR)]),
        None,
        None,
        None,
    ]
    read = TaskRead.model_construct(
        task_id=target, forked_from_digest="old", source_benchmark="org/public"
    )
    monkeypatch.setattr(member_fork_facts.TaskRead, "model_validate", lambda _: read)
    monkeypatch.setattr(member_fork_facts, "attach_source_benchmark", AsyncMock())
    monkeypatch.setattr(
        member_fork_facts, "attach_fork_origin", AsyncMock(return_value={})
    )

    assert await behind_fork_state.drain_behind_fork_asks(factory) == (True, False)
    resolve, invalidate, prune = replay.execute.await_args_list
    assert "jsonb_populate_recordset" in str(resolve.args[0])
    assert (
        resolve.args[1]["rows"]
        == '[{"task_id": "' + str(origin) + '", "digest": "old"}]'
    )
    assert "benchmark_member_fork_facts" in str(invalidate.args[0])
    assert target in invalidate.args[1]["targets"]
    assert "DELETE FROM benchmark_member_fork_changes" in str(prune.args[0])
    assert [42] in prune.args[0].compile().params.values()
    assert refresh.execute.await_args_list[-1].args[1] == [
        {"task_id": target, "source_benchmark": "org/public", "ready": True}
    ]
    assert committed == [bench, replay, refresh]


@pytest.mark.asyncio
async def test_compact_canonical_seeds_coalesce_and_replay_without_pairs() -> None:
    """Union distinct ids and digests, preserve noncanonical rows and served asks."""
    first, second, target = uuid4(), uuid4(), uuid4()
    asks = [
        SimpleNamespace(
            ask_id=1,
            source="canonical_dataset_tasks",
            rows=None,
            task_ids=[first],
            task_digests=["shared", "old"],
        ),
        SimpleNamespace(
            ask_id=2,
            source="canonical_dataset_tasks",
            rows=None,
            task_ids=[first, second],
            task_digests=["shared", "new"],
        ),
        SimpleNamespace(
            ask_id=3,
            source="users",
            rows=[{"user_id": "u"}],
            task_ids=None,
            task_digests=None,
        ),
    ]
    session = AsyncMock()
    session.scalars.return_value = Mock(all=lambda: asks)
    session.execute.side_effect = [
        Mock(scalars=lambda: Mock(all=lambda: [target])),
        Mock(scalars=lambda: Mock(all=lambda: [target])),
        None,
        None,
    ]
    assert await member_fork_facts.replay_member_fork_changes(session)
    canonical, users, invalidate, delete = session.execute.await_args_list
    assert canonical.args[1] == {
        "task_ids": sorted([first, second]),
        "task_digests": ["new", "old", "shared"],
    }
    assert users.args[1] == {"rows": '[{"user_id": "u"}]'}
    assert invalidate.args[1] == {"targets": [target]}
    assert [1, 2, 3] in delete.args[0].compile().params.values()


def test_schema_migration_freezes_invalidation_sql_and_never_backfills(
    monkeypatch,
) -> None:
    """The installed SQL equals the writer; upgrading performs only schema DDL."""
    from ge_api.db.tables import BenchmarkMemberForkFact, BenchmarkMemberForkOrigin
    from ge_api.services import member_fork_invalidation

    p = Path(__file__).parents[1] / "migrations/versions/20261205_member_fork_facts.py"
    spec = importlib.util.spec_from_file_location("member_fork_migration", p)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    # `test_member_access_keys_migration` pins the memberships' four statements.
    assert (
        migration.member_fork_sql() == member_fork_invalidation.member_fork_sql()[:-4]
    )
    assert (
        migration.drop_member_fork_sql()
        == member_fork_invalidation.drop_member_fork_sql()[:-4]
    )
    ops = Mock(f=lambda name: name)
    monkeypatch.setattr(migration, "op", ops)
    migration.upgrade()
    assert [call.args[0] for call in ops.create_table.call_args_list] == [
        "benchmark_member_fork_facts",
        "benchmark_member_fork_origins",
        "benchmark_member_fork_changes",
    ]
    assert all(
        call.args[0].startswith(("CREATE FUNCTION", "CREATE TRIGGER"))
        for call in ops.execute.call_args_list
    )
    assert not BenchmarkMemberForkFact.__table__.foreign_keys
    assert not BenchmarkMemberForkOrigin.__table__.foreign_keys
    origin_check = next(
        c
        for c in BenchmarkMemberForkOrigin.__table__.constraints
        if c.name == "ck_benchmark_member_fork_origins_origin_keys_match"
    )
    assert "origin_task_id IS NOT NULL" in str(origin_check.sqltext)
    assert "latest_task_id IS NULL" in str(origin_check.sqltext)
    ops.reset_mock()
    migration.downgrade()
    assert [call.args[0] for call in ops.drop_table.call_args_list] == [
        "benchmark_member_fork_changes",
        "benchmark_member_fork_origins",
        "benchmark_member_fork_facts",
    ]
