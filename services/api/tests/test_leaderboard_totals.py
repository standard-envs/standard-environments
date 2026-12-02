"""The score drain keeps leaderboard totals per owner, pool, configuration and task
(STA-125)."""

import logging
import re
from types import SimpleNamespace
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
POOL = str(uuid4())
JUDGE = {"model_name": "judge"}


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
    """One eligible attempt of *family*; its own root unless *root* names one."""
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
        JUDGE,
    )


async def _totals(session) -> list[tuple]:
    """The stored totals rows as (digest, attempts, successes, rewards)."""
    return [
        tuple(row)
        for row in await session.execute(
            sa.select(
                LeaderboardTaskTotals.config_digest,
                LeaderboardTaskTotals.attempts,
                LeaderboardTaskTotals.successes,
                LeaderboardTaskTotals.rewards,
            ).order_by(LeaderboardTaskTotals.config_digest)
        )
    ]


async def test_totals_keep_one_attempt_per_root_in_round_order(session):
    """A retry of a run root is not counted again, and rewards come in round order."""
    first, retry = _attempt(2, 0.0), None
    retry = _attempt(3, 1.0, root=first[4])
    rows = (
        await session.execute(
            leaderboard_totals.totals_select(
                _evidence(
                    _attempt(5, 1.0),
                    first,
                    retry,
                    _attempt(1, 0.5, digest="d2"),
                ),
                OWNER,
                FAMILY,
            )
        )
    ).all()
    by_digest = {row[3]: row for row in rows}
    assert set(by_digest) == {"d1", "d2"}
    d1 = by_digest["d1"]
    assert (d1[0], d1[1], d1[2], d1[4]) == ("benchmark", BENCHMARK, POOL, "org/task")
    assert (d1[5], d1[6], d1[7]) == (2, 1, [0.0, 1.0])
    assert d1[8][0] == first[5] and retry[5] not in d1[8]
    assert d1[10] == [JUDGE, JUDGE]
    assert (by_digest["d2"][5], by_digest["d2"][7]) == (1, [0.5])


async def test_a_new_score_changes_the_stored_totals(session, monkeypatch):
    """Each drain rewrites the family's rows: a new attempt adds to them, a removal
    takes its configuration's row away."""
    evidence = [_attempt(1, 0.0)]
    monkeypatch.setattr(
        leaderboard_totals,
        "owner_evidence",
        AsyncMock(side_effect=lambda *args: _evidence(*evidence)),
    )
    await leaderboard_totals.store_task_totals(session, FAMILY, [OWNER])
    assert await _totals(session) == [("d1", 1, 0, [0.0])]
    evidence += [_attempt(2, 1.0), _attempt(3, 1.0, digest="d2")]
    await leaderboard_totals.store_task_totals(session, FAMILY, [OWNER, OWNER])
    assert await _totals(session) == [("d1", 2, 1, [0.0, 1.0]), ("d2", 1, 1, [1.0])]
    evidence[:] = evidence[:2]
    await leaderboard_totals.store_task_totals(session, FAMILY, [OWNER])
    assert await _totals(session) == [("d1", 2, 1, [0.0, 1.0])]


async def test_a_gone_owner_keeps_no_totals(session, monkeypatch):
    """A benchmark deleted or orphaned since its trials scored drops its rows."""
    monkeypatch.setattr(
        leaderboard_totals,
        "owner_evidence",
        AsyncMock(return_value=_evidence(_attempt(1, 1.0))),
    )
    await leaderboard_totals.store_task_totals(session, FAMILY, [OWNER])
    monkeypatch.setattr(
        leaderboard_totals, "owner_evidence", AsyncMock(return_value=None)
    )
    await leaderboard_totals.store_task_totals(session, FAMILY, [OWNER])
    assert await _totals(session) == []


async def test_a_returned_forks_score_rewrites_its_parents_totals(session, monkeypatch):
    """A fork returned to its parent fills the parent's slots, so its drain rewrites the
    parent's rows: a fork attempt that displaces the parent's in a round lands there."""
    fork = ("org", "task-fork")
    evidence = {FAMILY: [_attempt(1, 0.0)], fork: []}
    monkeypatch.setattr(
        leaderboard_totals,
        "owner_evidence",
        AsyncMock(side_effect=lambda s, k, o, family: _evidence(*evidence[family])),
    )
    await leaderboard_totals.store_task_totals(session, FAMILY, [OWNER])
    evidence[FAMILY] = [_attempt(1, 1.0)]
    monkeypatch.setattr(
        leaderboard_totals,
        "with_returned_parents",
        AsyncMock(return_value={fork, FAMILY}),
    )
    await leaderboard_totals.store_task_totals(session, fork, [OWNER])
    assert await _totals(session) == [("d1", 1, 1, [1.0])]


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
    each `mark_family_boards` call returns the next owners in *marked*."""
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
    stored = _drain(monkeypatch, [[OWNER]])
    await _project(_plan(holds=True, going=True))
    stored.assert_awaited_once_with(SimpleNamespace(sync_session=None), FAMILY, [OWNER])


async def test_a_family_change_writes_totals_for_every_marked_owner(monkeypatch):
    """A family-wide change writes totals for the family's owners and the ended runs."""
    dataset = ("dataset", uuid4())
    stored = _drain(monkeypatch, [[OWNER], [dataset]])
    await _project(_plan(holds=True, marks_family=True))
    assert stored.await_args.args[1:] == (FAMILY, [OWNER, dataset])


async def test_the_drain_laps_its_totals_apart_from_its_marks(monkeypatch):
    """Totals get their own lap, and the derived marks time leaves it out."""
    now = [0.0]
    monkeypatch.setattr(
        score_projection, "time", SimpleNamespace(monotonic=lambda: now[0])
    )
    stored = _drain(monkeypatch, [[OWNER]])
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
    """Record the scope `owner_evidence` builds; narrowing and evidence pass through."""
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
    """A dataset's totals read its community pool, narrowed to the family, as nobody."""
    dataset, session = uuid4(), SimpleNamespace(get=AsyncMock())
    found = await leaderboard_totals.owner_evidence(session, "dataset", dataset, FAMILY)
    assert (found, scopes) == (("community", FAMILY), [("community", dataset)])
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
    found = await leaderboard_totals.owner_evidence(session, *OWNER, FAMILY)
    assert found == ("private", FAMILY)
    assert scopes == [("private", BENCHMARK, owner_id, principal)]
    read.assert_awaited_once_with(session, owner_id)


@pytest.mark.parametrize("gone", ["benchmark", "owner"])
async def test_a_gone_benchmark_or_owner_reads_no_evidence(scopes, monkeypatch, gone):
    """A deleted benchmark, or one whose owner left, has no evidence to total."""
    benchmark = SimpleNamespace(benchmark_id=BENCHMARK, owner_id=uuid4())
    monkeypatch.setattr(
        leaderboard_totals.DatabasePrincipalRepository,
        "read_principal",
        AsyncMock(return_value=None if gone == "owner" else object()),
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=None if gone == "benchmark" else benchmark)
    )
    assert await leaderboard_totals.owner_evidence(session, *OWNER, FAMILY) is None
    assert scopes == []
