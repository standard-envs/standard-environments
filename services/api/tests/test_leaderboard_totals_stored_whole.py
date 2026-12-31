"""Who a dataset's creators are, and how owners and creators' private families with no
totals are stored: the start pass, a creator's first save, the dataset rebuild."""

import logging
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from selected_reads_support import passes
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    CustomBenchmark,
    JobSubmission,
    RunGroup,
    Trial,
    TrialOutcome,
)
from ge_api.services import (
    analyze_rebuild,
    analyze_stats,
    dataset_groups,
    leaderboard_groups,
    leaderboard_model_groups,
    leaderboard_model_refresh,
    leaderboard_totals,
    live_changes,
    pass_timing,
)
from ge_api.services.benchmark_access import shared_group
from ge_api.services.dataset_leaderboard import (
    _scoped_stored_trials,
    community_scope,
    public_team_score,
    unbuilt_boards_showing,
)
from ge_api.services.evaluation_config_lineage import team_job
from ge_api.services.leaderboard_groups import private_group_scope
from ge_api.services.task_access import public_benchmark
from ge_api.services.visibility import public_task_trial_clause
from ge_core.ports.identity import Principal, Role

#: A benchmark owner as the drain names it, and as its totals rows key it.
OWNER = ("benchmark", uuid4())
STORED = (*OWNER, "")
FAMILY = ("org", "a")
SIBLING = ("org", "sibling")


async def test_a_datasets_creators_get_their_own_pools():
    """A dataset's custom groups and setups add one owner per creator, sorted; a
    benchmark adds none and asks nothing."""
    dataset, other = sorted([uuid4(), uuid4()])
    rows = [[(dataset, "u2"), (dataset, "u1")], [(dataset, "u1"), (other, "u3")]]
    session = SimpleNamespace(execute=AsyncMock(side_effect=rows))
    owners = [("dataset", dataset), ("dataset", other), OWNER]

    found = await leaderboard_totals.with_creators(session, owners)
    tables = ("leaderboard_groups", "leaderboard_model_settings")
    for call, table in zip(session.execute.await_args_list, tables, strict=True):
        assert _filters(_sql(call.args[0]), table) == {
            f"{table}.dataset_id IN ('{dataset}', '{other}')",
            f"{table}.kind = 'custom'",
            f"{table}.created_by IS NOT NULL",
        }
    assert found == sorted(
        [
            STORED,
            ("dataset", dataset, ""),
            ("dataset", dataset, "u1"),
            ("dataset", dataset, "u2"),
            ("dataset", other, ""),
            ("dataset", other, "u3"),
        ]
    )
    session = SimpleNamespace(execute=AsyncMock())
    assert await leaderboard_totals.with_creators(session, [OWNER]) == [STORED]
    session.execute.assert_not_called()


def _sessions(owners: set, stored: set, fail: tuple | None = None):
    """A session factory over a store holding *stored*; board owners are *owners*, and
    storing *fail* raises; returns the factory and the (locked, stored) logs."""
    log: dict[str, list] = {"locked": [], "stored": []}

    @asynccontextmanager
    async def begin():
        """No transaction."""
        yield

    @asynccontextmanager
    async def sessions():
        """One stub session."""
        yield SimpleNamespace(
            scalars=AsyncMock(return_value=[owner_id for _, owner_id in owners]),
            begin=begin,
        )

    async def stored_owners(session, wanted):
        """Those of *wanted* already stored."""
        return set(wanted) & stored

    async def store(session, owner, family):
        """Record a whole-owner store that finds attempts, or fail for *fail*."""
        assert family is None
        if owner == fail:
            raise RuntimeError("boom")
        log["stored"].append(owner)
        stored.add(owner)
        return True

    async def lock(session, owner_ids):
        """Record the lock."""
        log["locked"].extend(owner_ids)

    return sessions, log, stored_owners, store, lock


async def test_the_start_pass_stores_each_unstored_owner_whole(monkeypatch, caplog):
    """Each board owner with no totals is stored whole under its owner lock; one
    already stored is skipped, and one that fails fails the pass after the rest."""
    first, second, third = sorted([uuid4(), uuid4(), uuid4()])
    owners = {("benchmark", first), ("benchmark", second), ("benchmark", third)}
    sessions, log, stored_owners, store, lock = _sessions(
        owners, {("benchmark", second, "")}, fail=("benchmark", first, "")
    )
    monkeypatch.setattr(
        leaderboard_totals,
        "BOARD_OWNERS",
        [_kind("benchmark", {})],
    )
    monkeypatch.setattr(leaderboard_totals, "stored_owners", stored_owners)
    monkeypatch.setattr(leaderboard_totals, "store_owner_totals", store)
    monkeypatch.setattr(leaderboard_totals, "lock_owners", lock)

    with (
        caplog.at_level(logging.WARNING, logger=leaderboard_totals.logger.name),
        pytest.raises(RuntimeError, match="boom"),
    ):
        await leaderboard_totals.backfill_task_totals(sessions)
    assert log == {"locked": [first, third], "stored": [("benchmark", third, "")]}
    assert (
        f"leaderboard totals backfill failed kind=benchmark owner={first} creator= "
        "type=RuntimeError error=boom"
    ) in caplog.messages


async def test_the_start_pass_skips_an_owner_a_drain_stored_first(monkeypatch):
    """An owner stored by a drain between the pass's listing and its lock is not
    stored again: the re-check under the lock sees its rows."""
    owner = uuid4()
    sessions, log, stored_owners, store, lock = _sessions({("benchmark", owner)}, set())
    listed = AsyncMock(side_effect=[set(), {("benchmark", owner, "")}])
    monkeypatch.setattr(
        leaderboard_totals,
        "BOARD_OWNERS",
        [_kind("benchmark", {})],
    )
    monkeypatch.setattr(leaderboard_totals, "stored_owners", listed)
    monkeypatch.setattr(leaderboard_totals, "store_owner_totals", store)
    monkeypatch.setattr(leaderboard_totals, "lock_owners", lock)

    assert await leaderboard_totals.backfill_task_totals(sessions) == 0
    assert log == {"locked": [owner], "stored": []}


def _kind(kind: str, asked: dict) -> SimpleNamespace:
    """One kind of board owner whose boards and attempts are tables named for it; its
    attempts check records the owners it was asked about in *asked*."""
    boards, attempts = (
        sa.table(f"{kind}_{name}", sa.column("owner_id"))
        for name in ("boards", "attempts")
    )

    def attempted(ids) -> sa.Select[Any]:
        """The kind's owners with an attempt."""
        asked[kind] = set(ids)
        return sa.select(attempts.c.owner_id)

    return SimpleNamespace(
        kind=kind, tables=[boards.c], owner_column="owner_id", attempted=attempted
    )


async def test_the_start_pass_leaves_an_owner_with_nothing_to_store(
    monkeypatch, caplog
):
    """Only an owner with an attempt, or with rows of an older version, is locked and
    stored; one with neither is left, so a second start in a row stores nothing."""
    graded, older, empty, bare = (uuid4() for _ in range(4))
    held = {
        "benchmark_boards": [bare],
        "benchmark_attempts": [],
        "dataset_boards": [graded, older, empty],
        "dataset_attempts": [graded],
        "leaderboard_task_totals": [older],
    }
    asked: dict[str, set] = {}
    stored: set[tuple] = set()
    locked: list = []
    older_rows: list[str] = []

    async def scalars(statement):
        """The owners in each table *statement* reads."""
        arms = getattr(statement, "selects", [statement])
        names = [arm.get_final_froms()[0].name for arm in arms]
        older_rows.extend(
            _sql(arm)
            for arm, name in zip(arms, names, strict=True)
            if name == "leaderboard_task_totals"
        )
        return [owner_id for name in names for owner_id in held[name]]

    @asynccontextmanager
    async def begin():
        """No transaction."""
        yield

    @asynccontextmanager
    async def sessions():
        """One stub session."""
        yield SimpleNamespace(scalars=scalars, begin=begin)

    async def store(session, owner, families):
        """Replace the owner's older rows with its attempts, if it has any."""
        held["leaderboard_task_totals"] = []
        if owner[1] in held["dataset_attempts"]:
            stored.add(owner)
        return owner in stored

    monkeypatch.setattr(
        leaderboard_totals,
        "BOARD_OWNERS",
        [_kind("benchmark", asked), _kind("dataset", asked)],
    )
    monkeypatch.setattr(
        leaderboard_totals,
        "with_creators",
        AsyncMock(side_effect=lambda session, held: sorted((*o, "") for o in held)),
    )
    monkeypatch.setattr(
        leaderboard_totals, "stored_creators", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(
        leaderboard_totals,
        "stored_owners",
        AsyncMock(side_effect=lambda session, wanted: set(wanted) & stored),
    )
    monkeypatch.setattr(leaderboard_totals, "store_owner_totals", store)
    monkeypatch.setattr(
        leaderboard_totals,
        "lock_owners",
        AsyncMock(side_effect=lambda session, ids: locked.extend(ids)),
    )

    with caplog.at_level(logging.INFO, logger=leaderboard_totals.logger.name):
        assert await leaderboard_totals.backfill_task_totals(sessions) == 1
        assert sorted(locked) == sorted([graded, older])
        assert asked == {"benchmark": {bare}, "dataset": {graded, older, empty}}
        # A creator's rows are their own: they say nothing of the dataset's own scope.
        for sql in older_rows:
            assert "leaderboard_task_totals.creator = ''" in sql
        assert len(older_rows) == 2
        locked.clear()
        assert await leaderboard_totals.backfill_task_totals(sessions) == 0
        assert locked == []
        # Its first attempt makes it an owner to store at the next start.
        held["dataset_attempts"].append(empty)
        assert await leaderboard_totals.backfill_task_totals(sessions) == 1
        assert locked == [empty]
    counts = [re.search(r"owners=\d+ stored=\d+", line) for line in caplog.messages]
    assert [found[0] for found in counts if found] == [
        "owners=2 stored=1",
        "owners=0 stored=0",
        "owners=1 stored=1",
    ]


def _line(statement: Any) -> str:
    """*statement*'s SQL on one line, its run group and unnamed task aliases alike."""
    sql = re.sub(r"\s+", " ", _sql(statement)).replace("scored_group", "run_groups")
    return re.sub(r"\btasks_\d+", "tasks_n", sql)


def _alone(table: Any, clause: Any) -> str:
    """*clause* as a statement reading *table* states it."""
    one = sa.select(sa.literal(1)).select_from(table)
    return _line(one.where(clause)).split(" WHERE ", 1)[1]


#: What every read of an owner's attempts keeps.
KEPT = [
    "trial_outcomes.eligible",
    "job_submissions.kind = 'harbor_run'",
    "job_submissions.purged_at IS NULL",
]


def _dataset_kept() -> list[str]:
    """The full public admission clause must precede dataset round numbering."""
    proof = _alone(Trial, public_team_score())
    job_check = _alone(Trial, ~team_job(Trial.job_id))
    assert "harbor_job_config ? 'start_sh'" in job_check
    assert "job_team_seats.job_id" in job_check
    assert proof.startswith(
        f"{job_check} AND "
        "trials.evaluation_config['agent_options']['seats'] IS NULL AND "
    )
    assert proof.endswith(
        " OR (trials.evaluation_config['judge']['team_public'] ="
        " to_jsonb(true)) IS true"
    )
    return [*KEPT, f"({proof})"]


def _asks_only(sql: str, conditions: list[str]) -> None:
    """Check that *sql*'s own WHERE, outside any bracket, is *conditions* joined by AND,
    in any order."""
    where = next(
        sql[mark.end() :]
        for mark in re.finditer(" WHERE ", sql)
        if sql.count("(", 0, mark.start()) == sql.count(")", 0, mark.start())
    )
    for condition in conditions:
        assert condition in where, condition
        where = where.replace(condition, "", 1)
    assert where.split() == ["AND"] * (len(conditions) - 1)


@pytest.mark.parametrize(
    "visibility,closed,submitter,owner_only,shared,expected",
    [
        ("private", None, "other", True, False, False),
        ("private", None, "owner", True, False, True),
        ("private", None, "other", False, False, True),
        ("public", None, "owner", True, False, False),
        ("public", None, "other", False, False, False),
        ("public", None, "other", False, True, True),
        ("public", "archived_at", "other", True, False, False),
        ("public", "deletion_started_at", "owner", True, False, True),
    ],
)
def test_backfill_respects_owner_only_groups(
    monkeypatch, visibility, closed, submitter, owner_only, shared, expected
):
    """A hidden owner-only run cannot keep an empty benchmark in the start pass."""
    benchmark = CustomBenchmark(
        benchmark_id=uuid4(), owner_id="owner", visibility=visibility
    )
    if visibility == "public":
        benchmark.published_at = datetime(2026, 12, 23, tzinfo=UTC)
    if closed:
        setattr(benchmark, closed, datetime(2026, 12, 24, tzinfo=UTC))
    group = RunGroup(
        custom_benchmark_id=benchmark.benchmark_id,
        submitted_by=submitter,
        owner_only=owner_only,
    )
    # The evaluator cannot run the sharing subqueries. The full SQL is checked below.
    monkeypatch.setattr(
        leaderboard_groups, "shared_group", Mock(return_value=sa.literal(shared))
    )
    statement = leaderboard_groups.attempted_benchmarks([benchmark.benchmark_id])
    job = JobSubmission(job_id=uuid4(), kind="harbor_run")
    attempt = TrialOutcome(
        job_id=job.job_id, root_agent_job_id=job.job_id, eligible=True
    )
    assert passes((benchmark, group, job, attempt), statement) is expected


def test_an_attempt_the_backfill_looks_for_is_one_the_full_read_counts():
    """Each kind's check asks only what the owner's full read asks as well, so it never
    leaves an owner that read would store; a published benchmark's runs are shared."""
    owner_id = uuid4()
    attempted = {board.kind: board.attempted for board in analyze_stats.BOARD_OWNERS}
    principal = Principal(user_id="u1", email="u1@x.test", role=Role.CONTRIBUTOR)
    scopes = {
        "dataset": community_scope(owner_id),
        "benchmark": private_group_scope(owner_id, "u1", principal),
    }
    assert attempted.keys() == scopes.keys()
    public = _alone(Trial, public_task_trial_clause())
    shared = _alone(RunGroup, shared_group(None, RunGroup))
    live = _alone(CustomBenchmark, public_benchmark())
    allowed = (
        "(run_groups.owner_only IS false OR "
        "run_groups.submitted_by = custom_benchmarks.owner_id)"
    )
    asked = {
        "dataset": [
            f"({public})",
            *_dataset_kept(),
            f"canonical_dataset_tasks.dataset_id = ANY (ARRAY['{owner_id}'])",
        ],
        "benchmark": [f"(NOT ({live}) AND {allowed} OR {shared})", *KEPT],
    }
    counted = {
        "dataset": [*_dataset_kept(), public],
        "benchmark": [*KEPT, live, shared],
    }
    for kind, scope in scopes.items():
        check = _line(attempted[kind]([owner_id]))
        _asks_only(check, asked[kind])
        full = _line(_scoped_stored_trials(scope, Trial.trial_id))
        for condition in counted[kind]:
            assert condition in full, condition
    # A run's attempt is found by the job its lineage began in, as a retry or a regrade
    # keeps it, and is purged with the job that made it.
    for join in (
        "trial_outcomes.root_agent_job_id = group_job_membership.job_id",
        "job_submissions.job_id = trial_outcomes.job_id",
    ):
        assert f" ON {join} " in check, join


def test_a_page_not_built_is_woken_for_the_attempts_it_counts():
    """A contributor's or configuration's change finds the datasets with no built rounds
    by the same attempts as the backfill's check, and by nothing else."""
    conditions = [
        f"({_alone(Trial, public_task_trial_clause())})",
        *_dataset_kept(),
        "(trial_outcomes.contributor_user_id = ANY (ARRAY['u1'])"
        " OR trials.evaluation_config_digest = ANY (ARRAY['c1']))",
        "NOT (EXISTS (SELECT * FROM stored_dataset_rounds"
        " WHERE stored_dataset_rounds.dataset_id = canonical_dataset_tasks.dataset_id"
        " AND stored_dataset_rounds.stored_at IS NOT NULL))",
    ]
    _asks_only(_line(unbuilt_boards_showing(["u1"], ["c1"])), conditions)


def _sql(statement) -> str:
    """*statement*'s Postgres SQL with its values inlined."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


def _filters(sql: str, table: str) -> set[str]:
    """The AND-ed conditions of the WHERE that follows *table* in *sql*."""
    held = re.search(
        rf"FROM {table}\s+WHERE (.+?)(?: FOR KEY SHARE\) AS anon_\d+)?"
        rf"(?:\) \+ .*|\) AS anon_\d+)?\s*$",
        sql,
        re.M,
    )
    assert held, sql
    return {part.strip() for part in held.group(1).split(" AND ")}


async def test_a_creators_first_custom_group_or_setup_unstores_them(monkeypatch):
    """A creator's only custom group or setup on a dataset, counted FOR KEY SHARE to
    wait out a delete in flight elsewhere, drops their totals; a second leaves them."""
    dataset = uuid4()
    order: list[str] = []
    lock = AsyncMock(side_effect=lambda *args: order.append("lock"))
    monkeypatch.setattr(leaderboard_totals, "lock_owners", lock)
    first = SimpleNamespace(
        scalar=AsyncMock(return_value=1),
        execute=AsyncMock(side_effect=lambda *args: order.append("delete")),
    )

    await leaderboard_totals.unstore_new_creator(first, dataset, "u1")

    counted = _sql(first.scalar.await_args.args[0])
    for table in ("leaderboard_groups", "leaderboard_model_settings"):
        assert re.search(rf"FROM {table}\s+WHERE .*? FOR KEY SHARE\)", counted), counted
        assert _filters(counted, table) == {
            f"{table}.dataset_id = '{dataset}'",
            f"{table}.kind = 'custom'",
            f"{table}.created_by = 'u1'",
        }
    lock.assert_awaited_once_with(first, [dataset])
    assert order == ["lock", "delete", "delete"]
    assert _filters(
        _sql(first.execute.await_args_list[0].args[0]), "leaderboard_task_totals"
    ) == {
        "leaderboard_task_totals.owner_kind = 'dataset'",
        f"leaderboard_task_totals.owner_id = '{dataset}'",
        "leaderboard_task_totals.creator = 'u1'",
    }
    assert _filters(
        _sql(first.execute.await_args_list[1].args[0]), "leaderboard_totals_creators"
    ) == {
        f"leaderboard_totals_creators.dataset_id = '{dataset}'",
        "leaderboard_totals_creators.creator = 'u1'",
    }

    second = SimpleNamespace(scalar=AsyncMock(return_value=2), execute=AsyncMock())
    lock.reset_mock()
    await leaderboard_totals.unstore_new_creator(second, dataset, "u1")
    lock.assert_not_awaited()
    second.execute.assert_not_awaited()


def _private_store(fail: tuple | None = None) -> tuple:
    """A stub store where storing *fail* raises; returns its sessions, store, lock,
    and their recorded log."""
    log: dict[str, list] = {"locked": [], "stored": [], "deleted": []}

    @asynccontextmanager
    async def begin():
        """No transaction."""
        yield

    async def execute(statement):
        """Record a statement's SQL."""
        log["deleted"].append(_sql(statement))

    @asynccontextmanager
    async def sessions():
        """One stub session that records what it runs."""
        yield SimpleNamespace(begin=begin, execute=execute)

    async def store(session, owner, families):
        """Record a store of *families* (None for whole) that finds attempts, or fail
        for *fail*."""
        if owner == fail:
            raise RuntimeError("boom")
        log["stored"].append((owner, families))
        return True

    async def lock(session, owner_ids):
        """Record the lock."""
        log["locked"].extend(owner_ids)

    return sessions, store, lock, log


async def test_a_board_rebuild_syncs_each_creator_to_their_private_families(
    monkeypatch, caplog
):
    """The rebuild's totals step skips creators with a state row, stores each unstored
    creator's private families, drops stale rows, and marks them stored under lock."""
    dataset = uuid4()
    broken, new, kept, quiet, left = (
        ("dataset", dataset, user) for user in ("u1", "u2", "u3", "u4", "u5")
    )
    table = {broken: {FAMILY}, new: {FAMILY, SIBLING}, kept: {FAMILY}}
    sessions, store, lock, log = _private_store(fail=broken)
    synced = {kept}
    creators = AsyncMock(return_value=[broken, new, kept, quiet, left])
    private = AsyncMock(
        side_effect=lambda session, owners, families=None: {
            owner: table[owner] for owner in owners if owner in table
        }
    )

    async def read_synced(session, wanted, **_):
        """Those of *wanted* with a creator state row."""
        return set(wanted) & synced

    async def mark_synced(session, owners):
        """Record state-row upserts for *owners*."""
        synced.update(owners)

    monkeypatch.setattr(leaderboard_totals, "with_creators", creators)
    monkeypatch.setattr(leaderboard_totals, "stored_creators", read_synced)
    monkeypatch.setattr(leaderboard_totals, "_mark_creators_stored", mark_synced)
    monkeypatch.setattr(leaderboard_totals, "private_families", private)
    monkeypatch.setattr(leaderboard_totals, "store_owner_totals", store)
    monkeypatch.setattr(leaderboard_totals, "lock_owners", lock)

    with (
        caplog.at_level(logging.WARNING, logger=leaderboard_totals.logger.name),
        pytest.raises(RuntimeError, match="boom"),
    ):
        await leaderboard_totals.store_new_creators(sessions, dataset)

    # No board owner is named, so the dataset's community pool is not stored here.
    assert creators.await_args.args[1:] == ([], [dataset])
    # Already-synced `kept` is skipped; each unstored creator replaces its rows whole
    # and `quiet` (no private trial) still gets marked.
    assert log["locked"] == [dataset] * 4
    assert log["stored"] == [(new, {FAMILY, SIBLING})]
    assert synced == {kept, new, quiet, left}
    assert len(log["deleted"]) == 4
    assert any(
        "DELETE FROM leaderboard_task_totals" in sql and "ARRAY['u5']" in sql
        for sql in log["deleted"]
    )
    assert (
        f"leaderboard totals rebuild failed kind=dataset owner={dataset} creator=u1 "
        "type=RuntimeError error=boom"
    ) in caplog.messages


async def test_the_start_pass_stores_creators_unstored_private_families(monkeypatch):
    """The start pass stores a rowless own pool whole, replaces unstored creators'
    private rows, skips synced creators without scanning trials, and re-checks lock."""
    dataset = uuid4()
    community, mine, raced, already = (
        ("dataset", dataset, ""),
        ("dataset", dataset, "u1"),
        ("dataset", dataset, "u2"),
        ("dataset", dataset, "u3"),
    )
    sessions_priv, store, lock, log = _private_store()
    private = AsyncMock(
        side_effect=lambda session, owners, families=None: {
            owner: {FAMILY, SIBLING} for owner in owners if owner == mine
        }
    )
    synced = AsyncMock(side_effect=[{already}, set(), {raced}])
    marked = AsyncMock()
    monkeypatch.setattr(
        leaderboard_totals,
        "BOARD_OWNERS",
        [_kind("dataset", {})],
    )
    monkeypatch.setattr(
        leaderboard_totals,
        "with_creators",
        AsyncMock(return_value=[community, mine, raced, already]),
    )
    monkeypatch.setattr(
        leaderboard_totals, "stored_owners", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(leaderboard_totals, "stored_creators", synced)
    monkeypatch.setattr(leaderboard_totals, "_mark_creators_stored", marked)
    monkeypatch.setattr(leaderboard_totals, "private_families", private)
    monkeypatch.setattr(leaderboard_totals, "store_owner_totals", store)
    monkeypatch.setattr(leaderboard_totals, "lock_owners", lock)

    @asynccontextmanager
    async def sessions():
        """Stub session supporting both scalar listing and delete execution."""
        async with sessions_priv() as s:
            s.scalars = AsyncMock(return_value=[dataset])
            yield s

    assert await leaderboard_totals.backfill_task_totals(sessions) == 2
    assert [call.args[1] for call in private.await_args_list] == [[mine]]
    assert [call.args[1] for call in marked.await_args_list] == [[mine]]
    assert log["locked"] == [dataset] * 3
    assert log["stored"] == [(community, None), (mine, {FAMILY, SIBLING})]


def _dataset_rebuild(monkeypatch) -> tuple[Any, AsyncMock]:
    """A published dataset whose other rebuild steps pass; returns the session factory
    and the stubbed totals step."""

    @asynccontextmanager
    async def sessions():
        """One stub session that finds the publication."""
        yield SimpleNamespace(begin=sessions, get=AsyncMock(return_value=object()))

    monkeypatch.setattr(
        analyze_stats, "_sync_dataset_groups", AsyncMock(return_value=True)
    )
    passed = AsyncMock(return_value=analyze_rebuild.RebuildPass())
    for step in ("_rebuild_rounds_header", "_rebuild_marked"):
        monkeypatch.setattr(analyze_stats, step, passed)
    monkeypatch.setattr(analyze_stats, "rebuild_model_group_settings", passed)
    totals = AsyncMock()
    monkeypatch.setattr(leaderboard_totals, "store_new_creators", totals)
    return sessions, totals


async def test_a_dataset_rebuild_stores_its_new_creators(monkeypatch, caplog):
    """Each dataset rebuild runs the totals step, and a failed step fails the pass, so
    the workflow reruns it, with the step named in the log."""
    dataset = uuid4()
    sessions, totals = _dataset_rebuild(monkeypatch)

    assert (
        await analyze_stats.rebuild_dataset(sessions, dataset)
        == analyze_rebuild.RebuildPass()
    )
    totals.assert_awaited_once_with(sessions, dataset)

    totals.side_effect = RuntimeError("boom")
    with caplog.at_level(logging.WARNING, logger=analyze_stats.logger.name):
        done = await analyze_stats.rebuild_dataset(sessions, dataset)
    assert done == analyze_rebuild.RebuildPass(failed=True)
    assert (
        f"analyze board rebuild failed kind=dataset owner={dataset} step=totals "
        "type=RuntimeError error=boom"
    ) in caplog.messages


async def test_a_dataset_rebuild_stores_totals_before_building_its_boards(
    monkeypatch,
):
    """The totals step ends before the header, group boards and setups start, so the
    boards this pass builds read a new creator's private rows."""
    sessions, totals = _dataset_rebuild(monkeypatch)
    order: list[str] = []

    def stepped(name: str) -> AsyncMock:
        """A passing step that records *name* when it runs."""
        done = analyze_rebuild.RebuildPass()
        return AsyncMock(side_effect=lambda *args, **kwargs: order.append(name) or done)

    for step in ("_rebuild_rounds_header", "_rebuild_marked"):
        monkeypatch.setattr(analyze_stats, step, stepped(step))
    monkeypatch.setattr(
        analyze_stats, "rebuild_model_group_settings", stepped("setups")
    )
    totals.side_effect = lambda *args: order.append("totals")

    await analyze_stats.rebuild_dataset(sessions, uuid4())

    assert order == ["totals", "_rebuild_rounds_header", "_rebuild_marked", "setups"]


async def test_a_dataset_rebuilds_totals_step_is_timed_as_totals(monkeypatch, caplog):
    """The second the totals step spends lands in the pass line's `totals_ms`, never
    in `other_ms`, so a slow creator store shows where it is."""
    now = [0.0]
    monkeypatch.setattr(pass_timing, "time", SimpleNamespace(monotonic=lambda: now[0]))
    sessions, totals = _dataset_rebuild(monkeypatch)
    totals.side_effect = lambda *args: now.__setitem__(0, now[0] + 1)
    dataset = uuid4()

    caplog.clear()
    with pass_timing.timed_pass("dataset", dataset):
        await analyze_stats.rebuild_dataset(sessions, dataset)

    [line] = [
        m for m in caplog.messages if m.startswith("analyze rebuild kind=dataset")
    ]
    shown = dict(part.split("=") for part in line.split()[2:])
    assert [shown["totals_ms"], shown["other_ms"]] == ["1000", "0"]


def _unstore(monkeypatch, order: list[str]) -> AsyncMock:
    """Stub the save's creator unstore, recording it in *order*."""
    unstore = AsyncMock(side_effect=lambda *args: order.append("unstore"))
    monkeypatch.setattr(leaderboard_totals, "unstore_new_creator", unstore)
    return unstore


@pytest.mark.parametrize("kind", ["custom", "public"])
async def test_a_saved_custom_group_unstores_its_creator(monkeypatch, kind):
    """A new custom group asks its creator unstored once its row is flushed, so their
    count includes it; a public group asks nothing."""
    dataset, order = uuid4(), []
    for name in ("lock_dataset_groups", "_notify_definition", "_members"):
        monkeypatch.setattr(dataset_groups, name, AsyncMock())
    current = SimpleNamespace(groups=[], tasks=[])
    monkeypatch.setattr(
        dataset_groups, "read_dataset_groups", AsyncMock(return_value=current)
    )
    for name in ("_validate", "stored_definition", "_read"):
        monkeypatch.setattr(dataset_groups, name, Mock(return_value={}))
    unstore = _unstore(monkeypatch, order)
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[0, None]),
        add=Mock(),
        flush=AsyncMock(side_effect=lambda: order.append("flush")),
    )
    body = SimpleNamespace(kind=kind, group=SimpleNamespace(group_id=uuid4()))
    principal = Principal(user_id="u1", role=Role.ADMIN)

    await dataset_groups.create_dataset_group(session, dataset, principal, body)

    if kind == "custom":
        unstore.assert_awaited_once_with(session, dataset, "u1")
        assert order == ["flush", "unstore"]
    else:
        unstore.assert_not_awaited()


@pytest.mark.parametrize(
    ("kind", "benchmark", "asked"),
    [("custom", None, True), ("public", None, False), ("custom", object(), False)],
)
async def test_a_new_custom_dataset_setup_unstores_its_creator(
    monkeypatch, kind, benchmark, asked
):
    """A dataset's new custom setup asks its creator unstored after its row is flushed
    and before its setup is marked; a public or benchmark setup asks nothing."""
    owner_id, order = uuid4(), []
    monkeypatch.setattr(leaderboard_model_groups, "_version", Mock(return_value="v"))
    monkeypatch.setattr(
        leaderboard_model_groups, "validate_model_settings", Mock(return_value={})
    )
    monkeypatch.setattr(live_changes, "notify_comparison_definition", AsyncMock())
    monkeypatch.setattr(
        leaderboard_model_refresh,
        "mark_setups",
        AsyncMock(side_effect=lambda *args: order.append("mark")),
    )
    monkeypatch.setattr(analyze_rebuild, "request_rebuilds", Mock())
    unstore = _unstore(monkeypatch, order)
    session = SimpleNamespace(
        add=Mock(),
        flush=AsyncMock(side_effect=lambda: order.append("flush")),
        scalars=AsyncMock(return_value=[]),
    )
    owner = leaderboard_model_groups.ModelGroupOwner(
        owner_id, Principal(user_id="u1", role=Role.ADMIN), benchmark, kind
    )
    context = leaderboard_model_groups.ModelGroupContext(owner, Mock(), [], None, [])

    await leaderboard_model_groups.write_model_settings(
        session, context, SimpleNamespace(version="v", groups=[])
    )

    if asked:
        unstore.assert_awaited_once_with(session, owner_id, "u1")
        assert order.index("flush") < order.index("unstore") < order.index("mark")
    else:
        unstore.assert_not_awaited()
