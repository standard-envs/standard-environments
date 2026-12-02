"""A creator keeps totals rows only for families holding their private trial, where
their pool differs from the community's, reading the community's elsewhere (STA-254)."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from run_group_summary_support import _migration
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import asyncpg

from ge_api.services import leaderboard_totals
from ge_api.services.dataset_leaderboard import creator_private_families

FAMILY = ("org", "a")
SIBLING = ("org", "sibling")
#: The revision that keeps only creators' private families.
SPARSE_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations/versions/20261202_leaderboard_totals_sparse_creators.py"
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


async def test_stored_families_lists_each_owners_family_keys():
    """Each owner's stored family keys come from one distinct read of their rows."""
    dataset = uuid4()
    mine = ("dataset", dataset, "u1")
    rows = [(*mine, "org/a"), (*mine, "org/sibling")]
    session = SimpleNamespace(execute=AsyncMock(return_value=rows))

    assert await leaderboard_totals.stored_families(session, [mine]) == {
        mine: {"org/a", "org/sibling"}
    }
    sql = _sql(session.execute.await_args.args[0])
    assert sql.startswith("SELECT DISTINCT leaderboard_task_totals.owner_kind")
    assert (
        "(leaderboard_task_totals.owner_kind, leaderboard_task_totals.owner_id, "
        "leaderboard_task_totals.creator) IN (SELECT unnest(ARRAY['dataset']) AS "
        f"unnest_1, unnest(ARRAY['{dataset}']) AS unnest_2, unnest(ARRAY['u1'])"
    ) in sql
    session = SimpleNamespace(execute=AsyncMock())
    assert await leaderboard_totals.stored_families(session, []) == {}
    session.execute.assert_not_awaited()


async def test_a_drain_drops_creator_rows_only_in_each_datasets_asked_families(
    monkeypatch,
):
    """The creator rows dropped are each dataset's asked families, never another
    dataset's, and only a family the dataset asked is stored for its creator."""
    first, second = sorted([uuid4(), uuid4()])
    mine, theirs = ("dataset", first, "u1"), ("dataset", second, "u1")
    private = AsyncMock(return_value={mine: {FAMILY, SIBLING}, theirs: {FAMILY}})
    monkeypatch.setattr(leaderboard_totals, "private_families", private)
    stored = AsyncMock()
    monkeypatch.setattr(leaderboard_totals, "store_owner_totals", stored)
    session = SimpleNamespace(execute=AsyncMock())

    await leaderboard_totals._store_creators(
        session, [mine, theirs], {first: {FAMILY}, second: {SIBLING}}
    )

    private.assert_awaited_once_with(session, [mine, theirs], {FAMILY, SIBLING})
    sql = _sql(session.execute.await_args.args[0])
    assert sql.startswith("DELETE FROM leaderboard_task_totals")
    assert "leaderboard_task_totals.creator != ''" in sql
    assert (
        "(leaderboard_task_totals.owner_id, leaderboard_task_totals.task_key) IN "
        f"(SELECT unnest(ARRAY['{first}', '{second}']) AS unnest_1, "
        "unnest(ARRAY['org/a', 'org/sibling'])"
    ) in sql
    assert [call.args[1:] for call in stored.await_args_list] == [(mine, {FAMILY})]


def _binds(statement) -> int:
    """How many parameters asyncpg binds for *statement*, its IN lists expanded."""
    compiled = statement.compile(
        dialect=asyncpg.dialect(), compile_kwargs={"render_postcompile": True}
    )
    return len(compiled.params)


async def _statements(call, *args) -> list:
    """The statements *call* sends over a session that finds nothing."""
    session = SimpleNamespace(execute=AsyncMock(return_value=[]))
    await call(session, *args)
    return [each.args[0] for each in session.execute.await_args_list]


async def test_a_lists_size_never_changes_how_many_parameters_it_binds(monkeypatch):
    """Creators, families, owners and (dataset, family) pairs each bind one array per
    column, so a pass over many stays under asyncpg's 32767-parameter limit."""
    monkeypatch.setattr(
        leaderboard_totals, "private_families", AsyncMock(return_value={})
    )

    async def counts(n: int) -> list[int]:
        """The bind counts of each statement over *n* entries."""
        ids = [uuid4() for _ in range(n)]
        owners = [("dataset", dataset, f"u{i}") for i, dataset in enumerate(ids)]
        families = {("org", f"f{i}") for i in range(n)}
        private = creator_private_families([o[1:] for o in owners], families)
        stored = await _statements(leaderboard_totals.stored_families, owners)
        dropped = await _statements(
            leaderboard_totals._store_creators,
            owners,
            {dataset: families for dataset in ids},
        )
        return [_binds(statement) for statement in (private, *stored, *dropped)]

    assert await counts(1) == await counts(40)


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
