"""The score drain keeps leaderboard totals per owner, pool, configuration and task
(STA-125), and they read back as the evidence they were stored from (STA-136)."""

import asyncio
import contextlib
import logging
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB

from ge_api.db.tables import LeaderboardTaskTotals
from ge_api.services import (
    analyze_rebuild,
    analyze_stats,
    benchmark_deletion,
    benchmark_reader_totals,
    campaign_cells,
    completed_rounds,
    leaderboard_totals,
    score_projection,
)
from ge_api.services.dataset_leaderboard import community_scope
from ge_api.services.leaderboard_groups import group_evidence, private_group_scope
from ge_core.ports.identity import Principal, Role

BENCHMARK = uuid4()
#: An owner as the drain names it, and as its totals rows key it.
OWNER = ("benchmark", BENCHMARK)
STORED = (*OWNER, "")
FAMILY = ("org", "a")
#: A second family of the same owner.
SIBLING = ("org", "sibling")
#: A benchmark that holds only SIBLING, beside OWNER holding only FAMILY.
SIBLING_OWNER = ("benchmark", uuid4())
POOLS = (str(uuid4()), str(uuid4()))
START = datetime(2026, 11, 1, tzinfo=UTC)
#: A round document's fields (`round_identity_sql`), as a stored trial carries them.
CONFIG: dict[str, Any] = {
    "model_provider": "p",
    "model_name": "m",
    "model_quantization": None,
    "harness": "claude-code",
    "harness_version": "1.0.0",
    "reasoning_effort": "high",
    "agent_options": {},
}
#: `keyed_evidence`'s columns a reader reads, with their types.
COLUMNS: dict[str, Any] = {
    "trial_id": sa.Uuid,
    "root_trial_id": sa.Uuid,
    "config_digest": sa.Text,
    "config": JSONB,
    "judge": JSONB,
    "round_pool": sa.Text,
    "task_id": sa.Uuid,
    "ran_task_id": sa.Uuid,
    "reward": sa.Float,
    "solved": sa.Boolean,
    "task_digest": sa.Text,
    "job_id": sa.Uuid,
    "task_name": sa.Text,
    "task_org": sa.Text,
    "family_name": sa.Text,
    "executed_version": sa.Integer,
    "order_started_at": sa.DateTime(timezone=True),
    "root_agent_job_id": sa.Uuid,
    "root_finished_at": sa.DateTime(timezone=True),
    "task_key": sa.Text,
}
SLOTS = {"org/a": uuid4(), "org/b": uuid4()}


def _attempt(minute: int, reward: float, **given) -> dict:
    """One eligible attempt in sample position *minute*, its own run root unless
    `root` names another attempt to share it (a retry or a regrade)."""
    trial = UUID(int=minute)
    root = given.pop("root", None)
    slot = given.pop("slot", "org/a")
    row = {
        "trial_id": trial,
        "root_trial_id": root["root_trial_id"] if root else trial,
        "config_digest": "d1",
        "config": CONFIG,
        "judge": {"backend": "claude", "model": f"judge-{minute}", "effort": "high"},
        "round_pool": POOLS[0],
        "task_id": SLOTS[slot],
        "ran_task_id": SLOTS[slot],
        "reward": reward,
        "solved": reward == 1,
        "task_digest": f"sha-{slot}",
        "job_id": uuid4(),
        "task_name": slot.split("/")[1],
        "task_org": "org",
        "family_name": slot.split("/")[1],
        "executed_version": 1,
        "order_started_at": START + timedelta(minutes=minute),
        "root_agent_job_id": uuid4(),
        "root_finished_at": START + timedelta(minutes=minute, seconds=30),
        "task_key": slot,
        **given,
    }
    if root:
        for key in ("order_started_at", "root_agent_job_id", "root_finished_at"):
            row[key] = root[key]
    return row


def _evidence(rows: list[dict]) -> sa.CTE:
    """*rows* as a `keyed_evidence` CTE ranked as `numbered_stored_trials` ranks them
    (trial id sorts a root's attempts, which it leaves unsorted); empty for no rows."""
    values = sa.values(
        *(sa.column(name, kind) for name, kind in COLUMNS.items()), name="rows"
    ).data([tuple(row[name] for name in COLUMNS) for row in rows or [_attempt(0, 0)]])
    order = (
        values.c.order_started_at,
        values.c.root_agent_job_id,
        values.c.root_finished_at,
        values.c.root_trial_id,
        values.c.trial_id,
    )
    return (
        sa.select(
            values, sa.func.row_number().over(order_by=order).label("sample_rank")
        )
        .where(sa.true() if rows else sa.false())
        .cte("evidence")
    )


def _rows() -> list[dict]:
    """Two pools, two digests, two families (one a fork filling the other's slot), a
    retry and a regrade sharing a root's order, and uneven coverage."""
    first = _attempt(1, 1.0)
    regraded = _attempt(2, 0.0)
    return [
        first,
        _attempt(3, 0.5, root=first),
        regraded,
        _attempt(4, 1.0, root=regraded, config_digest="d2"),
        _attempt(5, 0.0, slot="org/b"),
        _attempt(6, 1.0, slot="org/b", round_pool=POOLS[1]),
        _attempt(7, 1.0, task_org="fork", family_name="a", ran_task_id=uuid4()),
        _attempt(8, 0.25, executed_version=2, task_digest="sha-a2"),
    ]


def test_a_fold_returns_every_live_evidence_column_a_reader_reads():
    """Each `group_evidence` column a reader may read comes back from a fold, and the
    columns readers add (`task_key` by `classify_executions`) stay theirs."""
    live = {column.name for column in group_evidence(community_scope(uuid4())).c}
    totals = leaderboard_totals.totals_select(_evidence(_rows()), STORED).cte("totals")
    folded = leaderboard_totals.stored_evidence(totals)

    assert live - leaderboard_totals.UNREAD_EVIDENCE <= set(folded.c.keys())
    assert "task_key" not in folded.c


def test_each_stored_array_folds_back_into_the_column_it_was_written_from():
    """Each array is written from one evidence column in sample order and unnested back
    into it, and an attempt's judge is read at its 0-based position in `judges`."""
    # Review finding (#3118, swapping two same-typed `ATTEMPTS` entries folds the wrong
    # value back) does not hold: the write and the fold both read `ATTEMPTS`, so a swap
    # round-trips; only the stored column names would be mislabeled, and nothing reads
    # them except through `stored_evidence`.
    dialect = postgresql.dialect()
    totals = leaderboard_totals.totals_select(_evidence(_rows()), STORED)
    written = str(totals.compile(dialect=dialect))
    fold = leaderboard_totals.stored_evidence(LeaderboardTaskTotals.__table__)
    folded = str(
        sa.select(fold).compile(dialect=dialect, compile_kwargs={"literal_binds": True})
    )
    aggregates = re.findall(
        r"(?:array|jsonb)_agg\(totals_root_ranked_samples\.(\w+) ORDER BY (\S+)\)"
        r" AS (\w+)",
        written,
    )
    unnest = re.search(r"unnest\((.*?)\) WITH ORDINALITY AS attempt\((.*?)\)", folded)
    assert unnest is not None
    stored = [argument.split(".")[-1] for argument in unnest.group(1).split(", ")]
    names = unnest.group(2).split(", ")
    table = LeaderboardTaskTotals.__table__.c
    arrays = {column.name for column in table if isinstance(column.type, sa.ARRAY)}

    assert {column for _, _, column in aggregates} == arrays | {"judges"}
    assert {order for _, order, _ in aggregates} == {
        "totals_root_ranked_samples.sample_rank"
    }
    assert dict(zip(stored, names, strict=False)) == {
        column: source for source, _, column in aggregates if column != "judges"
    }
    assert names[len(stored) :] == ["position"]
    assert "judges -> CAST(attempt.position AS INTEGER) - 1 AS judge" in folded


def test_a_root_is_kept_once_per_slot_family():
    """A returned fork's trial fills its own and its parent's slot (`run_family`), so a
    whole read keeps its root in each family, as a family-narrowed rewrite does."""
    sql = str(
        leaderboard_totals.totals_select(_evidence(_rows()), STORED).compile(
            dialect=postgresql.dialect()
        )
    )
    kept = re.search(
        r"totals_root_ranked_samples AS\s*\(.*?PARTITION BY (.*?) ORDER", sql, re.S
    )

    assert kept is not None
    # Review finding (STA-255 pre-push, an off-topic edit that splits SQL text) does
    # not hold: STA-255 item 2 asks for it, and the fold test above splits compiled SQL
    # lists on ", " too, as SQLAlchemy joins them.
    assert set(kept.group(1).split(", ")) == {
        f"totals_samples.{key}"
        for key in ("round_pool", "config_digest", "task_key", "root_trial_id")
    }


def test_the_counts_come_from_the_grouping_that_lists_the_attempts():
    """Attempts and successes count each root's first sample beside the arrays: joining
    two groupings reran one of them for each row of the other (2026-12-24)."""
    totals = leaderboard_totals.totals_select(_evidence(_rows()), STORED)
    compiled = totals.compile(dialect=postgresql.dialect())
    sql = str(compiled)
    first = r"totals_root_ranked_samples\.root_rank = %\((\w+)\)s"
    solved = r"totals_root_ranked_samples\.solved IS true"
    attempts = re.search(rf"count\(\*\) FILTER \(WHERE {first}\) AS attempts", sql)
    successes = re.search(
        rf"count\(\*\) FILTER \(WHERE {first} AND {solved}\) AS successes", sql
    )

    assert attempts is not None and successes is not None
    assert compiled.params[attempts.group(1)] == 1
    assert compiled.params[successes.group(1)] == 1
    assert " JOIN " not in sql
    assert sql.count("GROUP BY") == 1


async def _stored_check() -> tuple[list[str], int]:
    """The owner key `stored_owners` groups by and the least writer version it takes."""
    session = SimpleNamespace(execute=AsyncMock(return_value=[]))
    await leaderboard_totals.stored_owners(session, [STORED])
    compiled = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    check = re.search(
        r"GROUP BY (.*?)\s+HAVING min\(leaderboard_task_totals\.writer_version\) >= "
        r"%\((\w+)\)s",
        str(compiled),
    )
    assert check is not None
    return check.group(1).split(", "), compiled.params[check.group(2)]


async def test_an_owner_holding_an_older_writers_row_reads_live():
    """A row written without the column (the default an older pod's drain leaves) keeps
    its owner unstored, so builds read it live until the start pass stores it whole."""
    key, least = await _stored_check()
    default = LeaderboardTaskTotals.__table__.c.writer_version.server_default.arg

    assert key == [
        f"leaderboard_task_totals.{name}"
        for name in ("owner_kind", "owner_id", "creator")
    ]
    assert least > int(default)


async def test_an_owner_holding_a_row_from_the_rollout_overlap_reads_live():
    """A version-2 row may date from STA-155's rollout, when an older worker still
    skipped unmarked holders, so its owner stays unstored until stored whole again."""
    _, least = await _stored_check()

    assert least > 2


async def test_a_rewritten_owner_folds():
    """A rewrite fills each column `TOTALS_COLUMNS` names, its writer version among
    them, at a version `stored_owners` takes, so the owner's builds fold its rows."""
    totals = leaderboard_totals.totals_select(_evidence(_rows()), STORED)
    written = totals.compile(dialect=postgresql.dialect())
    stamp = re.search(r"%\((\w+)\)s AS writer_version", str(written))
    _, least = await _stored_check()

    assert [column.name for column in totals.selected_columns] == list(
        leaderboard_totals.TOTALS_COLUMNS
    )
    assert stamp is not None
    assert written.params[stamp.group(1)] >= least


async def test_a_deleted_benchmark_takes_its_totals_in_its_own_commit(monkeypatch):
    """With no foreign key on totals, the benchmark's commit removes its rows, then its
    audience rows; its owner lock waits out an unseen drain write, and both go again."""
    benchmark = SimpleNamespace(
        benchmark_id=BENCHMARK,
        owner_id="owner",
        deletion_started_at=None,
        archived_at=None,
    )
    steps: list[tuple[str, Any]] = []
    for name, value in (
        ("lock_job_identities", None),
        ("preview_job_ids", []),
        ("_deletable", (benchmark, None)),
        ("_submitters", set()),
        ("drop_benchmark_board_keys", None),
        ("close_listing", None),
        ("delete_owned_runs", {"deleted_job_ids": [], "failed_job_ids": []}),
        ("store_benchmark_board_keys", None),
        ("_open_jobs", []),
    ):
        monkeypatch.setattr(benchmark_deletion, name, AsyncMock(return_value=value))
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.queue_benchmark_families",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(benchmark_deletion, "is_published", lambda b: False)

    async def execute(statement):
        """Record a statement; a delete's RETURNING reads no rows."""
        steps.append(("execute", statement))
        return []

    async def delete(row):
        """Record the benchmark row's delete."""
        steps.append(("delete", row))

    async def commit():
        """Record a commit."""
        steps.append(("commit", None))

    async def locked(session, owners):
        """Record the owner locks a transaction takes."""
        steps.append(("lock", list(owners)))

    monkeypatch.setattr(benchmark_deletion, "lock_owners", locked, raising=False)

    async def scalars(statement):
        """Record a select; it reads no rows."""
        steps.append(("scalars", statement))
        return []

    async def members(session, benchmark_id):
        """Record the member-row locks a transaction takes."""
        steps.append(("members", benchmark_id))

    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.lock_benchmark_writes", members
    )

    session = SimpleNamespace(
        scalar=AsyncMock(return_value="owner"),
        scalars=scalars,
        execute=execute,
        delete=delete,
        commit=commit,
    )
    result = await benchmark_deletion.delete_benchmark(
        session,
        Principal(user_id="owner", role=Role.CONTRIBUTOR),
        BENCHMARK,
        "token",
        live_relay_store=object(),
        data_root=None,
    )
    assert result.outcome == "deleted"
    gone = steps.index(("delete", benchmark))
    previous = max(i for i, (kind, _) in enumerate(steps[:gone]) if kind == "commit")

    def totals(window):
        """The params of each totals delete among *window*'s steps."""
        return [
            statement.compile().params
            for kind, statement in window
            if kind == "execute"
            and getattr(getattr(statement, "table", None), "name", None)
            == LeaderboardTaskTotals.__tablename__
        ]

    def dropped(window):
        """Each delete's table and params among *window*'s steps, in order."""
        return [
            (statement.table.name, statement.compile().params)
            for kind, statement in window
            if kind == "execute" and isinstance(statement, sa.Delete)
        ]

    owned = [{"owner_kind_1": "benchmark", "owner_id_1": BENCHMARK}]
    audiences = ("leaderboard_totals_audiences", {"benchmark_id_1": BENCHMARK})
    debts = ("reader_change_debts", {"benchmark_id_1": BENCHMARK})
    assert totals(steps[previous + 1 : gone]) == owned
    window = steps[previous + 1 : gone]
    # The totals delete's trigger writes the owner's generation row, which goes next,
    # then the readers' routed debt (STA-878c).
    assert dropped(window)[-3:] == [
        ("leaderboard_task_totals", owned[0]),
        audiences,
        debts,
    ]
    # Run groups lock before member rows, as `lock_versions` takes them.
    (groups,) = (
        at
        for at, (kind, statement) in enumerate(window)
        if kind == "scalars" and "FROM run_groups" in str(statement)
    )
    assert "FOR UPDATE" in str(window[groups][1])
    assert groups < window.index(("members", BENCHMARK))
    after = steps[gone + 1 :]
    # Review finding (#3168, a two-session test with a drain holding the lock) shown
    # invalid: the wait is Postgres's advisory lock (`lock_keys`), held to the drain's
    # commit, and Tests rule 9 bars a test building real rows for it; this test pins
    # only the order after the benchmark's commit: lock, delete again, commit.
    assert [kind for kind, _ in after] == [
        "commit",
        "lock",
        "execute",
        "execute",
        "execute",
        "commit",
    ]
    assert after[1] == ("lock", [BENCHMARK]) and totals(after) == owned
    assert dropped(after) == [("leaderboard_task_totals", owned[0]), audiences, debts]


async def test_a_gone_owner_keeps_no_totals(monkeypatch):
    """A benchmark deleted or orphaned since its trials scored drops the rewritten
    families' rows and inserts none."""
    monkeypatch.setattr(leaderboard_totals, "owner_scope", AsyncMock(return_value=None))
    session = SimpleNamespace(execute=AsyncMock())
    assert not await leaderboard_totals.store_owner_totals(session, STORED, {FAMILY})
    (statement,) = session.execute.await_args.args
    assert isinstance(statement, sa.Delete) and session.execute.await_count == 1


@pytest.mark.parametrize("deleted, inserted", [(3, 0), (0, 2)])
async def test_a_store_says_whether_its_read_held_an_attempt(
    scopes, monkeypatch, deleted, inserted
):
    """The rows a store puts in say whether the owner is stored now; the older ones it
    takes out do not."""
    monkeypatch.setattr(
        leaderboard_totals, "totals_select", lambda evidence, owner: sa.select(1)
    )

    async def execute(statement):
        """Report how many rows the statement removed or added."""
        gone = isinstance(statement, sa.Delete)
        return SimpleNamespace(rowcount=deleted if gone else inserted)

    owner = ("dataset", uuid4(), "")
    session = SimpleNamespace(execute=execute)
    wrote = await leaderboard_totals.store_owner_totals(session, owner, None)
    assert wrote is bool(inserted)


async def test_an_owner_with_no_rows_is_stored_whole(monkeypatch):
    """An owner with no totals rows yet is stored whole, as the start pass stores it;
    one with rows rewrites only its filled families."""
    sibling = (*SIBLING_OWNER, "")
    _held(monkeypatch, {sibling})
    monkeypatch.setattr(
        leaderboard_totals, "returned_parents", AsyncMock(return_value={})
    )
    stored = AsyncMock()
    monkeypatch.setattr(leaderboard_totals, "store_owner_totals", stored)
    await leaderboard_totals.store_task_totals(
        SimpleNamespace(), {OWNER: {FAMILY}, SIBLING_OWNER: {SIBLING}}
    )
    assert {call.args[1]: call.args[2] for call in stored.await_args_list} == {
        STORED: None,
        sibling: {SIBLING},
    }


def _held(
    monkeypatch,
    stored: set,
    pools: dict | None = None,
    benchmarks: dict | None = None,
    locked_out: frozenset = frozenset(),
) -> tuple:
    """Datasets hold *pools* and benchmarks *benchmarks* (none by default), *stored*
    have rows, and every holder but *locked_out* is locked; returns the mocks."""
    holdings, locked = AsyncMock(return_value=pools or {}), AsyncMock()
    kinds = (
        SimpleNamespace(
            kind="benchmark", holdings=AsyncMock(return_value=benchmarks or {})
        ),
        SimpleNamespace(kind="dataset", holdings=holdings),
    )
    monkeypatch.setattr(leaderboard_totals, "BOARD_OWNERS", kinds)
    monkeypatch.setattr(leaderboard_totals, "lock_owners", locked)
    monkeypatch.setattr(
        leaderboard_totals,
        "held_owners",
        lambda session, found: set(found) - locked_out,
    )
    monkeypatch.setattr(
        leaderboard_totals, "stored_owners", AsyncMock(return_value=stored)
    )
    monkeypatch.setattr(
        benchmark_reader_totals, "states_before", AsyncMock(return_value={})
    )
    monkeypatch.setattr(benchmark_reader_totals, "store_readers", AsyncMock())
    monkeypatch.setattr(
        leaderboard_totals,
        "_benchmarks_with_eligible_outcomes",
        AsyncMock(side_effect=lambda _s, probe: set(probe)),
    )
    return holdings, locked


async def test_the_readers_are_judged_before_their_owners_move_and_written_after(
    monkeypatch,
):
    """Every benchmark holder's readers are judged before any owner row moves, then
    written after, told which owners were rewritten whole and which narrowed."""
    rowless, sibling = uuid4(), (*SIBLING_OWNER, "")
    _held(monkeypatch, {STORED}, benchmarks={rowless: {FAMILY}})
    monkeypatch.setattr(
        leaderboard_totals, "returned_parents", AsyncMock(return_value={})
    )
    order: list = []
    before, writes = {BENCHMARK: object()}, {BENCHMARK: None}

    async def judged(session: Any, holders: dict) -> dict:
        """Record the readers judged before the owner writes."""
        order.append("judged")
        return before

    async def stored(session: Any, owner: tuple, families: Any) -> None:
        """Record an owner write."""
        order.append(owner)

    async def written(
        session: Any, wanted: dict, unread: Any = (), *, first_coverage: Any = ()
    ) -> None:
        """Record the readers written after the owner writes."""
        order.append("written")

    judge = AsyncMock(side_effect=judged)
    plan = Mock(return_value=writes)
    first_cov = Mock(return_value={BENCHMARK})
    write = AsyncMock(side_effect=written)
    monkeypatch.setattr(benchmark_reader_totals, "states_before", judge)
    monkeypatch.setattr(benchmark_reader_totals, "reader_writes", plan)
    monkeypatch.setattr(benchmark_reader_totals, "first_coverage_writes", first_cov)
    monkeypatch.setattr(benchmark_reader_totals, "store_readers", write)
    monkeypatch.setattr(
        leaderboard_totals, "store_owner_totals", AsyncMock(side_effect=stored)
    )
    session = SimpleNamespace()

    await leaderboard_totals.store_task_totals(
        session, {OWNER: {FAMILY}, SIBLING_OWNER: {SIBLING}}, {FAMILY}
    )

    holders = {BENCHMARK: {FAMILY}, SIBLING_OWNER[1]: {SIBLING}, rowless: {FAMILY}}
    assert order[0] == "judged" and order[-1] == "written"
    assert sorted(order[1:-1], key=str) == sorted([STORED, sibling], key=str)
    judge.assert_awaited_once_with(session, holders)
    plan.assert_called_once_with(
        before, holders, {BENCHMARK: False, SIBLING_OWNER[1]: True}
    )
    first_cov.assert_called_once_with(before, writes)
    # The fake states named only BENCHMARK, so the other two count as never read.
    write.assert_awaited_once_with(
        session,
        writes,
        unread={SIBLING_OWNER[1], rowless},
        first_coverage={BENCHMARK},
    )


async def test_a_creators_own_run_rewrites_their_pool_with_no_board_marked(monkeypatch):
    """A creator's private run on a family no group of theirs compares marks no board,
    yet their pool counts it: each dataset holding the family rewrites its creators."""
    dataset = uuid4()
    pool = ("dataset", dataset, "u1")
    holdings, locked = _held(monkeypatch, set(), {dataset: {FAMILY}})
    stored = AsyncMock()
    monkeypatch.setattr(leaderboard_totals, "store_owner_totals", stored)
    monkeypatch.setattr(
        leaderboard_totals, "returned_parents", AsyncMock(return_value={})
    )
    rows = [
        [(dataset, "u1")],
        [],
        [(dataset, "u1")],
        [(dataset, "u1", *FAMILY)],
        None,
        None,
    ]
    session = SimpleNamespace(execute=AsyncMock(side_effect=rows))

    await leaderboard_totals.store_task_totals(session, {}, {FAMILY})

    holdings.assert_awaited_once_with(session, {FAMILY}, None)
    locked.assert_awaited_once_with(session, [dataset])
    assert [call.args[1:] for call in stored.await_args_list] == [(pool, {FAMILY})]


async def test_a_benchmark_holding_a_scored_family_with_no_marked_board_rewrites_it(
    monkeypatch,
):
    """A benchmark whose task list or runs hold the scored family is rewritten though
    no board of it was marked (#3118 review); one this drain did not lock is not."""
    quiet, late = uuid4(), uuid4()
    _held(
        monkeypatch,
        {STORED, ("benchmark", quiet, ""), ("benchmark", late, "")},
        benchmarks={quiet: {FAMILY, SIBLING}, late: {FAMILY}},
        locked_out=frozenset({late}),
    )
    monkeypatch.setattr(
        leaderboard_totals, "returned_parents", AsyncMock(return_value={})
    )
    stored = AsyncMock()
    monkeypatch.setattr(leaderboard_totals, "store_owner_totals", stored)

    await leaderboard_totals.store_task_totals(
        SimpleNamespace(), {OWNER: {FAMILY}}, {FAMILY}
    )

    assert {call.args[1]: call.args[2] for call in stored.await_args_list} == {
        STORED: {FAMILY},
        ("benchmark", quiet, ""): {FAMILY},
    }


async def test_a_stored_holder_of_a_scored_forks_parent_rewrites_the_parent(
    monkeypatch,
):
    """A returned fork's score fills its parent's slot too (`run_family`), so a locked,
    stored holder of only the parent, with no board marked, rewrites the parent."""
    fork, parent_holder = ("org", "a-fork"), uuid4()
    _held(
        monkeypatch,
        {STORED, ("benchmark", parent_holder, "")},
        benchmarks={parent_holder: {FAMILY}},
    )
    monkeypatch.setattr(
        leaderboard_totals, "returned_parents", AsyncMock(return_value={fork: {FAMILY}})
    )
    stored = AsyncMock()
    monkeypatch.setattr(leaderboard_totals, "store_owner_totals", stored)

    await leaderboard_totals.store_task_totals(
        SimpleNamespace(), {OWNER: {fork}}, {fork}
    )

    assert {call.args[1]: call.args[2] for call in stored.await_args_list} == {
        STORED: {fork, FAMILY},
        ("benchmark", parent_holder, ""): {FAMILY},
    }


async def test_a_rowless_holder_with_no_marked_board_is_left_to_read_live(monkeypatch):
    """A holder with no rows whose boards a score marks none of reads live until stored
    whole, so the drain does not store it on every score (STA-155 pre-push review)."""
    rowless = uuid4()
    _held(monkeypatch, {STORED}, benchmarks={rowless: {FAMILY}})
    monkeypatch.setattr(
        leaderboard_totals, "returned_parents", AsyncMock(return_value={})
    )
    stored = AsyncMock()
    monkeypatch.setattr(leaderboard_totals, "store_owner_totals", stored)

    await leaderboard_totals.store_task_totals(
        SimpleNamespace(), {OWNER: {FAMILY}}, {FAMILY}
    )

    assert [call.args[1] for call in stored.await_args_list] == [STORED]


async def test_a_score_stores_the_community_once_and_only_its_private_creators(
    monkeypatch,
):
    """A score rewrites each owner's own pool once and, of a dataset's creators, only
    one with a private trial in the dataset's asked families; the rest store nothing."""
    dataset = uuid4()
    marked = ("dataset", dataset)
    mine = ("dataset", dataset, "u1")
    _held(monkeypatch, {STORED, (*marked, "")}, {dataset: {SIBLING}})
    parents = AsyncMock(return_value={})
    monkeypatch.setattr(leaderboard_totals, "returned_parents", parents)
    stored = AsyncMock()
    monkeypatch.setattr(leaderboard_totals, "store_owner_totals", stored)
    private = [(dataset, "u1", *FAMILY), (dataset, "u1", *SIBLING)]
    rows = [
        [(dataset, "u1"), (dataset, "u2")],
        [],
        [(dataset, "u1"), (dataset, "u2")],
        private,
        None,
        None,
    ]
    session = SimpleNamespace(execute=AsyncMock(side_effect=rows))

    await leaderboard_totals.store_task_totals(
        session, {OWNER: {FAMILY}, marked: {SIBLING}}
    )

    parents.assert_awaited_once()
    assert [call.args[1:] for call in stored.await_args_list] == [
        (STORED, {FAMILY}),
        ((*marked, ""), {SIBLING}),
        (mine, {SIBLING}),
    ]
    dropped = session.execute.await_args_list[-2].args[0]
    assert isinstance(dropped, sa.Delete)


def _numbering(scope) -> str:
    """The SQL of the statement that numbers *scope*'s evidence into rounds."""
    sql = str(sa.select(group_evidence(scope)).compile(dialect=postgresql.dialect()))
    return sql[
        sql.index("numbered_stored_trials AS") : sql.index(
            "represented_stored_trials AS"
        )
    ]


@pytest.mark.parametrize(
    "scope",
    [
        community_scope(uuid4()),
        private_group_scope(
            uuid4(), "owner", Principal(user_id="owner", role=Role.CONTRIBUTOR)
        ),
    ],
    ids=["dataset", "benchmark"],
)
def test_a_drain_numbers_only_the_familys_slots(scope):
    """The families' slot filter is in the statement that numbers rounds, so a drain
    never numbers the owner's other families."""
    narrowed = _numbering(leaderboard_totals.family_slots(scope, {FAMILY, SIBLING}))
    assert "row_number() OVER" in narrowed
    kept = "(tasks.org, tasks.name) IN (SELECT unnest("
    assert kept in narrowed and kept not in _numbering(scope)


@pytest.mark.parametrize(
    ("families", "slots"),
    [
        ({SIBLING, FAMILY}, [sorted([FAMILY, SIBLING])]),
        ({FAMILY}, [[FAMILY]]),
        (set(), []),
        (None, [None]),
    ],
    ids=["several", "one", "none", "every"],
)
def test_named_families_are_totalled_in_one_statement(families, slots):
    """However many families are named, one statement holds exactly their slots; no
    family is no statement, and every family is one with no slot filter."""
    statements = leaderboard_totals.scope_totals(
        community_scope(uuid4()), STORED, families
    )
    found = []
    for statement in statements:
        compiled = statement.compile(dialect=postgresql.dialect())
        if "(tasks.org, tasks.name) IN (SELECT unnest(" not in str(compiled):
            found.append(None)
            continue
        arrays = [v for v in compiled.params.values() if isinstance(v, list)]
        orgs, names = (
            next(a for a in arrays if a == [f[i] for f in sorted(families)])
            for i in (0, 1)
        )
        found.append(list(zip(orgs, names, strict=True)))
    assert found == slots


def _drain(monkeypatch, marked: list) -> AsyncMock:
    """Stub every step of `_project_and_mark` but the totals call, which it returns;
    each `mark_family_boards` call returns the next owner mapping in *marked*."""
    projection = score_projection.FamilyProjection(
        {}, {}, {}, {}, replaced=frozenset({"d1"})
    )
    monkeypatch.setattr(
        score_projection,
        "project_changes",
        AsyncMock(return_value={FAMILY: projection}),
    )
    monkeypatch.setattr(completed_rounds, "mark_round_registry", AsyncMock())
    monkeypatch.setattr(
        "ge_api.services.publication_ranking.refresh_publication_run_counts",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.lock_canonical_members",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.refresh_canonical_task_counts",
        AsyncMock(),
    )
    monkeypatch.setattr(score_projection, "_note_projection", Mock())
    monkeypatch.setattr(
        analyze_stats, "mark_family_boards", AsyncMock(side_effect=marked)
    )
    monkeypatch.setattr(analyze_rebuild, "note_held_scores", Mock())
    monkeypatch.setattr(analyze_rebuild, "request_rebuilds", Mock())
    monkeypatch.setattr(score_projection, "_dequeue", AsyncMock())
    stored = AsyncMock()
    monkeypatch.setattr(leaderboard_totals, "store_task_totals", stored)
    return stored


def _plan(**decided) -> score_projection._Plan:
    """A decided plan for one queued row of FAMILY."""
    job = uuid4()
    return score_projection._Plan(
        [SimpleNamespace(job_id=job, queue_id=1, drain_only=False)], {job}, **decided
    )


async def _project(plan: score_projection._Plan) -> None:
    """Run `_project_and_mark` for FAMILY."""
    await score_projection._project_and_mark(
        SimpleNamespace(sync_session=None),
        *FAMILY,
        plan,
        SimpleNamespace(laps={}, line=None),
    )


async def test_a_held_mid_run_score_writes_totals(monkeypatch):
    """A score held while its run goes still moves its owners' totals."""
    stored = _drain(monkeypatch, [{OWNER: {FAMILY}}])
    await _project(_plan(holds=True, going=True, marks={FAMILY}))
    stored.assert_awaited_once_with(
        SimpleNamespace(sync_session=None), {OWNER: {FAMILY}}, {FAMILY}
    )


async def test_a_family_change_writes_totals_for_every_marked_owner(monkeypatch):
    """A family-wide change writes the scored family's totals for its owners and the
    ended runs', whatever other family an ended run's owner holds."""
    dataset = ("dataset", uuid4())
    stored = _drain(monkeypatch, [{OWNER: {FAMILY}}, {dataset: {SIBLING}}])
    await _project(_plan(holds=True, marks_family=True, marks={FAMILY}))
    assert stored.await_args_list[-1].args[1:] == (
        {OWNER: {FAMILY}, dataset: {FAMILY}},
        {FAMILY},
    )


async def test_a_closed_runs_marked_owners_get_their_totals(monkeypatch):
    """A run that closes with no held score marks its family's boards, and every owner
    that marking names gets its totals rewritten."""
    dataset = ("dataset", uuid4())
    stored = _drain(monkeypatch, [{OWNER: {FAMILY}, dataset: {FAMILY}}])
    await _project(_plan(closed={uuid4()}, marks={FAMILY}))
    stored.assert_awaited_once()
    assert stored.await_args_list[0].args[1:] == (
        {OWNER: {FAMILY}, dataset: {FAMILY}},
        {FAMILY},
    )


async def test_a_launch_asks_no_totals(monkeypatch):
    """A launch holds no trial and closes no run, so it marks nothing and asks totals of
    no family: no lock took its holders before an earlier family's marks."""
    stored = _drain(monkeypatch, [])
    await _project(_plan())
    assert stored.await_args_list[-1].args[1:] == ({}, set())


def _skipping(monkeypatch) -> AsyncMock:
    """Stub every step of a skip but the totals call, which it returns; marking the
    skipped families' boards names OWNER, holding FAMILY, and SIBLING_OWNER, SIBLING."""
    monkeypatch.setattr(score_projection, "_dequeue", AsyncMock())
    monkeypatch.setattr(completed_rounds, "mark_round_registry", AsyncMock())
    monkeypatch.setattr(
        "ge_api.services.publication_ranking.refresh_publication_run_counts",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.lock_canonical_members",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.refresh_canonical_task_counts",
        AsyncMock(),
    )

    marked = AsyncMock(return_value={OWNER: {FAMILY}, SIBLING_OWNER: {SIBLING}})
    monkeypatch.setattr(analyze_stats, "mark_family_boards", marked)
    monkeypatch.setattr(analyze_rebuild, "request_rebuilds", Mock())
    monkeypatch.setattr(campaign_cells, "follow_queued_jobs", AsyncMock())
    stored = AsyncMock()
    monkeypatch.setattr(leaderboard_totals, "store_task_totals", stored)
    return stored


async def test_marking_names_each_returned_owners_own_families(monkeypatch):
    """The mark returns each owner it marks with only the families it holds, so a skip
    rewrites no owner's totals for another owner's families."""
    marked_owner, unmarked = uuid4(), uuid4()

    async def holdings(session, families, board_owner_id=None):
        """Each owner holds one of the two families."""
        return {marked_owner: {FAMILY}, unmarked: {SIBLING}}

    async def affected(session, holders, families):
        """Only the first owner has a board the change makes stale."""
        return {marked_owner: [uuid4()]}

    kind = analyze_stats.BoardOwner(
        "third", holdings, affected, None, (), "owner_id", "owner_id", sa.select
    )
    monkeypatch.setattr(analyze_stats, "BOARD_OWNERS", (kind,))
    monkeypatch.setattr(
        analyze_stats, "with_returned_parents", AsyncMock(side_effect=lambda s, f: f)
    )
    monkeypatch.setattr(analyze_stats, "lock_owners", AsyncMock())
    monkeypatch.setattr(
        analyze_stats, "mark_model_settings_of", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(analyze_stats, "mark_boards", AsyncMock())
    monkeypatch.setattr(analyze_stats, "_rounds_owners", AsyncMock(return_value=set()))
    owners = await analyze_stats.mark_family_boards(
        SimpleNamespace(), {FAMILY, SIBLING}
    )
    assert owners == {("third", marked_owner): {FAMILY}}


def _rewrites(stored: AsyncMock) -> tuple:
    """The owners with their families, and the skipped ones, the one totals call got."""
    stored.assert_awaited_once()
    return stored.await_args_list[-1].args[1:]


async def test_the_families_the_drain_skips_rewrite_their_owners_totals(monkeypatch):
    """A family whose last trial was removed has nothing to score, so the drain skips
    it; its one totals call rewrites each owner's skipped families it holds."""
    stored = _skipping(monkeypatch)

    async def isolated(session, work):
        """Run *work* at once, as a savepoint that does not fail."""
        await work()

    monkeypatch.setattr(score_projection, "_isolated", isolated)
    session = SimpleNamespace()
    skipped = {FAMILY: [1], SIBLING: [2]}
    assert await score_projection._mark_skipped(session, skipped) == 0
    assert _rewrites(stored) == (
        {OWNER: {FAMILY}, SIBLING_OWNER: {SIBLING}},
        {FAMILY, SIBLING},
    )


async def test_the_families_the_start_pass_skips_rewrite_their_owners_totals(
    monkeypatch,
):
    """The start pass's own skip dequeues such families too, and its one totals call
    rewrites each owner's families it holds, as the drain's skip does."""
    stored = _skipping(monkeypatch)
    monkeypatch.setattr(
        score_projection,
        "_unlocked_unscored",
        AsyncMock(return_value={FAMILY, SIBLING}),
    )
    session = SimpleNamespace(begin_nested=contextlib.nullcontext)
    queued = [
        SimpleNamespace(queue_id=i, task_org=org, task_name=name)
        for i, (org, name) in enumerate((FAMILY, SIBLING))
    ]
    assert await score_projection.skip_unscored(session, queued) == []
    assert _rewrites(stored) == (
        {OWNER: {FAMILY}, SIBLING_OWNER: {SIBLING}},
        {FAMILY, SIBLING},
    )


async def test_the_drain_laps_its_totals_apart_from_its_marks(monkeypatch):
    """Totals get their own lap, and the derived marks time leaves it out."""
    now = [0.0]
    monkeypatch.setattr(
        score_projection, "time", SimpleNamespace(monotonic=lambda: now[0])
    )
    stored = _drain(monkeypatch, [{OWNER: {FAMILY}}])
    stored.side_effect = lambda *args: now.__setitem__(0, now[0] + 3.0)
    tally = SimpleNamespace(laps={}, line=None)
    await score_projection._project_and_mark(
        SimpleNamespace(sync_session=None),
        *FAMILY,
        _plan(holds=True, marks={FAMILY}),
        tally,
    )
    assert tally.laps["totals"] == 3.0
    looped = score_projection._Tally(
        board=None, line=None, laps={**tally.laps, "projection": 1.0}, looping=0.0
    )
    looped.looped = 10.0
    assert looped.marks() == 6.0


def test_the_drain_line_logs_each_steps_lap_in_its_own_field(caplog):
    """`drain` lists the step laps in `DRAIN_STEPS` order after its three counts; the
    line names each one, totals included (the deleted drain timing test's case)."""
    values = tuple(range(1000, 1020))
    caplog.set_level(logging.INFO, logger=f"{score_projection.__name__}.drain")
    score_projection._DrainLine(lambda: 0.0, values).log()
    fields = dict(re.findall(r"(\w+)_ms=(\d+)", caplog.text))
    steps = score_projection.DRAIN_STEPS
    assert {step: int(fields[step]) for step in steps} == {
        step: values[3 + i] for i, step in enumerate(steps)
    }
    assert int(fields["totals"]) == values[3 + steps.index("totals")]


@pytest.fixture
def scopes(monkeypatch):
    """Record the scope `owner_scope` builds; narrowing and evidence pass through."""
    built: list[tuple] = []

    def recorded(kind: str, *args: Any) -> str:
        """Record the scope of *kind* built over *args*; the scope is its kind."""
        built.append((kind, *args))
        return kind

    monkeypatch.setattr(
        leaderboard_totals, "community_scope", lambda *a: recorded("community", *a)
    )
    monkeypatch.setattr(
        leaderboard_totals, "creator_scope", lambda *a: recorded("creator", *a)
    )
    monkeypatch.setattr(
        leaderboard_totals, "private_group_scope", lambda *a: recorded("private", *a)
    )
    monkeypatch.setattr(leaderboard_totals, "family_slots", lambda s, f: (s, f))
    monkeypatch.setattr(leaderboard_totals, "group_evidence", lambda narrowed: narrowed)
    monkeypatch.setattr(leaderboard_totals, "keyed_evidence", lambda found: found)
    return built


@pytest.mark.parametrize(
    ("creator", "scope"), [("", "community"), ("u1", "creator")], ids=str
)
async def test_a_dataset_totals_its_pool(scopes, creator, scope):
    """A dataset's totals read its community pool, or a creator's own pool, as
    nobody."""
    dataset, session = uuid4(), SimpleNamespace(get=AsyncMock())
    found = await leaderboard_totals.owner_scope(session, ("dataset", dataset, creator))
    assert found == scope
    assert scopes == [(scope, dataset, *([creator] if creator else []))]
    session.get.assert_not_called()


async def test_a_benchmark_totals_what_its_owner_sees(scopes, monkeypatch):
    """A benchmark's totals read its private scope as the benchmark's owner, the
    principal its builder reads as, never another one."""
    owner_id, principal = uuid4(), Principal(user_id="owner", role=Role.CONTRIBUTOR)
    read = AsyncMock(return_value=principal)
    monkeypatch.setattr(
        leaderboard_totals.DatabasePrincipalRepository, "read_principal", read
    )
    benchmark = SimpleNamespace(benchmark_id=BENCHMARK, owner_id=owner_id)
    session = SimpleNamespace(get=AsyncMock(return_value=benchmark))
    found = await leaderboard_totals.owner_scope(session, STORED)
    assert found == "private"
    assert scopes == [("private", BENCHMARK, owner_id, principal)]
    read.assert_awaited_once_with(session, owner_id)


@pytest.mark.parametrize("gone", ["benchmark", "owner"])
async def test_a_gone_benchmark_or_owner_reads_no_evidence(scopes, monkeypatch, gone):
    """A deleted benchmark, or one whose owner left, has no scope to total."""
    benchmark = SimpleNamespace(benchmark_id=BENCHMARK, owner_id=uuid4())
    monkeypatch.setattr(
        leaderboard_totals.DatabasePrincipalRepository,
        "read_principal",
        AsyncMock(return_value=None if gone == "owner" else object()),
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=None if gone == "benchmark" else benchmark)
    )
    assert await leaderboard_totals.owner_scope(session, STORED) is None
    assert scopes == []


async def test_an_owner_is_read_once_for_every_family_it_rewrites(scopes, monkeypatch):
    """A returned fork's score rewrites the fork and its parent: the benchmark and its
    owner are read once, and one delete clears both families before one insert."""
    read = AsyncMock(return_value=Principal(user_id="owner", role=Role.CONTRIBUTOR))
    monkeypatch.setattr(
        leaderboard_totals.DatabasePrincipalRepository, "read_principal", read
    )
    fork = ("org", "a-fork")
    monkeypatch.setattr(
        leaderboard_totals, "returned_parents", AsyncMock(return_value={fork: {FAMILY}})
    )
    _held(monkeypatch, {STORED})
    monkeypatch.setattr(
        leaderboard_totals, "totals_select", lambda *args: sa.select(sa.literal(1))
    )
    benchmark = SimpleNamespace(benchmark_id=BENCHMARK, owner_id=uuid4())
    session = SimpleNamespace(
        get=AsyncMock(return_value=benchmark), execute=AsyncMock()
    )
    await leaderboard_totals.store_task_totals(session, {OWNER: {fork}})
    read.assert_awaited_once()
    session.get.assert_awaited_once()
    assert session.execute.await_count == 2
    cleared = (
        session.execute.await_args_list[0].args[0].compile(dialect=postgresql.dialect())
    )
    # A skip batch's keys go as one array bind, never one bind per family key.
    keys = [value for value in cleared.params.values() if isinstance(value, list)]
    assert [sorted(k) for k in keys] == [["org/a", "org/a-fork"]]
    assert not any(b.expanding for b in cleared.binds.values())


async def test_a_whole_owner_read_is_not_narrowed(scopes, monkeypatch):
    """With no family, the owner's whole scope is read and all its rows go; with
    families, one delete clears them and one read takes all their slots."""
    read: list = []

    def totals(evidence: Any, owner: tuple) -> sa.Select[Any]:
        """Record what this insert totals."""
        read.append((owner, evidence))
        return sa.select(sa.literal(1))

    monkeypatch.setattr(leaderboard_totals, "totals_select", totals)
    session = SimpleNamespace(execute=AsyncMock())
    owner = ("dataset", uuid4(), "")
    await leaderboard_totals.store_owner_totals(session, owner, None)
    await leaderboard_totals.store_owner_totals(session, owner, {SIBLING, FAMILY})
    assert read == [
        (owner, "community"),
        (owner, ("community", {FAMILY, SIBLING})),
    ]
    whole, narrowed = (
        str(call.args[0].compile(dialect=postgresql.dialect()))
        for call in session.execute.await_args_list[0:3:2]
    )
    assert "task_key" not in whole and "task_key" in narrowed


async def test_no_owner_reads_no_returned_parents(monkeypatch):
    """A family no board holds writes nothing and reads no returned parents."""
    parents = AsyncMock(return_value={})
    monkeypatch.setattr(leaderboard_totals, "returned_parents", parents)
    session = SimpleNamespace(execute=AsyncMock())
    await leaderboard_totals.store_task_totals(session, {})
    parents.assert_not_awaited()
    session.execute.assert_not_awaited()


async def test_each_returned_fork_maps_to_its_own_parents():
    """Forks with distinct parents each map to their own, unpacked from the select's
    parent-then-fork columns, so no owner rewrites another fork's parent."""
    first, second = ("org", "fork-a"), ("org", "fork-b")
    rows = [
        ("org", "parent-a", *first),
        ("org", "parent-b", *second),
        ("other", "parent-c", *first),
    ]
    session = SimpleNamespace(execute=AsyncMock(return_value=rows))
    parents = await analyze_stats.returned_parents(session, {first, second, FAMILY})
    assert parents == {
        first: {("org", "parent-a"), ("other", "parent-c")},
        second: {("org", "parent-b")},
    }
    (statement,) = session.execute.await_args_list[0].args
    assert [(c.table.name, c.name) for c in statement.selected_columns] == [
        ("task_run_returns", "parent_org"),
        ("task_run_returns", "parent_name"),
        ("tasks", "org"),
        ("tasks", "name"),
    ]


async def test_one_call_reads_the_fork_pairs_once_for_every_owner(monkeypatch):
    """One totals call reads the returned-fork pairs once over every owner's families,
    and an owner holding only a fork rewrites that fork's parent in the same insert."""
    fork = ("org", "a-fork")
    parents = AsyncMock(return_value={fork: {FAMILY}})
    monkeypatch.setattr(leaderboard_totals, "returned_parents", parents)
    sibling = (*SIBLING_OWNER, "")
    _held(monkeypatch, {STORED, sibling})
    monkeypatch.setattr(
        leaderboard_totals, "owner_scope", AsyncMock(return_value="scope")
    )
    monkeypatch.setattr(leaderboard_totals, "family_slots", lambda scope, f: f)
    monkeypatch.setattr(leaderboard_totals, "group_evidence", lambda f: f)
    monkeypatch.setattr(leaderboard_totals, "keyed_evidence", lambda f: f)
    inserted: list[tuple] = []

    def totals(evidence: Any, owner: tuple) -> sa.Select[Any]:
        """Record the owner and families this insert totals."""
        inserted.append((owner, sorted(evidence)))
        return sa.select(sa.literal(1))

    monkeypatch.setattr(leaderboard_totals, "totals_select", totals)
    session = SimpleNamespace(execute=AsyncMock())
    await leaderboard_totals.store_task_totals(
        session, {SIBLING_OWNER: {SIBLING}, OWNER: {fork}}
    )
    parents.assert_awaited_once()
    assert set(parents.await_args.args[1]) == {SIBLING, fork}
    assert sorted(inserted) == sorted(
        [(STORED, sorted([FAMILY, fork])), (sibling, [SIBLING])]
    )


#: The start pass's two halves in the order it runs them, each step with its module.
REPAIRS = {
    "backfill_stored_inputs": "score_projection",
    "mark_every_round_registry": "completed_rounds",
    "refresh_all_publication_run_counts": "publication_ranking",
    "refresh_all_canonical_task_counts": "canonical_task_counts",
    "reconcile_publication_current_flags": "publication_ranking",
    "backfill_dataset_headers": "analyze_stats",
    "backfill_stored_pages": "analyze_stats",
    "mark_untimed_pages": "analyze_stats",
    "mark_roundless_pages": "analyze_stats",
    "backfill_model_setups": "leaderboard_model_refresh",
    "mark_pages_missing_row_fields": "analyze_stats",
    "backfill_board_sections": "analyze_stats",
    "backfill_task_totals": "leaderboard_totals",
    "ask_regrade_coverage_rebuilds": "analyze_stats",
    "backfill_reader_totals": "benchmark_reader_totals",
}
QUEUE_STEPS = dict.fromkeys(
    (
        "queue_stale_sentinels",
        "queue_unstarted_receipts",
        "queue_refusal_labels",
        "queue_failure_classes",
        "queue_lineage_retained",
        "queue_missing_ttft",
        "queue_published_nonpublic_benchmarks",
        "_project_families",
    ),
    "score_projection",
)


def _stub_start_pass(monkeypatch, **effects: Any) -> tuple[list[str], Any]:
    """Replace every start-pass step with one that notes its call, then runs its entry
    in *effects*; returns the calls and a stub session maker."""
    order: list[str] = []
    for name, module in (REPAIRS | QUEUE_STEPS).items():

        async def record(*args, name=name, **kwargs):
            """Note the step's call, then do what the test asked of it."""
            order.append(name)
            return await effects[name]() if name in effects else 0

        step = AsyncMock(side_effect=record)
        monkeypatch.setattr(f"ge_api.services.{module}.{name}", step)

    @asynccontextmanager
    async def sessions():
        """One stub session."""
        yield SimpleNamespace(commit=AsyncMock())

    return order, sessions


async def _stopped_in(step: str, monkeypatch, **effects: Any) -> list[str]:
    """The calls of a start pass a release stops while its *step* runs on."""
    reached = asyncio.Event()

    async def hang():
        """Say the step began, then never end."""
        reached.set()
        await asyncio.Event().wait()

    order, sessions = _stub_start_pass(monkeypatch, **{step: hang}, **effects)
    running = asyncio.create_task(score_projection.project_queued(sessions))
    await asyncio.wait_for(reached.wait(), 1)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    return order


async def test_each_start_pass_backfills_the_totals(monkeypatch, caplog):
    """A process's start pass stores whole every owner a drain has not, with the pass's
    own sessions, after its other repairs and before the queue."""
    from ge_api.services import (
        benchmark_reader_totals,
        pass_timing,
        publication_ranking,
    )

    clock = iter(range(100))
    monkeypatch.setattr(
        pass_timing, "time", SimpleNamespace(monotonic=lambda: next(clock))
    )
    order, sessions = _stub_start_pass(
        monkeypatch, _project_families=AsyncMock(return_value=3)
    )
    assert await score_projection.project_queued(sessions) == 3
    publication_ranking.refresh_all_publication_run_counts.assert_awaited_once_with(
        sessions
    )
    leaderboard_totals.backfill_task_totals.assert_awaited_once_with(sessions)
    benchmark_reader_totals.backfill_reader_totals.assert_awaited_once_with(sessions)
    # A rebuild reads the stored inputs, so they are first; a benchmark's readers are
    # compared with its owner's rows, so they come after; the queue's drain is last.
    assert order == [*REPAIRS, *QUEUE_STEPS]
    lines = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("startup pass done ")
    ]
    reconciles = {
        "refresh_all_publication_run_counts",
        "refresh_all_canonical_task_counts",
        "reconcile_publication_current_flags",
    }
    assert lines == [
        f"startup pass done pass={name} seconds=1.000"
        for name in order
        if name not in reconciles
    ]


@pytest.mark.parametrize("step", ["queue_failure_classes", "_project_families"])
async def test_a_queue_step_that_never_ends_leaves_no_repair_undone(monkeypatch, step):
    """A release every hour stops a pass that outlasts it, so the repairs come first."""
    order = await _stopped_in(step, monkeypatch)
    queued = list(QUEUE_STEPS)
    assert order == [*REPAIRS, *queued[: queued.index(step) + 1]]


async def test_a_repair_failure_is_logged_though_a_release_stops_the_queue(
    monkeypatch, caplog
):
    """The stopped pass raises only its cancellation, so the log names the failure."""
    armed = Mock()
    monkeypatch.setattr(score_projection, "retry_beside", armed)
    failing = AsyncMock(side_effect=OSError("mark"))
    await _stopped_in("_project_families", monkeypatch, mark_untimed_pages=failing)
    armed.assert_called_once()
    assert "repair of stored boards and totals failed type=OSError" in caplog.messages


@pytest.mark.parametrize(
    "failing",
    [
        ["mark_untimed_pages"],
        ["queue_failure_classes"],
        ["mark_untimed_pages", "queue_failure_classes"],
    ],
    ids=["repair", "queue", "both"],
)
async def test_a_failed_half_retries_alone_and_never_stops_the_other(
    monkeypatch, caplog, failing
):
    """A failure stops its own half only: the other runs whole, the first failure is
    raised after both, and each failed half's retry repeats no step of the other."""
    effects = {name: AsyncMock(side_effect=[OSError(name), 0]) for name in failing}
    order, sessions = _stub_start_pass(monkeypatch, **effects)
    armed: list[tuple[Any, str, str]] = []
    monkeypatch.setattr(score_projection, "retry_beside", lambda *a: armed.append(a))
    with pytest.raises(OSError, match=failing[0]):
        await score_projection.project_queued(sessions)

    ran: list[str] = []
    failed: dict[str, list[str]] = {}
    for key, half in (
        ("repair of stored boards and totals", list(REPAIRS)),
        ("score projection of queued changes", list(QUEUE_STEPS)),
    ):
        stop = next((i for i, name in enumerate(half, 1) if name in failing), None)
        ran += half[:stop]
        if stop is not None:
            failed[key] = half
    assert order == ran
    # Under one key the second failure would be dropped as the first one's retry.
    assert [key for _, _, key in armed] == list(failed)
    for key in failed:
        assert f"{key} failed type=OSError" in caplog.messages
    for attempt, _, key in armed:
        order.clear()
        await attempt()
        assert order == failed[key]
