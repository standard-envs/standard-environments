"""The score drain keeps leaderboard totals per owner, pool, configuration and task
(STA-125)."""

import contextlib
import logging
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB

from ge_api.db.tables import LeaderboardTaskTotals
from ge_api.services import (
    analyze_rebuild,
    analyze_stats,
    benchmark_deletion,
    campaign_cells,
    completed_rounds,
    leaderboard_totals,
    score_projection,
)
from ge_api.services.dataset_leaderboard import community_scope
from ge_api.services.leaderboard_groups import group_evidence, private_group_scope
from ge_core.ports.identity import Principal, Role

BENCHMARK = uuid4()
OWNER = ("benchmark", BENCHMARK)
FAMILY = ("org", "task")
#: A second family of the same owner.
SIBLING = ("org", "sibling")
#: A benchmark that holds only SIBLING, beside OWNER holding only FAMILY.
SIBLING_OWNER = ("benchmark", uuid4())
POOL = str(uuid4())


def _evidence(*rows: tuple) -> sa.CTE:
    """An evidence CTE of literal rows, in `group_evidence`'s column names; empty, as
    Postgres has no empty VALUES, when *rows* is."""
    values = sa.values(
        sa.column("task_org", sa.Text),
        sa.column("family_name", sa.Text),
        sa.column("round_pool", sa.Text),
        sa.column("config_digest", sa.Text),
        sa.column("root_trial_id", sa.Uuid),
        sa.column("trial_id", sa.Uuid),
        sa.column("sample_rank", sa.Integer),
        sa.column("reward", sa.Float),
        sa.column("solved", sa.Boolean),
        sa.column("judge", JSONB),
        name="evidence_rows",
    ).data(list(rows) or [_attempt(0, 0.0)])
    return sa.select(values).where(sa.true() if rows else sa.false()).cte("evidence")


def _attempt(rank: int, reward: float, root=None, digest="d1", family=FAMILY):
    """One eligible attempt of *family*, judged by its own judge; its own root unless
    *root* names one."""
    trial = uuid4()
    return (
        *family,
        POOL,
        digest,
        root or trial,
        trial,
        rank,
        reward,
        reward == 1,
        {"model_name": f"judge-{trial}"},
    )


async def _totals(session, family=FAMILY) -> list[tuple]:
    """*family*'s stored totals rows as (digest, attempts, successes, rewards)."""
    return [
        tuple(row)
        for row in await session.execute(
            sa.select(
                LeaderboardTaskTotals.config_digest,
                LeaderboardTaskTotals.attempts,
                LeaderboardTaskTotals.successes,
                LeaderboardTaskTotals.rewards,
            )
            .where(
                LeaderboardTaskTotals.task_key == leaderboard_totals.family_key(*family)
            )
            .order_by(LeaderboardTaskTotals.config_digest)
        )
    ]


def _scoped(monkeypatch, attempts) -> None:
    """Every owner has a scope, and a family's evidence there is `attempts(family)`."""
    monkeypatch.setattr(
        leaderboard_totals, "owner_scope", AsyncMock(return_value="scope")
    )
    monkeypatch.setattr(leaderboard_totals, "family_slots", lambda scope, f: f)
    monkeypatch.setattr(
        leaderboard_totals, "group_evidence", lambda f: _evidence(*attempts(f))
    )


async def test_totals_keep_one_attempt_per_root_in_round_order(session):
    """A retry of a run root is not counted again, and rewards, trials, roots and
    judges come in round order."""
    first, last = _attempt(2, 0.0), _attempt(5, 1.0)
    retry = _attempt(3, 1.0, root=first[4])
    # A replacement whose root trial is not eligible itself: its root is not its own.
    replaced = _attempt(4, 0.5, root=uuid4())
    rows = (
        await session.execute(
            leaderboard_totals.totals_select(
                _evidence(last, first, retry, replaced, _attempt(1, 0.5, digest="d2")),
                OWNER,
                FAMILY,
            )
        )
    ).all()
    by_digest = {row[3]: row for row in rows}
    assert set(by_digest) == {"d1", "d2"}
    d1 = by_digest["d1"]
    assert (d1[0], d1[1], d1[2], d1[4]) == ("benchmark", BENCHMARK, POOL, "org/task")
    kept = (first, replaced, last)
    assert (d1[5], d1[6], d1[7]) == (3, 1, [0.0, 0.5, 1.0])
    assert d1[8] == [attempt[5] for attempt in kept] and retry[5] not in d1[8]
    assert d1[9] == [attempt[4] for attempt in kept]
    assert d1[10] == [attempt[9] for attempt in kept]
    assert (by_digest["d2"][5], by_digest["d2"][7]) == (1, [0.5])


async def test_a_new_score_changes_the_stored_totals(session, monkeypatch):
    """Each drain rewrites the family's rows: a new attempt adds to them, a removal
    takes its configuration's row away, the last one all of them; others' rows stay."""
    other = ("org", "other")
    evidence = {other: [_attempt(1, 1.0, family=other)], FAMILY: []}
    _scoped(monkeypatch, lambda family: evidence[family])
    await leaderboard_totals.store_task_totals(session, {OWNER: {other}})
    kept = [("d1", 1, 1, [1.0])]
    evidence[FAMILY] = [_attempt(1, 0.0)]
    await leaderboard_totals.store_task_totals(session, {OWNER: {FAMILY}})
    assert await _totals(session) == [("d1", 1, 0, [0.0])]
    evidence[FAMILY] += [_attempt(2, 1.0), _attempt(3, 1.0, digest="d2")]
    await leaderboard_totals.store_task_totals(session, {OWNER: {FAMILY}})
    assert await _totals(session) == [("d1", 2, 1, [0.0, 1.0]), ("d2", 1, 1, [1.0])]
    assert await _totals(session, other) == kept
    evidence[FAMILY] = evidence[FAMILY][:2]
    await leaderboard_totals.store_task_totals(session, {OWNER: {FAMILY}})
    assert await _totals(session) == [("d1", 2, 1, [0.0, 1.0])]
    assert await _totals(session, other) == kept
    # The family's last trial went, as when the drain skips it: no evidence, no rows.
    evidence[FAMILY] = []
    await leaderboard_totals.store_task_totals(session, {OWNER: {FAMILY}})
    assert await _totals(session) == []
    assert await _totals(session, other) == kept


async def test_a_gone_owner_keeps_no_totals(session, monkeypatch):
    """A benchmark deleted or orphaned since its trials scored drops its rows."""
    _scoped(monkeypatch, lambda family: [_attempt(1, 1.0)])
    await leaderboard_totals.store_task_totals(session, {OWNER: {FAMILY}})
    monkeypatch.setattr(leaderboard_totals, "owner_scope", AsyncMock(return_value=None))
    await leaderboard_totals.store_task_totals(session, {OWNER: {FAMILY}})
    assert await _totals(session) == []


async def test_a_returned_forks_score_rewrites_its_parents_totals(session, monkeypatch):
    """A fork returned to its parent fills the parent's slots, so its drain rewrites the
    parent's rows: a fork attempt that displaces the parent's in a round lands there."""
    fork = ("org", "task-fork")
    evidence = {FAMILY: [_attempt(1, 0.0)], fork: []}
    _scoped(monkeypatch, lambda family: evidence[family])
    await leaderboard_totals.store_task_totals(session, {OWNER: {FAMILY}})
    evidence[FAMILY] = [_attempt(1, 1.0)]
    monkeypatch.setattr(
        leaderboard_totals, "returned_parents", AsyncMock(return_value={fork: {FAMILY}})
    )
    await leaderboard_totals.store_task_totals(session, {OWNER: {fork}})
    assert await _totals(session) == [("d1", 1, 1, [1.0])]


async def test_a_deleted_benchmark_takes_its_totals_in_its_own_commit(monkeypatch):
    """With no foreign key on totals, the benchmark's commit removes its rows, and its
    owner lock then waits out a drain that wrote some unseen, whose rows go after."""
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

    session = SimpleNamespace(
        scalar=AsyncMock(return_value="owner"),
        scalars=AsyncMock(return_value=[]),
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

    owned = [{"owner_kind_1": "benchmark", "owner_id_1": BENCHMARK}]
    assert totals(steps[previous + 1 : gone]) == owned
    after = steps[gone + 1 :]
    # Review finding (#3168, a two-session test with a drain holding the lock) shown
    # invalid: the wait is Postgres's advisory lock (`lock_keys`), held to the drain's
    # commit, and Tests rule 9 bars a test building real rows for it; this test pins
    # only the order after the benchmark's commit: lock, delete again, commit.
    assert [kind for kind, _ in after] == ["commit", "lock", "execute", "commit"]
    assert after[1] == ("lock", [BENCHMARK]) and totals(after) == owned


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
    """The family's slot filter is in the statement that numbers rounds, so a drain
    never numbers the owner's other families."""
    narrowed = _numbering(leaderboard_totals.family_slots(scope, FAMILY))
    assert "row_number() OVER" in narrowed
    for column in ("tasks.org = ", "tasks.name = "):
        assert column in narrowed and column not in _numbering(scope)


def _drain(monkeypatch, marked: list) -> AsyncMock:
    """Stub every step of `_project_and_mark` but the totals call, which it returns;
    each `mark_family_boards` call returns the next owner mapping in *marked*."""
    monkeypatch.setattr(
        score_projection, "project_changes", AsyncMock(return_value={FAMILY: {"d1"}})
    )
    monkeypatch.setattr(completed_rounds, "mark_round_registry", AsyncMock())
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
        [SimpleNamespace(job_id=job, queue_id=1)], {job}, **decided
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
    await _project(_plan(holds=True, going=True))
    stored.assert_awaited_once_with(
        SimpleNamespace(sync_session=None), {OWNER: {FAMILY}}
    )


async def test_a_family_change_writes_totals_for_every_marked_owner(monkeypatch):
    """A family-wide change writes the scored family's totals for its owners and the
    ended runs', whatever other family an ended run's owner holds."""
    dataset = ("dataset", uuid4())
    stored = _drain(monkeypatch, [{OWNER: {FAMILY}}, {dataset: {SIBLING}}])
    await _project(_plan(holds=True, marks_family=True))
    assert stored.await_args.args[1:] == ({OWNER: {FAMILY}, dataset: {FAMILY}},)


async def test_a_closed_runs_marked_owners_get_their_totals(monkeypatch):
    """A run that closes with no held score marks its family's boards, and every owner
    that marking names gets its totals rewritten."""
    dataset = ("dataset", uuid4())
    stored = _drain(monkeypatch, [{OWNER: {FAMILY}, dataset: {FAMILY}}])
    await _project(_plan(closed={uuid4()}, marks={FAMILY}))
    stored.assert_awaited_once()
    assert stored.await_args_list[0].args[1:] == ({OWNER: {FAMILY}, dataset: {FAMILY}},)


def _skipping(monkeypatch) -> AsyncMock:
    """Stub every step of a skip but the totals call, which it returns; marking the
    skipped families' boards names OWNER, holding FAMILY, and SIBLING_OWNER, SIBLING."""
    monkeypatch.setattr(score_projection, "_dequeue", AsyncMock())
    monkeypatch.setattr(completed_rounds, "mark_round_registry", AsyncMock())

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
        "third", holdings, affected, None, (), "owner_id", "owner_id"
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


def _rewrites(stored: AsyncMock) -> dict:
    """The owners and families the skip's one totals call rewrote."""
    stored.assert_awaited_once()
    return stored.await_args.args[1]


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
    assert _rewrites(stored) == {OWNER: {FAMILY}, SIBLING_OWNER: {SIBLING}}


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
    assert _rewrites(stored) == {OWNER: {FAMILY}, SIBLING_OWNER: {SIBLING}}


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
        SimpleNamespace(sync_session=None), *FAMILY, _plan(holds=True), tally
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
    monkeypatch.setattr(
        leaderboard_totals,
        "community_scope",
        lambda dataset: built.append(("community", dataset)) or "community",
    )
    monkeypatch.setattr(
        leaderboard_totals,
        "private_group_scope",
        lambda *args: built.append(("private", *args)) or "private",
    )
    monkeypatch.setattr(leaderboard_totals, "family_slots", lambda s, f: (s, f))
    monkeypatch.setattr(leaderboard_totals, "group_evidence", lambda narrowed: narrowed)
    return built


async def test_a_dataset_totals_its_community_pool(scopes):
    """A dataset's totals read its community pool, as nobody."""
    dataset, session = uuid4(), SimpleNamespace(get=AsyncMock())
    found = await leaderboard_totals.owner_scope(session, "dataset", dataset)
    assert (found, scopes) == ("community", [("community", dataset)])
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
    found = await leaderboard_totals.owner_scope(session, *OWNER)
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
    assert await leaderboard_totals.owner_scope(session, *OWNER) is None
    assert scopes == []


async def test_an_owner_is_read_once_for_every_family_it_rewrites(scopes, monkeypatch):
    """A returned fork's score rewrites the fork and its parent: the benchmark and its
    owner are read once, and one delete clears both families before an insert each."""
    read = AsyncMock(return_value=Principal(user_id="owner", role=Role.CONTRIBUTOR))
    monkeypatch.setattr(
        leaderboard_totals.DatabasePrincipalRepository, "read_principal", read
    )
    fork = ("org", "task-fork")
    monkeypatch.setattr(
        leaderboard_totals, "returned_parents", AsyncMock(return_value={fork: {FAMILY}})
    )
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
    assert session.execute.await_count == 3
    cleared = (
        session.execute.await_args_list[0].args[0].compile(dialect=postgresql.dialect())
    )
    # A skip batch's keys go as one array bind, never one bind per family key.
    keys = [value for value in cleared.params.values() if isinstance(value, list)]
    assert [sorted(k) for k in keys] == [["org/task", "org/task-fork"]]
    assert not any(b.expanding for b in cleared.binds.values())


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
    and an owner holding only a fork rewrites that fork's parent too."""
    fork = ("org", "task-fork")
    parents = AsyncMock(return_value={fork: {FAMILY}})
    monkeypatch.setattr(leaderboard_totals, "returned_parents", parents)
    monkeypatch.setattr(
        leaderboard_totals, "owner_scope", AsyncMock(return_value="scope")
    )
    monkeypatch.setattr(leaderboard_totals, "family_slots", lambda scope, f: f)
    monkeypatch.setattr(leaderboard_totals, "group_evidence", lambda f: f)
    inserted: list[tuple] = []

    def totals(evidence, owner, family):
        """Record the (owner, family) pair this insert totals."""
        inserted.append((owner, family))
        return sa.select(sa.literal(1))

    monkeypatch.setattr(leaderboard_totals, "totals_select", totals)
    session = SimpleNamespace(execute=AsyncMock())
    await leaderboard_totals.store_task_totals(
        session, {SIBLING_OWNER: {SIBLING}, OWNER: {fork}}
    )
    parents.assert_awaited_once()
    assert set(parents.await_args.args[1]) == {SIBLING, fork}
    assert sorted(inserted) == sorted(
        [(OWNER, FAMILY), (OWNER, fork), (SIBLING_OWNER, SIBLING)]
    )
