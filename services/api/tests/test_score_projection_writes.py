"""The write and queue side of the score projection: `project_family` replaces rows,
`project_changes` walks lineages in lock order, `skip_unscored` dequeues its skips."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from itertools import product
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from score_drain_support import _queued
from score_projection_support import array_binds
from session_reads_support import _db
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import visitors
from sqlalchemy.sql.selectable import TableValuedAlias

from ge_api.db.tables import (
    JobOutcome,
    RunGroupAttemptExecution,
    ScoreRefreshQueue,
    Task,
    TrialActorMetricProjection,
    TrialGrade,
    TrialMetricValue,
    TrialOutcome,
)
from ge_api.services import (
    analyze_rebuild,
    analyze_stats,
    campaign_cells,
    canonical_task_counts,
    completed_rounds,
    leaderboard_totals,
    publication_ranking,
    score_projection,
)
from ge_api.services.lock_order import LockOrderError

#: Ids whose set order differs from their sorted order, so an unsorted walk shows.
A, B, C, D = (UUID(int=n << 96) for n in (1, 2, 3, 4))
NAMES = {A: "A", B: "B", C: "C", D: "D"}
NOON = datetime(2026, 1, 1, 12, tzinfo=UTC)
DIGESTS = "trial_outcomes.evaluation_config_digest"


def _unnested(statement: Any) -> dict[str, tuple[Any, ...]]:
    """Each column the statement's one `unnest` names, with the array bound to it."""
    found = set()
    for node in visitors.iterate(statement):
        if isinstance(node, TableValuedAlias):
            alias: Any = node
            arrays = (tuple(bind.value) for bind in alias.element.clauses)
            found.add(tuple(zip(alias.c.keys(), arrays, strict=True)))
    (pairs,) = found
    return dict(pairs)


def _shown(value: Any) -> str:
    """A bound value as the tests name it: ids by their letter, lists item by item."""
    if isinstance(value, list):
        return "[" + ", ".join(_shown(item) for item in value) + "]"
    return NAMES.get(value) or repr(value)


def _sql(statement: Any) -> str:
    """A statement's Postgres SQL on one line, each bind replaced by its shown value."""
    compiled = statement.compile(dialect=postgresql.dialect())
    return re.sub(
        r"%\((\w+)\)s(::[A-Z]+(\[\])?)?",
        lambda bind: _shown(compiled.params[bind[1]]),
        " ".join(str(compiled).split()),
    )


def _row(model: Any, **values: Any) -> dict[str, Any]:
    """A row with every column the projection writes to *model*, the unset ones None."""
    return {
        column.name: values.get(column.name)
        for column in model.__table__.columns
        if column.name != "projected_at"
    }


#: Every table the projection writes, parent before child, each by `_write_projection`.
WRITTEN = (TrialOutcome, TrialGrade, JobOutcome, TrialMetricValue)


def _projection(**fields: Any) -> score_projection.FamilyProjection:
    """A computed projection of two outcomes, a grade, a job and two metric values."""
    rows: dict[str, Any] = {
        "outcomes": {
            A: _row(TrialOutcome, trial_id=A, job_id=D, evaluation_config_digest="d1"),
            B: _row(TrialOutcome, trial_id=B, job_id=D),
        },
        "grades": {C: _row(TrialGrade, grade_trial_id=C)},
        "jobs": {D: _row(JobOutcome, job_id=D)},
        "metric_values": {
            (A, key): _row(TrialMetricValue, trial_id=A, metric_key=key)
            for key in ("cost", "time")
        },
    }
    return score_projection.FamilyProjection(**{**rows, **fields})


async def _project(
    monkeypatch: pytest.MonkeyPatch,
    projection: score_projection.FamilyProjection,
    *,
    stored: Any = (),
    jobs: list[UUID] | None = None,
    hits: Any = (),
) -> Any:
    """Run `project_family` over a computed *projection*, its steps logged in order, the
    stored digests read as *stored*; (step, table) pairs in *hits* touch one row."""
    log: list[Any] = []
    session = _db(scalars={DIGESTS: stored})

    async def delete(statement: Any) -> Any:
        """Log the table one delete reaches and give its row count."""
        log.append(("delete", statement.table.name))
        return SimpleNamespace(rowcount=int(log[-1] in hits))

    session.execute = AsyncMock(side_effect=delete)

    async def lock(_session: Any, families: Any) -> None:
        """Log the families the projection locks."""
        log.append(("lock", list(families)))

    async def compute(_session: Any, org: str, name: str, scope: Any) -> Any:
        """Log the family and job scope computed, and give the projection."""
        log.append(("compute", org, name, scope))
        return projection

    async def write(_session: Any, model: Any, rows: Any) -> int:
        """Log the table and rows one projection write receives and give its count."""
        log.append(("write", model.__tablename__, rows))
        return int(log[-1][:2] in hits)

    monkeypatch.setattr(score_projection, "lock_families", lock)
    monkeypatch.setattr(score_projection, "compute_family", compute)

    async def refresh(_session: Any, trials: Any) -> bool:
        """Log the trials and jobs whose seats are timed again."""
        log.append(("refresh", TrialActorMetricProjection.__tablename__, trials))
        return log[-1][:2] in hits

    monkeypatch.setattr(score_projection, "_write_projection", write)
    monkeypatch.setattr(score_projection, "refresh_seat_ttft", refresh)
    result = await score_projection.project_family(session, "acme", "task", jobs)
    deletes = {
        call.args[0].table.name: call.args[0]
        for call in session.execute.await_args_list
    }
    return SimpleNamespace(
        result=result,
        log=log,
        deletes=deletes,
        read=session.scalars.await_args.args[0],
    )


async def test_a_family_projection_locks_computes_deletes_stale_rows_then_writes(
    monkeypatch,
):
    """The family lock comes first, stale rows go child before parent, the four tables
    are written parent before child, and the seats are timed last, under that lock."""
    projection = _projection()
    run = await _project(monkeypatch, projection)
    assert run.log == [
        ("lock", [("acme", "task")]),
        ("compute", "acme", "task", None),
        ("delete", TrialMetricValue.__tablename__),
        ("delete", TrialGrade.__tablename__),
        ("delete", TrialOutcome.__tablename__),
        ("delete", JobOutcome.__tablename__),
        ("write", TrialOutcome.__tablename__, projection.outcomes),
        ("write", TrialGrade.__tablename__, projection.grades),
        ("write", JobOutcome.__tablename__, projection.jobs),
        ("write", TrialMetricValue.__tablename__, projection.metric_values),
        ("refresh", TrialActorMetricProjection.__tablename__, {A: D, B: D}),
    ]


async def test_the_replaced_digests_are_the_stored_outcomes_non_empty_ones(
    monkeypatch,
):
    """The stored outcomes' configurations come back on the projection, a missing or
    empty digest left out, with every computed row kept."""
    projection = _projection()
    run = await _project(monkeypatch, projection, stored=["d2", None, "", "d1", "d2"])
    assert run.result.replaced == {"d1", "d2"}
    assert run.result.outcomes is projection.outcomes
    assert run.result.metric_values is projection.metric_values


@pytest.mark.parametrize(
    ("step", "name"),
    [
        *product(("delete", "write"), [model.__tablename__ for model in WRITTEN]),
        ("refresh", TrialActorMetricProjection.__tablename__),
    ],
)
async def test_a_projection_names_each_table_it_changed(monkeypatch, step, name):
    """A table is moved when a delete, a write or the seats' refresh touched a row of
    it, and a projection that touched none moved nothing."""
    run = await _project(monkeypatch, _projection(), hits={(step, name)})
    assert run.result.moved == {name}
    assert (await _project(monkeypatch, _projection())).result.moved == set()


async def test_a_write_returns_how_many_rows_the_database_changed():
    """Rows equal to the stored ones are left out by the statement, so its count, not
    the number of rows proposed, says whether a table moved."""
    session = _db()
    session.execute = AsyncMock(return_value=SimpleNamespace(rowcount=0))
    row = {D: _row(JobOutcome, job_id=D)}
    assert await score_projection._write_projection(session, JobOutcome, row) == 0
    session.execute.return_value = SimpleNamespace(rowcount=1)
    assert await score_projection._write_projection(session, JobOutcome, row) == 1


async def test_stale_rows_are_deleted_by_the_values_the_projection_keeps(monkeypatch):
    """Each delete spares the keys the projection holds and removes the rest: metric
    values by trial and key, grades and outcomes by trial id, jobs by job id."""
    run = await _project(monkeypatch, _projection())
    spared = {
        TrialMetricValue: (
            "(trial_metric_values.trial_id, trial_metric_values.metric_key) NOT IN "
            "(SELECT unnest([A, A]) AS unnest_1, unnest(['cost', 'time']) AS unnest_2)"
        ),
        TrialGrade: "trial_grades.grade_trial_id != ALL ([C])",
        TrialOutcome: "trial_outcomes.trial_id != ALL ([A, B])",
        JobOutcome: "job_outcomes.job_id != ALL ([D])",
    }
    for model, clause in spared.items():
        assert clause in _sql(run.deletes[model.__tablename__]), model


FAMILY = "trial_outcomes.task_org = 'acme' AND trial_outcomes.task_name = 'task'"


@pytest.mark.parametrize("jobs", [None, [B]], ids=["whole family", "some jobs"])
async def test_the_digest_read_and_each_delete_reach_only_the_family_and_its_jobs(
    monkeypatch, jobs
):
    """The read and each delete reach only the family and, when jobs are named, those
    jobs; the job delete still spares the jobs the projection keeps."""

    def scoped(table: str) -> str:
        """The job predicate on *table*, empty when no jobs are named."""
        return "" if jobs is None else f" AND {table}.job_id = ANY ([B])"

    run = await _project(monkeypatch, _projection(), jobs=jobs)
    family = FAMILY + scoped("trial_outcomes")
    stored = f"(SELECT trial_outcomes.trial_id FROM trial_outcomes WHERE {family})"
    expected = {
        TrialMetricValue: f"trial_metric_values.trial_id IN {stored}",
        TrialGrade: f"trial_grades.grade_trial_id IN {stored}",
        TrialOutcome: f"({family} OR trial_outcomes.trial_id = ANY ([A, B]))",
        JobOutcome: (
            "DELETE FROM job_outcomes WHERE job_outcomes.task_org = 'acme' "
            "AND job_outcomes.task_name = 'task'"
            + scoped("job_outcomes")
            + " AND job_outcomes.job_id != ALL ([D])"
        ),
    }
    for model, clause in expected.items():
        assert clause in _sql(run.deletes[model.__tablename__]), model
    assert _sql(run.read) == (
        "SELECT trial_outcomes.evaluation_config_digest FROM trial_outcomes "
        f"WHERE {family} OR trial_outcomes.trial_id = ANY ([A, B])"
    )


async def test_the_projection_rows_carry_every_column_each_table_is_written_with(
    monkeypatch,
):
    """Each table's rows go through the real writer, so a row missing a column its
    table writes fails here, and the writes run parent table before child."""
    session = _db(scalars={DIGESTS: []})
    session.execute = AsyncMock()
    monkeypatch.setattr(score_projection, "lock_families", AsyncMock())
    monkeypatch.setattr(score_projection, "refresh_seat_ttft", AsyncMock())
    monkeypatch.setattr(
        score_projection, "compute_family", AsyncMock(return_value=_projection())
    )
    await score_projection.project_family(session, "acme", "task")
    writes = [call.args[0] for call in session.execute.await_args_list]
    writes = [write for write in writes if write.is_insert]
    assert [write.table.name for write in writes] == [m.__tablename__ for m in WRITTEN]
    for write, model in zip(writes, WRITTEN, strict=True):
        columns = [c.name for c in model.__table__.columns if c.name != "projected_at"]
        assert list(_unnested(write)) == columns, model


async def test_a_job_scoped_projection_binds_its_jobs_where_it_reads_and_deletes(
    monkeypatch,
):
    """A projection over some jobs computes them and holds the digest read and all four
    deletes to them, grades and metric values by the stored outcomes in scope."""
    run = await _project(monkeypatch, _projection(), jobs=[B])
    assert ("compute", "acme", "task", [B]) in run.log
    assert (B,) in array_binds(run.read)
    for model in (TrialMetricValue, TrialGrade, TrialOutcome, JobOutcome):
        assert (B,) in array_binds(run.deletes[model.__tablename__]), model


async def test_a_whole_family_projection_binds_no_job_scope(monkeypatch):
    """With no jobs named, the read and the deletes hold only the projection's keys,
    so a stored row of any job in the family is reached."""
    run = await _project(monkeypatch, _projection(), jobs=None)
    assert array_binds(run.read) == {(A, B)}
    assert array_binds(run.deletes[TrialMetricValue.__tablename__]) == {
        (A, A),
        ("cost", "time"),
        (A, B),
    }
    assert array_binds(run.deletes[TrialGrade.__tablename__]) == {(C,)}
    assert array_binds(run.deletes[TrialOutcome.__tablename__]) == {(A, B)}
    assert array_binds(run.deletes[JobOutcome.__tablename__]) == {(D,)}


async def test_writing_no_rows_runs_nothing():
    """A projection with no rows of a table sends the database nothing for it."""
    session = _db()
    await score_projection._write_projection(session, JobOutcome, {})
    session.execute.assert_not_awaited()


async def test_a_write_binds_each_column_of_every_row_but_the_projection_stamp():
    """One statement carries one array per column, each in row order, with the stamp
    left out of the bound values: the database sets it."""
    first = {
        "job_id": A,
        "task_org": "acme",
        "task_name": "a",
        "eligible": True,
        "best_display_reward": 0.5,
        "solved": False,
        "trial_count": 2,
        "graded_count": 1,
    }
    second = {
        "job_id": B,
        "task_org": "acme",
        "task_name": "b",
        "eligible": False,
        "best_display_reward": None,
        "solved": True,
        "trial_count": 1,
        "graded_count": 0,
    }
    session = _db()
    await score_projection._write_projection(session, JobOutcome, {A: first, B: second})
    session.execute.assert_awaited_once()
    assert _unnested(session.execute.await_args.args[0]) == {
        "job_id": (A, B),
        "task_org": ("acme", "acme"),
        "task_name": ("a", "b"),
        "eligible": (True, False),
        "best_display_reward": (0.5, None),
        "solved": (False, True),
        "trial_count": (2, 1),
        "graded_count": (1, 0),
    }


async def test_a_table_without_a_projection_stamp_writes_all_its_columns():
    """Metric values carry no stamp, so every column of every row is bound."""
    rows = {
        (A, "cost"): {
            "trial_id": A,
            "metric_key": "cost",
            "value": 1.5,
            "complete": True,
        },
        (B, "time"): {
            "trial_id": B,
            "metric_key": "time",
            "value": 9.0,
            "complete": False,
        },
    }
    session = _db()
    await score_projection._write_projection(session, TrialMetricValue, rows)
    assert _unnested(session.execute.await_args.args[0]) == {
        "trial_id": (A, B),
        "metric_key": ("cost", "time"),
        "value": (1.5, 9.0),
        "complete": (True, False),
    }


def _keys_and_fields(model: Any) -> tuple[list[str], list[str]]:
    """A table's key columns and the fields a stored row of it can differ in."""
    table = model.__table__
    keys = [column.name for column in table.primary_key]
    fields = [c.name for c in table.columns if c.name not in {*keys, "projected_at"}]
    return keys, fields


async def _written_sql(model: Any) -> str:
    """The SQL `_write_projection` sends for one row of *model*."""
    session = _db()
    # Review note (STA-371), finding shown invalid: the statement's structure does not
    # depend on this row's values, so their types change no assertion; the two tests
    # above that bind rows pin production-typed values column by column.
    row = _row(model, **{column.name: A for column in model.__table__.primary_key})
    await score_projection._write_projection(session, model, {A: row})
    return _sql(session.execute.await_args.args[0])


@pytest.mark.parametrize("model", WRITTEN, ids=lambda model: model.__tablename__)
async def test_a_write_inserts_only_rows_the_table_does_not_hold_unchanged(model):
    """The insert keeps only rows with no stored twin: each key `=` and each other
    column `IS NOT DISTINCT FROM` (NULLs match), all joined by `AND`."""
    table = model.__tablename__
    keys, _ = _keys_and_fields(model)
    sql = await _written_sql(model)
    same = [
        f"{table}.{c.name} = anon_1.{c.name}"
        if c.name in keys
        else f"{table}.{c.name} IS NOT DISTINCT FROM anon_1.{c.name}"
        for c in model.__table__.columns
        if c.name != "projected_at"
    ]
    twin = f"EXISTS (SELECT 1 FROM {table} WHERE {' AND '.join(same)})"
    assert f"WHERE NOT ({twin}) ON CONFLICT" in sql


@pytest.mark.parametrize("model", WRITTEN, ids=lambda model: model.__tablename__)
async def test_a_conflicting_row_is_updated_only_when_one_of_its_fields_differs(model):
    """On a key conflict every field is set from the proposal, and the update runs only
    when some field `IS DISTINCT FROM` it, so an identical row is left alone."""
    table = model.__tablename__
    keys, fields = _keys_and_fields(model)
    sql = await _written_sql(model)
    assert f"ON CONFLICT ({', '.join(keys)}) DO UPDATE SET " in sql
    for field in fields:
        assert f" {field} = excluded.{field}" in sql, field
    assert sql.endswith(
        " WHERE "
        + " OR ".join(
            f"{table}.{field} IS DISTINCT FROM excluded.{field}" for field in fields
        )
    )


@pytest.mark.parametrize("model", WRITTEN, ids=lambda model: model.__tablename__)
async def test_a_changed_row_gets_a_fresh_stamp_only_where_the_table_has_one(model):
    """A table with a `projected_at` column restamps a changed row from the clock, the
    stamp the listing fingerprints read; a table without one writes no stamp."""
    sql = await _written_sql(model)
    if "projected_at" in model.__table__.c:
        assert " projected_at = clock_timestamp()" in sql
    else:
        assert "projected_at" not in sql


#: The kinds of lineage link `_LINKS` unions, each as its query text with whitespace
#: collapsed to single spaces.
LINKS = {
    "a regrade's source": "SELECT j.retry_of_job_id FROM job_submissions j "
    "WHERE j.job_id = ANY(:jobs)",
    "a regrade of it": "SELECT j.job_id FROM job_submissions j "
    "WHERE j.retry_of_job_id = ANY(:jobs)",
    "an agent job it grades": "SELECT j.source_agent_job_id FROM job_submissions j "
    "WHERE j.job_id = ANY(:jobs)",
    "a job grading it": "SELECT j.job_id FROM job_submissions j "
    "WHERE j.source_agent_job_id = ANY(:jobs)",
    "its slot's predecessor": "SELECT e.predecessor_job_id "
    "FROM run_group_attempt_executions e "
    "WHERE e.job_id = ANY(:jobs) AND e.attempt_number > 0",
    "its slot's successor": "SELECT e.job_id FROM run_group_attempt_executions e "
    "WHERE e.predecessor_job_id = ANY(:jobs) AND e.attempt_number > 0",
    "the job of a trial it retries": "SELECT t.job_id FROM job_submissions j "
    "JOIN trials t ON t.trial_id = j.retry_of_trial_id WHERE j.job_id = ANY(:jobs)",
    "a job retrying its trials": "SELECT j.job_id FROM trials t "
    "JOIN job_submissions j ON j.retry_of_trial_id = t.trial_id "
    "WHERE t.job_id = ANY(:jobs)",
    "the job of a stored root": "SELECT r.job_id FROM trial_outcomes o "
    "JOIN trial_outcomes r ON r.trial_id = o.root_trial_id "
    "WHERE o.job_id = ANY(:jobs)",
    "the job of a stored descendant": "SELECT d.job_id FROM trial_outcomes o "
    "JOIN trial_outcomes d ON d.root_trial_id = o.trial_id "
    "WHERE o.job_id = ANY(:jobs)",
    "a stored root agent job": "SELECT o.root_agent_job_id FROM trial_outcomes o "
    "WHERE o.job_id = ANY(:jobs)",
    "a job under its root agent job": "SELECT o.job_id FROM trial_outcomes o "
    "WHERE o.root_agent_job_id = ANY(:jobs)",
}


def _linking(links: list[list[Any]]) -> Any:
    """A session whose successive lineage reads find each list of *links* in turn."""
    return SimpleNamespace(scalars=AsyncMock(side_effect=links))


@pytest.mark.parametrize("link", LINKS)
async def test_a_lineage_read_unions_every_kind_of_link_once(link):
    """The one lineage query holds each link kind; a slot's predecessor and successor
    count only from the second attempt on (`attempt_number > 0`)."""
    session = _linking([[]])
    await score_projection.lineage_jobs(session, [A])
    query = " ".join(session.scalars.await_args.args[0].text.split())
    assert query.count(LINKS[link]) == 1, link


async def test_a_lineage_read_joins_its_links_by_union_and_no_other_way():
    """The query is the `LINKS` branches joined by plain `UNION` and nothing else, so no
    `UNION ALL`, `EXCEPT` or extra branch passes."""
    session = _linking([[]])
    await score_projection.lineage_jobs(session, [A])
    query = " ".join(session.scalars.await_args.args[0].text.split())
    assert sorted(query.split(" UNION ")) == sorted(LINKS.values())


async def test_a_lineage_is_walked_until_no_new_job_is_found():
    """Each read asks only for the jobs the last one found; a missing link and a job
    already seen add nothing, and the lineage returns sorted."""
    session = _linking([[C, None, A], [D, B], []])
    assert await score_projection.lineage_jobs(session, [B, A]) == [A, B, C, D]
    asked = [
        set(call.args[0].compile(dialect=postgresql.dialect()).params["jobs"])
        for call in session.scalars.await_args_list
    ]
    assert asked == [{A, B}, {C}, {D}]


async def test_a_lineage_that_loops_back_on_itself_stops():
    """A link back to a job already seen ends the walk after one read."""
    session = _linking([[A, B]])
    assert await score_projection.lineage_jobs(session, [A, B]) == [A, B]
    assert session.scalars.await_count == 1


async def test_no_jobs_have_no_lineage():
    """With no job to start from, nothing is read and nothing is returned."""
    session = _linking([[A]])
    assert await score_projection.lineage_jobs(session, []) == []
    session.scalars.assert_not_awaited()


MAXIMA = (
    "SELECT trial_outcomes.job_id, max(trial_outcomes.projected_at) AS max_1 "
    "FROM trial_outcomes WHERE trial_outcomes.task_org = 'acme' "
    "AND trial_outcomes.task_name = 't'"
)


async def test_the_fingerprint_read_maps_each_job_to_its_latest_projection():
    """Each job in the family maps to the stamp its outcomes last got, read as the
    latest stamp per job over that family alone, with no job scope."""
    session = _db(chain=[(A, NOON), (B, NOON.replace(hour=13))])
    assert await score_projection._projection_maxima(session, "acme", "t", None) == {
        A: NOON,
        B: NOON.replace(hour=13),
    }
    statement = session.execute.await_args.args[0]
    assert _sql(statement) == MAXIMA + " GROUP BY trial_outcomes.job_id"


async def test_the_fingerprint_read_of_some_jobs_binds_them():
    """A read scoped to some jobs binds them, so no other job's stamp comes back."""
    session = _db(chain=[(A, NOON)])
    await score_projection._projection_maxima(session, "acme", "t", [A, C])
    assert _sql(session.execute.await_args.args[0]) == (
        MAXIMA + " AND trial_outcomes.job_id = ANY ([A, C])"
        " GROUP BY trial_outcomes.job_id"
    )


async def test_advancing_no_fingerprints_runs_nothing():
    """A family that held no stamp before the projection has none to move."""
    session = _db()
    await score_projection._advance_projection_maxima(session, "acme", "t", {})
    session.execute.assert_not_awaited()


async def test_advancing_binds_each_job_beside_its_own_stamp_and_the_family():
    """The jobs and their stamps go in one aligned pair of lists with the family."""
    session = _db()
    await score_projection._advance_projection_maxima(
        session, "acme", "t", {B: NOON.replace(hour=13), A: NOON}
    )
    session.execute.assert_awaited_once()
    assert session.execute.await_args.args[1] == {
        "jobs": [B, A],
        "maxima": [NOON.replace(hour=13), NOON],
        "org": "acme",
        "name": "t",
    }


async def test_advancing_moves_the_newest_unmoved_outcome_of_each_job_in_the_family():
    """The update picks each job's newest outcome in the family, only while its stamp
    is not past the old one, and sets it one microsecond beyond that stamp."""
    session = _db()
    await score_projection._advance_projection_maxima(session, "acme", "t", {A: NOON})
    sql = " ".join(str(session.execute.await_args.args[0]).split())
    for clause in (
        "SELECT DISTINCT ON (o.job_id) o.trial_id, o.projected_at, p.maximum",
        "unnest(CAST(:jobs AS uuid[])) AS job_id, "
        "unnest(CAST(:maxima AS timestamptz[])) AS maximum",
        "FROM trial_outcomes o JOIN previous p ON p.job_id = o.job_id "
        "WHERE o.task_org = :org AND o.task_name = :name",
        "ORDER BY o.job_id, o.projected_at DESC, o.trial_id",
        "SET projected_at = greatest( clock_timestamp(), "
        "c.maximum + interval '1 microsecond' )",
        "WHERE o.trial_id = c.trial_id AND c.projected_at <= c.maximum",
    ):
        assert clause in sql, clause


def _changes(monkeypatch: pytest.MonkeyPatch, projections: dict[Any, Any]) -> list[Any]:
    """Stand in for every step `project_changes` takes per family and log each in
    order; the lineage of some jobs is those jobs and `D`."""
    log: list[Any] = []

    async def lineage(_session: Any, jobs: Any) -> list[UUID]:
        """Log the jobs asked after and add `D` as their linked job."""
        log.append(("lineage", list(jobs)))
        return [*jobs, D]

    async def lock(_session: Any, families: Any) -> None:
        """Log the families locked."""
        log.append(("lock", list(families)))

    async def maxima(_session: Any, org: str, name: str, scope: Any) -> dict[Any, Any]:
        """Log the family and scope fingerprinted and give a mark for the family."""
        log.append(("maxima", org, name, scope))
        return {A: f"{org}/{name}"}

    async def project(_session: Any, org: str, name: str, scope: Any) -> Any:
        """Log the family and scope projected and give the family's projection."""
        log.append(("project", org, name, scope))
        return projections.get((org, name), _projection(outcomes={}))

    async def advance(_session: Any, org: str, name: str, previous: Any) -> None:
        """Log the family and the fingerprints moved."""
        log.append(("advance", org, name, previous))

    for name, step in (
        ("lineage_jobs", lineage),
        ("lock_families", lock),
        ("_projection_maxima", maxima),
        ("project_family", project),
        ("_advance_projection_maxima", advance),
    ):
        monkeypatch.setattr(score_projection, name, step)
    return log


async def test_changes_project_each_family_in_key_order_and_lineage_scope(monkeypatch):
    """Changes group by family, run in key order, and each family locks, reads its
    fingerprints, projects its sorted lineage, then advances the fingerprints."""
    log = _changes(monkeypatch, {})
    await score_projection.project_changes(
        _db(), [("org", "b", B), ("org", "a", C), ("org", "a", A)]
    )
    assert log == [
        ("lineage", [A, C]),
        ("lock", [("org", "a")]),
        ("maxima", "org", "a", [A, C, D]),
        ("project", "org", "a", [A, C, D]),
        ("advance", "org", "a", {A: "org/a"}),
        ("lineage", [B]),
        ("lock", [("org", "b")]),
        ("maxima", "org", "b", [B, D]),
        ("project", "org", "b", [B, D]),
        ("advance", "org", "b", {A: "org/b"}),
    ]


@pytest.mark.parametrize("at", [0, 1, 2], ids=["first", "middle", "last"])
async def test_a_change_naming_no_job_projects_the_whole_family(monkeypatch, at):
    """A change with no job takes the whole family wherever it falls among the family's
    other changes, and no lineage is walked."""
    changes: list[tuple[str, str, UUID | None]] = [("org", "a", A), ("org", "a", C)]
    changes.insert(at, ("org", "a", None))
    log = _changes(monkeypatch, {})
    await score_projection.project_changes(_db(), changes)
    assert log == [
        ("lock", [("org", "a")]),
        ("maxima", "org", "a", None),
        ("project", "org", "a", None),
        ("advance", "org", "a", {A: "org/a"}),
    ]


async def test_changes_carry_each_familys_rewritten_configuration_digests(monkeypatch):
    """A family's digests are those its rows now hold and those its projection replaced;
    an outcome with no digest adds none."""
    _changes(
        monkeypatch,
        {
            ("org", "a"): _projection(
                outcomes={
                    A: {"evaluation_config_digest": "d1"},
                    B: {"evaluation_config_digest": None},
                    C: {"evaluation_config_digest": "d2"},
                },
                replaced=frozenset({"d3"}),
            )
        },
    )
    found = await score_projection.project_changes(
        _db(), [("org", "a", A), ("org", "b", B)]
    )
    assert {family: projection.digests for family, projection in found.items()} == {
        ("org", "a"): {"d1", "d2", "d3"},
        ("org", "b"): set(),
    }


def _unscored(monkeypatch: pytest.MonkeyPatch, *found: set[Any]) -> list[Any]:
    """Make each call of `unscored_families` find the next of *found*, logging the
    queue ids it was handed."""
    asked: list[Any] = []
    answers = iter(found)

    async def unscored(_session: Any, queued: Any) -> set[Any]:
        """Log the queue ids asked about and give the next answer."""
        asked.append([row.queue_id for row in queued])
        return next(answers)

    monkeypatch.setattr(score_projection, "unscored_families", unscored)
    return asked


async def test_unscored_families_leave_out_families_with_a_job_row():
    """A family with a job-bearing queue row is no candidate; the rest lose those found
    in trials, stored outcomes, job outcomes or Harbor jobs."""
    queued = [
        _queued(1, task_name="a"),
        _queued(2, task_name="b"),
        _queued(3, A, task_name="c"),
        _queued(4, None, task_name="c"),
    ]
    session = _db(chain=[("acme", "b")])
    assert await score_projection.unscored_families(session, queued) == {("acme", "a")}
    statement = session.execute.await_args.args[0]
    assert _unnested(statement) == {"org": ("acme", "acme"), "name": ("a", "b")}
    on = (
        "JOIN unnest(['acme', 'acme'], ['a', 'b']) AS anon_1(org, name) "
        "ON anon_1.org = "
    )
    assert _sql(statement) == " UNION ".join(
        (
            "SELECT tasks.org, tasks.name FROM tasks "
            f"JOIN trials ON trials.task_id = tasks.task_id {on}"
            "tasks.org AND anon_1.name = tasks.name",
            "SELECT trial_outcomes.task_org, trial_outcomes.task_name "
            f"FROM trial_outcomes {on}trial_outcomes.task_org "
            "AND anon_1.name = trial_outcomes.task_name",
            "SELECT job_outcomes.task_org, job_outcomes.task_name "
            f"FROM job_outcomes {on}job_outcomes.task_org "
            "AND anon_1.name = job_outcomes.task_name",
            "SELECT tasks.org, tasks.name FROM tasks JOIN job_submissions "
            f"ON job_submissions.task_id = tasks.task_id {on}tasks.org "
            "AND anon_1.name = tasks.name WHERE job_submissions.kind = 'harbor_run'",
        )
    )


async def test_unscored_candidates_bind_each_family_org_beside_its_own_name():
    """The candidate families go in sorted, org and name lists that line up; six of them
    make an unsorted set's string order almost surely differ."""
    families = [("e", "1"), ("a", "2"), ("d", "3"), ("b", "4"), ("f", "5"), ("c", "6")]
    queued = [
        _queued(n, task_org=o, task_name=t) for n, (o, t) in enumerate(families, 1)
    ]
    session = _db(chain=[])
    await score_projection.unscored_families(session, queued)
    assert _unnested(session.execute.await_args.args[0]) == {
        "org": ("a", "b", "c", "d", "e", "f"),
        "name": ("2", "4", "6", "3", "1", "5"),
    }


@pytest.mark.parametrize("rows", [[], [_queued(1, A)]])
async def test_no_candidate_family_reads_nothing(rows):
    """With no queue row, or only rows naming a job, nothing is read from the store."""
    session = _db()
    assert await score_projection.unscored_families(session, rows) == set()
    session.execute.assert_not_awaited()


class _Descending(set[Any]):
    """A set that iterates largest first, so a missing sort shows in what is bound."""

    def __iter__(self) -> Iterator[Any]:
        """Yield the members in descending order."""
        return iter(sorted(set.__iter__(self), reverse=True))


async def test_an_unscored_family_a_projector_holds_is_left_alone(monkeypatch):
    """Only the families whose lock is free are rechecked, and each one's lock is
    recorded under the score key every projection shares."""
    found = _Descending({("x", "2"), ("y", "1")})
    asked = _unscored(monkeypatch, found, {("y", "1")})
    reached = Mock()
    monkeypatch.setattr(score_projection, "reach", reached)
    queued = [
        _queued(1, task_org="x", task_name="2"),
        _queued(2, task_org="y", task_name="1"),
        _queued(3, task_org="z", task_name="3"),
    ]
    session = _db(chain=[("y", "1")])
    assert await score_projection._unlocked_unscored(session, queued) == {("y", "1")}
    assert asked == [[1, 2, 3], [2]]
    reached.assert_called_once_with(session, "families", "score:y/1")
    assert _unnested(session.execute.await_args.args[0]) == {
        "org": ("x", "y"),
        "name": ("2", "1"),
    }


async def test_the_free_family_check_tries_the_shared_score_key_without_waiting(
    monkeypatch,
):
    """The check keeps a family only when `pg_try_advisory_xact_lock` of its `score:`
    key is free, the key `lock_families` takes, so it never waits on a projector."""
    _unscored(monkeypatch, {("y", "1")}, {("y", "1")})
    monkeypatch.setattr(score_projection, "reach", Mock())
    session = _db(chain=[("y", "1")])
    await score_projection._unlocked_unscored(session, [_queued(1, task_org="y")])
    assert (
        "WHERE pg_try_advisory_xact_lock(hashtext("
        "concat('score:', anon_1.org, '/', anon_1.name)))"
    ) in _sql(session.execute.await_args.args[0])


async def test_no_unscored_family_takes_no_lock(monkeypatch):
    """When no family is unscored, no lock is tried and none is recorded."""
    asked = _unscored(monkeypatch, set())
    reached = Mock()
    monkeypatch.setattr(score_projection, "reach", reached)
    session = _db()
    assert await score_projection._unlocked_unscored(session, [_queued(1)]) == set()
    assert asked == [[1]]
    session.execute.assert_not_awaited()
    reached.assert_not_called()


OWNERS = {("benchmark", A)}
SKIPPED = {("acme", "a")}
ROWS = [
    _queued(1, task_name="a"),
    _queued(2, task_name="a"),
    _queued(3, task_name="b"),
]
#: The canonical members of every queued family are locked before any skip is tried.
LOCKED = (
    "lock_canonical_members",
    (),
    {"families": {("acme", "a"), ("acme", "b")}, "follow_runs": False},
)
#: The savepoint the skip's steps run inside, logged when it opens.
SAVEPOINT: tuple[str, tuple[Any, ...], dict[str, Any]] = ("begin_nested", (), {})


def _skip(
    monkeypatch: pytest.MonkeyPatch,
    skipped: set[Any],
    *,
    session: Any = None,
    owners: Any = OWNERS,
    fail: dict[str, Exception] | None = None,
) -> list[Any]:
    """Stand in for every step a skip takes and log each as (name, args, kwargs) in
    order, with *session*'s savepoint opening; a step in *fail* raises after it logs."""
    log: list[Any] = []
    if session is not None:
        opens = session.begin_nested.side_effect

        def traced() -> Any:
            """Log the savepoint opening, then open it."""
            log.append(SAVEPOINT)
            return opens()

        session.begin_nested.side_effect = traced

    def step(name: str, result: Any = None, *, adds: bool = True) -> Any:
        """A stand-in step that logs itself, raises its failure, or gives *result*;
        one inside the savepoint adds a row, which a rollback must take back."""

        async def run(_session: Any, *args: Any, **kwargs: Any) -> Any:
            """Log the call and add a row if it adds one, then fail or answer."""
            if adds:
                _session.add(name)
            log.append((name, args, kwargs))
            if name in (fail or {}):
                raise (fail or {})[name]
            return result

        return run

    def rebuilds(_session: Any, *args: Any, **kwargs: Any) -> None:
        """Log the rebuild request."""
        log.append(("request_rebuilds", args, kwargs))

    monkeypatch.setattr(
        score_projection, "_unlocked_unscored", AsyncMock(return_value=skipped)
    )
    monkeypatch.setattr(score_projection, "_dequeue", step("_dequeue"))
    monkeypatch.setattr(
        canonical_task_counts,
        "lock_canonical_members",
        step("lock_canonical_members", adds=False),
    )
    for module, name, result in (
        (completed_rounds, "mark_round_registry", None),
        (analyze_stats, "mark_family_boards", owners),
        (leaderboard_totals, "store_task_totals", None),
        (publication_ranking, "refresh_publication_run_counts", None),
        (canonical_task_counts, "refresh_canonical_task_counts", None),
        (campaign_cells, "follow_queued_jobs", None),
    ):
        monkeypatch.setattr(module, name, step(name, result))
    monkeypatch.setattr(analyze_rebuild, "request_rebuilds", rebuilds)
    return log


async def test_a_skip_dequeues_and_marks_only_the_skipped_families(monkeypatch):
    """Every queued family's canonical members are locked, the savepoint opens, then
    the skipped families' rows are dequeued, marked, totalled and recounted."""
    session = _db()
    log = _skip(monkeypatch, SKIPPED, session=session)
    assert await score_projection.skip_unscored(session, ROWS) == [ROWS[2]]
    assert len(session.savepoints) == 1
    assert log == [
        LOCKED,
        SAVEPOINT,
        ("_dequeue", ([1, 2],), {}),
        ("mark_round_registry", (SKIPPED,), {}),
        ("mark_family_boards", (SKIPPED,), {}),
        ("request_rebuilds", (OWNERS,), {"cause": "score_data"}),
        ("store_task_totals", (OWNERS, SKIPPED), {}),
        ("refresh_publication_run_counts", (), {"families": SKIPPED}),
        ("refresh_canonical_task_counts", (), {"families": SKIPPED}),
        ("follow_queued_jobs", ((),), {"families": SKIPPED}),
    ]


async def test_a_skip_whose_boards_name_no_owner_requests_no_rebuild(monkeypatch):
    """With no owner marked, no rebuild is asked, and the totals step still runs, so a
    family whose last trial went keeps no totals."""
    log = _skip(monkeypatch, SKIPPED, owners={})
    await score_projection.skip_unscored(_db(), ROWS)
    assert "request_rebuilds" not in [name for name, *_ in log]
    assert ("store_task_totals", ({}, SKIPPED), {}) in log


async def test_nothing_skipped_leaves_every_row_for_the_projection(monkeypatch):
    """With no family to skip, every queue row goes on and nothing is dequeued."""
    log = _skip(monkeypatch, set())
    assert await score_projection.skip_unscored(_db(), ROWS) == ROWS
    assert log == [LOCKED]


async def test_an_empty_queue_locks_no_canonical_member(monkeypatch):
    """With no queue row there is no family to lock, so no lock is asked for."""
    log = _skip(monkeypatch, set())
    assert await score_projection.skip_unscored(_db(), []) == []
    assert log == []


async def test_a_deferred_skip_hands_the_drain_each_skipped_familys_queue_ids(
    monkeypatch,
):
    """Given a deferred map, the skip adds each skipped family's queue ids to it, marks
    and dequeues nothing, and returns the rows of the families not skipped."""
    log = _skip(monkeypatch, {("acme", "a"), ("acme", "c")})
    rows = [*ROWS, _queued(4, task_name="c")]
    deferred: dict[tuple[str, str], list[int]] = {("acme", "a"): [0]}
    assert await score_projection.skip_unscored(_db(), rows, deferred) == [rows[2]]
    assert deferred == {("acme", "a"): [0, 1, 2], ("acme", "c"): [4]}
    assert [name for name, *_ in log] == ["lock_canonical_members"]


async def test_a_failed_skip_undoes_itself_and_sends_every_row_on(monkeypatch, caplog):
    """A step that fails leaves the later steps unrun and its rows undone, logs its type
    and message, and returns every queue row for the projection."""
    caplog.set_level(logging.WARNING, logger=score_projection.__name__)
    log = _skip(
        monkeypatch, SKIPPED, fail={"mark_round_registry": RuntimeError("boom")}
    )
    session = _db()
    assert await score_projection.skip_unscored(session, ROWS) == ROWS
    assert [name for name, *_ in log] == [
        "lock_canonical_members",
        "_dequeue",
        "mark_round_registry",
    ]
    assert session.added == []
    assert "score skip failed type=RuntimeError error=boom" in caplog.text


async def test_a_lock_order_error_in_a_skip_is_raised_not_swallowed(
    monkeypatch, caplog
):
    """A lock taken out of order is a bug no retry fixes, so the skip undoes itself,
    raises it and logs no failed skip."""
    caplog.set_level(logging.WARNING, logger=score_projection.__name__)
    _skip(monkeypatch, SKIPPED, fail={"mark_family_boards": LockOrderError("order")})
    session = _db()
    with pytest.raises(LockOrderError):
        await score_projection.skip_unscored(session, ROWS)
    assert session.added == []
    assert "score skip failed" not in caplog.text


async def test_a_parked_batch_trial_is_queued_for_a_score_refresh():
    """A parked batch trial's job family is inserted into the refresh queue, found
    through the executions of that job alone."""
    session = _db()
    await score_projection.queue_parked_batch_trial(session, C)
    session.execute.assert_awaited_once()
    statement = session.execute.await_args.args[0]
    assert statement.table.name == ScoreRefreshQueue.__tablename__
    assert (
        "FROM tasks JOIN run_group_attempt_executions "
        "ON run_group_attempt_executions.task_id = tasks.task_id "
        "WHERE run_group_attempt_executions.job_id = C"
    ) in _sql(statement)


async def test_each_refresh_queue_column_is_fed_by_its_own_task_or_job_column():
    """The queue's org, name and job columns take the task's org, the task's name and
    the execution's job, so no task's org lands in its name."""
    session = _db()
    await score_projection.queue_parked_batch_trial(session, C)
    statement = session.execute.await_args.args[0]
    # `_select_names` is private: SQLAlchemy has no public getter, and a rename
    # fails loudly.
    fed = {
        name: (column.table.name, column.key)
        for name, column in zip(
            statement._select_names, statement.select.selected_columns, strict=True
        )
    }
    assert fed == {
        "task_org": (Task.__tablename__, "org"),
        "task_name": (Task.__tablename__, "name"),
        "job_id": (RunGroupAttemptExecution.__tablename__, "job_id"),
    }
