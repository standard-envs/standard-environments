"""A creator keeps totals rows only for families holding their private trial, where
their pool differs from the community's, reading the community's elsewhere (STA-254)."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import sqlalchemy as sa
from run_group_summary_support import _migration
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import asyncpg

from ge_api.db.tables import LeaderboardTotalsCreator
from ge_api.services import leaderboard_totals
from ge_api.services.dataset_leaderboard import creator_private_families

FAMILY = ("org", "a")
SIBLING = ("org", "sibling")
#: The revision that keeps only creators' private families.
SPARSE_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations/versions/20261202_leaderboard_totals_sparse_creators.py"
)
#: The revision that adds the creator private-family state table (STA-326).
CREATOR_STATE_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations/versions/20261204_leaderboard_totals_creators.py"
)


def _sql(statement) -> str:
    """*statement*'s Postgres SQL with its values inlined."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


def test_a_creators_private_families_are_their_own_eligible_hidden_trials():
    """A family is private to a creator on a dataset when an eligible, unpurged member
    trial of a run they launched there is not public; *families* narrows it."""
    dataset = uuid4()
    sql = _sql(creator_private_families([(dataset, "u1")], {FAMILY}))
    for fragment in (
        "SELECT DISTINCT run_groups.dataset_id, run_groups.submitted_by",
        "(run_groups.dataset_id, run_groups.submitted_by) IN (SELECT "
        f"unnest(ARRAY['{dataset}']) AS unnest_1, unnest(ARRAY['u1'])",
        "ON group_job_membership.job_id = trial_outcomes.root_agent_job_id",
        "ON canonical_dataset_tasks.dataset_id = run_groups.dataset_id",
        "WHERE trial_outcomes.eligible AND job_submissions.purged_at IS NULL AND "
        "job_submissions.kind = 'harbor_run'",
        "NOT (EXISTS (SELECT * \nFROM tasks \nWHERE tasks.task_id = trials.task_id AND "
        "trials.owner_only IS false",
        "(pinned_task.org, pinned_task.name) IN (SELECT unnest(ARRAY['org']) AS "
        "unnest_3, unnest(ARRAY['a'])",
    ):
        assert fragment in sql, fragment
    whole = _sql(creator_private_families([(dataset, "u1")], None))
    assert "(pinned_task.org, pinned_task.name) IN" not in whole


async def test_private_families_group_by_creator_and_ask_nothing_when_empty():
    """Each creator's private families come back under their owner from one read; no
    creators or no families asks nothing."""
    dataset, other = uuid4(), uuid4()
    rows = [(dataset, "u1", *FAMILY), (dataset, "u1", *SIBLING), (other, "u2", *FAMILY)]
    session = SimpleNamespace(execute=AsyncMock(return_value=rows))
    owners = [("dataset", dataset, "u1"), ("dataset", other, "u2")]

    found = await leaderboard_totals.private_families(session, owners, {FAMILY})

    assert found == {
        ("dataset", dataset, "u1"): {FAMILY, SIBLING},
        ("dataset", other, "u2"): {FAMILY},
    }
    session.execute.assert_awaited_once()
    session = SimpleNamespace(execute=AsyncMock())
    assert await leaderboard_totals.private_families(session, [], None) == {}
    assert await leaderboard_totals.private_families(session, owners, set()) == {}
    session.execute.assert_not_awaited()


async def test_a_drain_drops_creator_rows_only_in_each_datasets_asked_families(
    monkeypatch,
):
    """The creator rows dropped are each dataset's asked families, never another
    dataset's, only a family the dataset asked is stored, and state rows refresh."""
    first, second = sorted([uuid4(), uuid4()])
    mine, theirs = ("dataset", first, "u1"), ("dataset", second, "u1")
    monkeypatch.setattr(
        leaderboard_totals,
        "stored_creators",
        AsyncMock(return_value={mine, theirs}),
    )
    private = AsyncMock(return_value={mine: {FAMILY, SIBLING}, theirs: {FAMILY}})
    monkeypatch.setattr(leaderboard_totals, "private_families", private)
    stored = AsyncMock()
    monkeypatch.setattr(leaderboard_totals, "store_owner_totals", stored)
    session = SimpleNamespace(execute=AsyncMock())

    await leaderboard_totals._store_creators(
        session, [mine, theirs], {first: {FAMILY}, second: {SIBLING}}
    )

    private.assert_awaited_once_with(session, [mine, theirs], {FAMILY, SIBLING})
    sql = _sql(session.execute.await_args_list[0].args[0])
    assert sql.startswith("DELETE FROM leaderboard_task_totals")
    assert "leaderboard_task_totals.creator != ''" in sql
    assert (
        "(leaderboard_task_totals.owner_id, leaderboard_task_totals.task_key) IN "
        f"(SELECT unnest(ARRAY['{first}', '{second}']) AS unnest_1, "
        "unnest(ARRAY['org/a', 'org/sibling'])"
    ) in sql
    assert [call.args[1:] for call in stored.await_args_list] == [(mine, {FAMILY})]
    upsert = _sql(session.execute.await_args_list[1].args[0])
    assert "INSERT INTO leaderboard_totals_creators" in upsert
    assert "ON CONFLICT (dataset_id, creator) DO UPDATE" in upsert


async def test_a_drain_syncs_an_unstored_creator_whole_and_records_their_state(
    monkeypatch,
):
    """An unstored creator in a drain has all prior rows deleted and every private
    family rewritten (never skipped if a key existed), then gets a state row."""
    dataset = uuid4()
    unstored = ("dataset", dataset, "u1")
    monkeypatch.setattr(
        leaderboard_totals, "stored_creators", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(
        leaderboard_totals,
        "private_families",
        AsyncMock(return_value={unstored: {FAMILY, SIBLING}}),
    )
    stored = AsyncMock()
    monkeypatch.setattr(leaderboard_totals, "store_owner_totals", stored)
    session = SimpleNamespace(execute=AsyncMock())

    await leaderboard_totals._store_creators(session, [unstored], {dataset: {FAMILY}})

    assert [call.args[1:] for call in stored.await_args_list] == [
        (unstored, {FAMILY, SIBLING})
    ]
    dropped = _sql(session.execute.await_args_list[0].args[0])
    assert dropped.startswith("DELETE FROM leaderboard_task_totals")
    assert (
        "(leaderboard_task_totals.owner_id, leaderboard_task_totals.creator) IN "
        f"(SELECT unnest(ARRAY['{dataset}']) AS unnest_1, unnest(ARRAY['u1'])"
    ) in dropped
    marked = " ".join(_sql(session.execute.await_args_list[1].args[0]).split())
    version = leaderboard_totals.CREATOR_WRITER_VERSION
    assert (
        "INSERT INTO leaderboard_totals_creators (dataset_id, creator, writer_version) "
        f"SELECT creator_state.dataset_id, creator_state.creator, {version} " in marked
    )
    assert f"ARRAY['{dataset}']" in marked and "ARRAY['u1']" in marked
    assert (
        "ON CONFLICT (dataset_id, creator) DO UPDATE SET "
        "writer_version = excluded.writer_version" in marked
    )


async def test_a_drain_handles_mixed_kept_and_unstored_creators_on_the_same_dataset(
    monkeypatch,
):
    """On one dataset with a synced and an unstored creator, the synced creator rewrites
    only asked families while the unstored creator replaces all private rows."""
    dataset = uuid4()
    kept = ("dataset", dataset, "u1")
    unstored = ("dataset", dataset, "u2")
    monkeypatch.setattr(
        leaderboard_totals, "stored_creators", AsyncMock(return_value={kept})
    )
    private = AsyncMock(side_effect=[{kept: {FAMILY}}, {unstored: {FAMILY, SIBLING}}])
    monkeypatch.setattr(leaderboard_totals, "private_families", private)
    stored = AsyncMock()
    monkeypatch.setattr(leaderboard_totals, "store_owner_totals", stored)
    session = SimpleNamespace(execute=AsyncMock())

    await leaderboard_totals._store_creators(
        session, [kept, unstored], {dataset: {FAMILY}}
    )

    assert private.await_args_list[0].args[1:] == ([kept], {FAMILY})
    assert private.await_args_list[1].args[1:] == ([unstored],)
    assert [call.args[1:] for call in stored.await_args_list] == [
        (kept, {FAMILY}),
        (unstored, {FAMILY, SIBLING}),
    ]
    # Kept creator's state is refreshed and unstored creator's old rows are cleared +
    # state row upserted, without wiping `kept`'s untouched sibling rows.
    unstored_drop = _sql(session.execute.await_args_list[2].args[0])
    assert unstored_drop.startswith("DELETE FROM leaderboard_task_totals")
    assert "ARRAY['u2']" in unstored_drop and "'u1'" not in unstored_drop
    for idx, who in ((1, "u1"), (3, "u2")):
        marked = _sql(session.execute.await_args_list[idx].args[0])
        assert "INSERT INTO leaderboard_totals_creators" in marked
        assert f"ARRAY['{who}']" in marked


async def test_stored_creators_reads_one_pk_row_or_batches_and_checks_queue():
    """One creator uses a PK lookup, many use `in_arrays`, both require the current
    writer version, and `require_drained` adds the `score_refresh_queue` guard."""
    first, second = sorted([uuid4(), uuid4()])
    one = ("dataset", first, "u1")
    two = ("dataset", second, "u2")
    session = SimpleNamespace(execute=AsyncMock(return_value=[(first, "u1")]))

    assert await leaderboard_totals.stored_creators(session, [one]) == {one}
    single = _sql(session.execute.await_args.args[0])
    assert f"leaderboard_totals_creators.dataset_id = '{first}'" in single
    assert "leaderboard_totals_creators.creator = 'u1'" in single
    version = leaderboard_totals.CREATOR_WRITER_VERSION
    assert f"leaderboard_totals_creators.writer_version >= {version}" in single
    assert "score_refresh_queue" not in single

    session = SimpleNamespace(execute=AsyncMock(return_value=[(first, "u1")]))
    assert await leaderboard_totals.stored_creators(
        session, [one, two], require_drained=True
    ) == {one}
    batched = " ".join(_sql(session.execute.await_args.args[0]).split())
    assert (
        "(leaderboard_totals_creators.dataset_id, "
        "leaderboard_totals_creators.creator) IN" in batched
    )
    assert "AND NOT ((EXISTS (SELECT 1 FROM score_refresh_queue" in batched
    assert ") OR (EXISTS (SELECT 1 FROM score_refresh_queue" in batched
    assert (
        "canonical_dataset_tasks.dataset_id = leaderboard_totals_creators.dataset_id"
        in batched
    )
    assert "task_run_returns.fork_task_id = queued_fork_task.task_id" in batched
    assert "failed_at" not in batched

    empty = SimpleNamespace(execute=AsyncMock())
    assert await leaderboard_totals.stored_creators(empty, []) == set()
    empty.execute.assert_not_awaited()


def _binds(statement) -> int:
    """How many parameters asyncpg binds for *statement*, its IN lists expanded."""
    compiled = statement.compile(
        dialect=asyncpg.dialect(), compile_kwargs={"render_postcompile": True}
    )
    return len(compiled.params)


async def _statements(call, *args, **kwargs) -> list:
    """The statements *call* sends over a session that finds nothing."""
    session = SimpleNamespace(execute=AsyncMock(return_value=[]))
    await call(session, *args, **kwargs)
    return [each.args[0] for each in session.execute.await_args_list]


async def test_a_lists_size_never_changes_how_many_parameters_it_binds(monkeypatch):
    """Creators, families, owners, state reads/writes and (dataset, family) pairs each
    bind one array per column, staying under asyncpg's 32767-parameter limit."""
    monkeypatch.setattr(
        leaderboard_totals, "private_families", AsyncMock(return_value={})
    )

    async def counts(n: int) -> list[int]:
        """The bind counts of each statement over *n* entries."""
        ids = [uuid4() for _ in range(n)]
        owners = [("dataset", dataset, f"u{i}") for i, dataset in enumerate(ids)]
        families = {("org", f"f{i}") for i in range(n)}
        private = creator_private_families([o[1:] for o in owners], families)
        state_read = await _statements(
            leaderboard_totals.stored_creators, owners, require_drained=True
        )
        state_write = await _statements(
            leaderboard_totals._mark_creators_stored, owners
        )
        monkeypatch.setattr(
            leaderboard_totals, "stored_creators", AsyncMock(return_value=set(owners))
        )
        dropped = await _statements(
            leaderboard_totals._store_creators,
            owners,
            {dataset: families for dataset in ids},
        )
        monkeypatch.undo()
        monkeypatch.setattr(
            leaderboard_totals, "private_families", AsyncMock(return_value={})
        )
        return [
            _binds(statement)
            for statement in (private, *state_read, *state_write, *dropped)
        ]

    assert await counts(2) == await counts(40)


async def test_the_migration_drops_every_creator_row_and_keeps_the_communitys(
    monkeypatch,
):
    """Upgrading deletes the creator rows alone, for the start pass to store their
    private families; downgrading deletes them again, for the older pass to refill."""
    migration = _migration(SPARSE_MIGRATION)
    execute = Mock()
    monkeypatch.setattr(migration.op, "execute", execute)

    for step in (migration.upgrade, migration.downgrade):
        execute.reset_mock()
        step()
        execute.assert_called_once_with(
            "DELETE FROM leaderboard_task_totals WHERE creator <> ''"
        )


def test_creator_state_migration_creates_and_drops_the_table(monkeypatch):
    """Upgrading creates `leaderboard_totals_creators` matching the model with no FKs
    plus rollout-safe invalidation triggers; downgrading drops triggers and table."""
    migration = _migration(CREATOR_STATE_MIGRATION)
    create = Mock()
    drop = Mock()
    execute = Mock()
    monkeypatch.setattr(migration.op, "create_table", create)
    monkeypatch.setattr(migration.op, "drop_table", drop)
    monkeypatch.setattr(migration.op, "execute", execute)
    monkeypatch.setattr(migration.op, "f", lambda name: name)

    migration.upgrade()
    table_name, *items = create.call_args.args
    assert table_name == LeaderboardTotalsCreator.__tablename__
    table = sa.Table(table_name, sa.MetaData(), *items)
    model_cols = LeaderboardTotalsCreator.__table__.c
    assert set(table.c.keys()) == set(model_cols.keys())
    assert isinstance(table.c.writer_version.type, sa.SmallInteger)
    assert table.c.writer_version.nullable is False
    assert (
        table.c.writer_version.server_default.arg
        == model_cols["writer_version"].server_default.arg
        == "1"
    )
    assert isinstance(table.c.updated_at.type, sa.DateTime)
    assert table.c.updated_at.type.timezone is True
    assert table.c.updated_at.nullable is False
    assert table.c.updated_at.server_default is not None
    assert (
        _sql(table.c.updated_at.server_default.arg)
        == _sql(model_cols["updated_at"].server_default.arg)
        == "now()"
    )
    assert [c.name for c in table.primary_key.columns] == ["dataset_id", "creator"]
    assert not table.foreign_keys
    upgrade_sql = " ".join(
        " ".join(call.args[0].split()) for call in execute.call_args_list
    )
    for fragment in (
        "CREATE TRIGGER trg_leaderboard_groups_drop_creator_state"
        " AFTER DELETE ON leaderboard_groups FOR EACH ROW"
        " WHEN (OLD.dataset_id IS NOT NULL AND OLD.kind = 'custom'"
        " AND OLD.created_by IS NOT NULL)"
        " EXECUTE FUNCTION drop_gone_creator_totals_state();",
        "CREATE TRIGGER trg_leaderboard_model_settings_drop_creator_state"
        " AFTER DELETE ON leaderboard_model_settings FOR EACH ROW"
        " WHEN (OLD.dataset_id IS NOT NULL AND OLD.kind = 'custom'"
        " AND OLD.created_by IS NOT NULL)"
        " EXECUTE FUNCTION drop_gone_creator_totals_state();",
        "IF NOT EXISTS ( SELECT 1 FROM leaderboard_groups"
        " WHERE dataset_id = OLD.dataset_id AND kind = 'custom'"
        " AND created_by = OLD.created_by )"
        " AND NOT EXISTS ( SELECT 1 FROM leaderboard_model_settings"
        " WHERE dataset_id = OLD.dataset_id AND kind = 'custom'"
        " AND created_by = OLD.created_by ) THEN"
        " DELETE FROM leaderboard_totals_creators"
        " WHERE dataset_id = OLD.dataset_id AND creator = OLD.created_by;",
        "DELETE FROM leaderboard_totals_creators AS c USING ("
        " SELECT DISTINCT owner_id, creator FROM deleted"
        " WHERE owner_kind = 'dataset' AND creator <> '' ) AS gone"
        " WHERE c.dataset_id = gone.owner_id AND c.creator = gone.creator;",
        "CREATE TRIGGER trg_leaderboard_task_totals_drop_creator_state"
        " AFTER DELETE ON leaderboard_task_totals"
        " REFERENCING OLD TABLE AS deleted FOR EACH STATEMENT"
        " EXECUTE FUNCTION drop_deleted_creator_totals_state();",
    ):
        assert fragment in upgrade_sql, fragment

    execute.reset_mock()
    migration.downgrade()
    downgrade_sql = "\n".join(call.args[0] for call in execute.call_args_list)
    for fragment in (
        "DROP TRIGGER IF EXISTS trg_leaderboard_task_totals_drop_creator_state",
        "DROP FUNCTION IF EXISTS drop_deleted_creator_totals_state()",
        "DROP TRIGGER IF EXISTS trg_leaderboard_model_settings_drop_creator_state",
        "DROP TRIGGER IF EXISTS trg_leaderboard_groups_drop_creator_state",
        "DROP FUNCTION IF EXISTS drop_gone_creator_totals_state()",
    ):
        assert fragment in downgrade_sql, fragment
    drop.assert_called_once_with(LeaderboardTotalsCreator.__tablename__)
