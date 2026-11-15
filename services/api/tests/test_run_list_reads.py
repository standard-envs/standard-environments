"""REST answers from the stored run rows: the page, the count and the by-tasks read
equal the live reads for every kind of reader, in a handful of statements."""

from __future__ import annotations

import itertools
import logging
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_benchmark_sharing_execution import _grant
from test_custom_benchmark_rounds_api import ADMIN, OWNER, STRANGER
from test_custom_benchmarks_api import _benchmark_with_forks
from test_dataset_reads_api import _member, _publication, _run
from test_run_audience_keys import STATES, VIEWERS, _grant_state
from test_run_list_rows import _asked, _parity_corpus, _runs, _stored
from test_run_withheld import NON_OWNER, SUBMITTER, _answer_asks, _public_run
from test_run_withheld import _asked as _waiting
from test_runs_surface import visitors  # noqa: F401 -- a fixture

from ge_api.db.tables import JobSubmission, RunListRow, RunListState
from ge_api.db.tables.jobs import ADDITIONAL_GRADING
from ge_api.schemas import RunRead
from ge_api.services import run_list_reads
from ge_api.services import run_list_rows as stored
from ge_api.services.run_list_reads import (
    RunFilters,
    count_runs,
    graded_runs_by_tasks,
    read_runs,
)
from ge_api.services.runs import (
    RunSort,
    SortOrder,
    list_graded_runs_by_tasks,
    list_runs,
    live_run_reads,
    run_read,
)
from ge_api.testing import as_user, worker_sessions
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus

READS_LOG = "ge_api.services.run_list_reads"
#: Whoever a route authenticates as, by the name of the kind of reader.
HEADERS = {
    "visitor": {},
    "owner": as_user(OWNER),
    "grantee": as_user(STRANGER),
    "operator": as_user(ADMIN),
}
#: The statements each read sends after the caller is authenticated.
BUDGET = {"/runs": 6, "/runs/active": 6, "/runs/count": 4}


@asynccontextmanager
async def _counted(session) -> AsyncIterator[list[str]]:
    """The statements the session's connection sends while this is open."""
    seen: list[str] = []
    connection = (await session.connection()).sync_connection

    def capture(_conn, _cursor, statement, _params, _context, _many) -> None:
        """Keep each statement sent."""
        seen.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture)
    try:
        yield seen
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture)


def _read_by_the_route(statements: list[str]) -> list[str]:
    """*statements* less the ones that authenticate the caller."""
    return [sql for sql in statements if "FROM users" not in sql.split("WHERE")[0]]


async def _unbuilt(session) -> None:
    """Forget that a build finished, as a database no worker has built is."""
    await session.execute(sa.delete(RunListState))


async def _built_corpus(session, state: str = "view") -> SimpleNamespace:
    """`_parity_corpus` in *state* and a dataset's runs of three statuses by an agent,
    each run on its own minute, every run stored and the build recorded."""
    jobs, benchmark, successor = await _parity_corpus(session)
    await _grant_state(session, benchmark, successor, state)
    dataset = await _publication(
        session, name="runs-rest", seed="runs-rest", task_count=1
    )
    task = await _member(session, dataset, ordinal=0, seed="runs-rest")
    for status in (RunStatus.SUCCEEDED, RunStatus.RUNNING, RunStatus.FAILED):
        job = await _run(session, task, status=status)
        job.harbor_job_config = {"agents": [{"name": "runs-rest-agent"}]}
        jobs[f"dataset run {status}"] = job
    start = datetime(2026, 11, 1, tzinfo=UTC)
    for minute, job in enumerate(jobs.values()):
        job.submitted_at = start + timedelta(minutes=minute)
    await session.flush()
    await _stored(session)
    await _asked(session)  # as the pass deletes the asks it answers
    await stored.record_built_shape(session)
    return SimpleNamespace(jobs=jobs, benchmark=benchmark, dataset=dataset, task=task)


def _dump(reads: Iterable[RunRead]) -> list[dict[str, Any]]:
    """Each run read as the wire sends it."""
    return [read.model_dump(mode="json") for read in reads]


async def _live(session, principal, filters: RunFilters, **page):
    """The page and total the live queries read, as the wire sends them."""
    rows, total = await list_runs(session, principal, **asdict(filters), **page)
    return _dump(run_read(row, principal) for row in rows), total


async def _live_total(session, principal, filters: RunFilters) -> int:
    """How many runs the live queries list under *filters*."""
    _rows, total = await list_runs(
        session, principal, **asdict(filters), limit=1, offset=0
    )
    return total


def _cases(
    ctx: SimpleNamespace, held: list[JobSubmission]
) -> dict[str, dict[str, Any]]:
    """Each filter, sort and page `list_runs` takes, from the corpus's own values."""
    hidden = ctx.jobs["private in shared run"].task_id
    launched = ctx.jobs["launched"].task_id
    middle = sorted(job.submitted_at for job in held)[len(held) // 2]
    cases: dict[str, dict[str, Any]] = {"default": {}}
    cases |= {f"status {s}": {"statuses": [s]} for s in RunStatus}
    cases["two statuses"] = {"statuses": [RunStatus.SUCCEEDED, RunStatus.FAILED]}
    cases["task"] = {"task_id": launched}
    cases["task, every version"] = {"task_id": launched, "all_versions": True}
    cases["hidden task, every version"] = {"task_id": hidden, "all_versions": True}
    cases["grouped"] = {"grouped": True}
    cases["ungrouped"] = {"grouped": False}
    cases["graded only"] = {"graded_only": True}
    cases["submitted by the owner"] = {"submitted_by": OWNER}
    cases["submitted by the operator"] = {"submitted_by": ADMIN}
    cases["text of a task"] = {"q": ctx.task.name}
    cases["text of nothing"] = {"q": "no-such-run"}
    cases["since"] = {"since": middle}
    cases["agent"] = {"agent": "runs-rest-agent"}
    cases["agent of nothing"] = {"agent": "no-such-agent"}
    cases["dataset"] = {"dataset_id": ctx.dataset}
    cases["custom benchmark"] = {"custom_benchmark_id": ctx.benchmark.benchmark_id}
    for sort, order in itertools.product(RunSort, SortOrder):
        cases[f"sorted by {sort} {order}"] = {"sort": sort, "order": order}
    cases["second page"] = {"limit": 3, "offset": 3}
    cases["past the end"] = {"limit": 3, "offset": 500}
    return cases


PAGING = {"sort", "order", "limit", "offset"}


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("viewer", list(VIEWERS))
async def test_each_viewer_counts_the_runs_rest_lists(session, users, viewer, state):
    """The stored rows count a reader's runs as `list_runs` totals them, for every kind
    of reader in every state of the shared benchmark."""
    await _built_corpus(session, state)
    principal = VIEWERS[viewer]
    filters = RunFilters(include_purged=principal is not None)
    live = await _live_total(session, principal, filters)

    assert live and await count_runs(session, principal, filters) == live


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("viewer", list(VIEWERS))
async def test_each_viewer_reads_the_page_rest_reads(
    session, users, viewer, state
) -> None:
    """The stored rows answer a page and its total as `list_runs` does, for every kind
    of reader in every state of the shared benchmark."""
    await _built_corpus(session, state)
    principal = VIEWERS[viewer]
    filters = RunFilters(include_purged=principal is not None)
    live, live_total = await _live(session, principal, filters, limit=500, offset=0)
    page, total = await read_runs(session, principal, filters, limit=500, offset=0)

    assert live and total == live_total
    assert _dump(page) == live


async def test_every_filter_sort_and_page_reads_as_rest_reads_it(
    session, users
) -> None:
    """Each filter, each sort in both directions and a page past the end read the same
    rows, in the same order, with the same total and count as the live queries."""
    ctx = await _built_corpus(session, "published")
    held = list(ctx.jobs.values())
    mismatches: list[str] = []
    for viewer, principal in VIEWERS.items():
        for name, case in _cases(ctx, held).items():
            filters = RunFilters(
                include_purged=principal is not None,
                **{k: v for k, v in case.items() if k not in PAGING},
            )
            page = {"limit": 500, "offset": 0} | {
                k: v for k, v in case.items() if k in PAGING
            }
            live, live_total = await _live(session, principal, filters, **page)
            read, total = await read_runs(session, principal, filters, **page)
            if (_dump(read), total) != (live, live_total):
                mismatches.append(f"{viewer}: {name} page")
            if await count_runs(session, principal, filters) != live_total:
                mismatches.append(f"{viewer}: {name} count")
    assert not mismatches


async def test_by_tasks_reads_the_runs_rest_reads_for_every_requested_task(
    session, users
) -> None:
    """Each requested task's newest graded runs and whether more follow, for every
    signed-in reader, a hidden task and an unknown id, over three pages."""
    ctx = await _built_corpus(session, "published")
    task_ids = list(dict.fromkeys(j.task_id for j in ctx.jobs.values() if j.task_id))
    task_ids.append(uuid4())
    read_any = False
    for principal in (p for p in VIEWERS.values() if p is not None):
        for limit, offset in ((1, 0), (1, 1), (50, 0)):
            live = await list_graded_runs_by_tasks(
                session, principal, task_ids=task_ids, limit=limit, offset=offset
            )
            read = await graded_runs_by_tasks(
                session, principal, task_ids=task_ids, limit=limit, offset=offset
            )
            expected = {
                task_id: (_dump(run_read(row, principal) for row in rows), more)
                for task_id, (rows, more) in live.items()
            }
            assert {t: (_dump(runs), more) for t, (runs, more) in read.items()} == (
                expected
            ), (principal.user_id, limit, offset)
            read_any |= any(rows for rows, _more in expected.values())
    assert read_any


async def test_a_judges_added_grade_is_no_run_by_tasks_either(session, users) -> None:
    """Another judge's grading of a run is listed by no read, so the stored by-tasks
    read, which has no row for it, answers what the live one answers."""
    (kept, kept_trial), (grade, _trial) = await _runs(session, 2)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == grade.job_id)
        .values(
            grading_purpose=ADDITIONAL_GRADING, retry_of_trial_id=kept_trial.trial_id
        )
    )
    await _stored(session)
    await stored.record_built_shape(session)
    principal = VIEWERS["operator"]
    task_ids = [kept.task_id]
    [(live, _more)] = (
        await list_graded_runs_by_tasks(session, principal, task_ids=task_ids, limit=10)
    ).values()
    [(read, _more)] = (
        await graded_runs_by_tasks(session, principal, task_ids=task_ids, limit=10)
    ).values()

    assert {row.job.job_id for row in live} <= {kept.job_id, grade.job_id}
    assert {run.job_id for run in read} == {row.job.job_id for row in live} - {
        grade.job_id
    }


async def test_a_count_is_read_live_and_logged_until_a_build_finishes(
    session, users, caplog
) -> None:
    """With no recorded build, or one of another shape, a count is the live queries' and
    names that it was; a finished build is counted from the rows with no such line."""
    made = await _runs(session, 2)
    await _stored(session)
    await session.execute(sa.delete(RunListRow))
    principal, filters = VIEWERS["operator"], RunFilters()
    live = await _live_total(session, principal, filters)

    async def counted_logged() -> tuple[int, str]:
        """A count and the lines the read logged."""
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=READS_LOG):
            total = await count_runs(session, principal, filters)
        return total, caplog.text

    total, log = await counted_logged()
    assert total == live == 2
    assert "run_list_live_read reason=building" in log
    session.add(RunListState(shape="sha256:older"))
    await session.flush()
    assert "reason=building" in (await counted_logged())[1]

    await stored.store_runs(session, [job.job_id for job, _trial in made])
    await stored.record_built_shape(session)
    total, log = await counted_logged()
    assert total == live
    assert "run_list_live_read" not in log


async def test_a_page_is_read_live_and_logged_until_a_build_finishes(
    session, users, caplog
) -> None:
    """With no recorded build, or one of another shape, a read is the live queries' and
    names that it was; a finished build is read from the rows with no such line."""
    await _runs(session, 2)
    await _stored(session)
    await session.execute(sa.delete(RunListRow))
    principal, filters = VIEWERS["operator"], RunFilters()
    live, live_total = await _live(session, principal, filters, limit=50, offset=0)

    async def read_logged() -> tuple[list[dict], int, str]:
        """A page and the lines the read logged."""
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=READS_LOG):
            page, total = await read_runs(
                session, principal, filters, limit=50, offset=0
            )
        return _dump(page), total, caplog.text

    page, total, log = await read_logged()
    assert (page, total) == (live, live_total) and len(live) == 2
    assert "run_list_live_read reason=building" in log
    session.add(RunListState(shape="sha256:older"))
    await session.flush()
    assert "reason=building" in (await read_logged())[2]

    await stored.store_runs(session, [UUID(row["job_id"]) for row in live])
    await _asked(session)  # as the pass deletes the asks it answers
    await stored.record_built_shape(session)
    page, total, log = await read_logged()
    assert (page, total) == (live, live_total)
    assert "run_list_live_read" not in log


async def test_a_build_is_recorded_only_once_no_listed_run_lacks_a_current_row(
    session, users
) -> None:
    """A run with no row, or a row of another shape, keeps the build unrecorded; the
    commit that leaves none records it, and a later run does not take it back."""
    (first, _t), (second, _u) = await _runs(session, 2)
    state = sa.select(RunListState.shape)
    await stored.record_built_shape(session)
    assert await session.scalar(state) is None

    await stored.store_runs(session, [first.job_id])
    await stored.record_built_shape(session)
    assert await session.scalar(state) is None

    await stored.store_runs(session, [second.job_id])
    await session.execute(
        sa.update(RunListRow)
        .where(RunListRow.job_id == second.job_id)
        .values(shape="sha256:older")
    )
    await stored.record_built_shape(session)
    assert await session.scalar(state) is None

    await stored.store_runs(session, [first.job_id, second.job_id])
    await session.execute(sa.update(RunListRow).values(shape=stored.SHAPE))
    await stored.record_built_shape(session)
    assert await session.scalar(state) == stored.SHAPE

    await _runs(session, 1)
    await stored.record_built_shape(session)
    assert await session.scalar(state) == stored.SHAPE


async def test_a_marker_of_an_older_shape_is_replaced_by_the_next_finished_build(
    session, users
) -> None:
    """After a deploy changes `SHAPE` the old marker holds until every row is rebuilt,
    and the build that finishes replaces it."""
    [(job, _trial)] = await _runs(session, 1)
    session.add(RunListState(shape="sha256:older"))
    await session.flush()
    await stored.record_built_shape(session)
    assert await session.scalar(sa.select(RunListState.shape)) == "sha256:older"

    await stored.store_runs(session, [job.job_id])
    await stored.record_built_shape(session)
    assert await session.scalar(sa.select(RunListState.shape)) == stored.SHAPE


async def test_the_consumer_records_the_build_at_a_pass_or_a_start_with_none_stale(
    session, users
) -> None:
    """Worker start asks for the stale rows and records no build while any is asked;
    the pass that answers them records it, and a start that finds none does."""
    await _runs(session, 2)
    factory, state = worker_sessions(session), sa.select(RunListState.shape)
    await _asked(session)

    await stored.ask_for_stale_rows(factory)
    assert len(await _asked(session)) == 2
    assert await session.scalar(state) is None

    await stored.ask_for_stale_rows(factory)
    assert await stored.drain_run_asks(factory) == (True, False)
    assert await session.scalar(state) == stored.SHAPE

    await session.execute(sa.delete(RunListState))
    await stored.ask_for_stale_rows(factory)
    assert await _asked(session) == set()
    assert await session.scalar(state) == stored.SHAPE


async def test_a_row_of_another_shape_is_read_live_and_named(
    session, users, caplog
) -> None:
    """A row written for another shape is read from the live queries and logged with the
    run and the reason; the rest of the page is still the stored rows'."""
    ctx = await _built_corpus(session, "published")
    stale = ctx.jobs["launched"].job_id
    await session.execute(
        sa.update(RunListRow)
        .where(RunListRow.job_id == stale)
        .values(shape="sha256:older")
    )
    principal, filters = VIEWERS["operator"], RunFilters(include_purged=True)
    live, live_total = await _live(session, principal, filters, limit=500, offset=0)

    with caplog.at_level(logging.WARNING, logger=READS_LOG):
        page, total = await read_runs(session, principal, filters, limit=500, offset=0)

    assert (_dump(page), total) == (live, live_total)
    assert [r.message for r in caplog.records] == [
        f"run_list_live_read job={stale} reason=shape"
    ]


async def test_a_row_the_schema_no_longer_reads_is_read_live_and_named(
    session, users, caplog
) -> None:
    """A row that no longer validates as a `RunRead` is read live, never an error."""
    ctx = await _built_corpus(session, "published")
    broken = ctx.jobs["launched"].job_id
    await session.execute(
        sa.update(RunListRow)
        .where(RunListRow.job_id == broken)
        .values(row=RunListRow.row.op("-")("kind"))
    )
    principal, filters = VIEWERS["operator"], RunFilters(include_purged=True)
    live, live_total = await _live(session, principal, filters, limit=500, offset=0)

    with caplog.at_level(logging.WARNING, logger=READS_LOG):
        page, total = await read_runs(session, principal, filters, limit=500, offset=0)

    assert (_dump(page), total) == (live, live_total)
    assert [r.message for r in caplog.records] == [
        f"run_list_live_read job={broken} reason=schema"
    ]


async def test_retry_access_is_computed_per_request_and_never_stored(
    client, session, users
) -> None:
    """The stored row holds `can_retry_agent` False for everyone; a read from it says
    True to the submitter of a task they may run now and follows a downgrade with no
    row rewritten."""
    benchmark_id, tasks = await _benchmark_with_forks(session, client, 1)
    task = tasks[0]
    task.archive_digest = task.digest
    grant = await _grant(session, benchmark_id, True)
    created = await client.post(
        "/jobs",
        headers=as_user(STRANGER),
        json={"task_id": str(task.task_id), "agents": ["nop"]},
    )
    assert created.status_code == 202, created.text
    job_id = created.json()["job_id"]
    await _stored(session)
    await stored.record_built_shape(session)
    row = await session.scalar(
        sa.select(RunListRow.row).where(RunListRow.job_id == UUID(job_id))
    )
    assert row["can_retry_agent"] is False

    async def capability(user: str) -> bool:
        """What *user*'s read of `GET /runs` says about retrying the run."""
        async with _counted(session) as seen:
            response = await client.get("/runs", headers=as_user(user))
        assert response.status_code == 200, response.text
        assert any("run_list_rows" in sql for sql in seen)
        item = next(i for i in response.json()["items"] if i["job_id"] == job_id)
        return item["can_retry_agent"]

    assert await capability(STRANGER) is True
    assert await capability(ADMIN) is False
    grant.can_edit = False
    await session.flush()
    assert await capability(STRANGER) is False


@pytest.mark.usefixtures("visitors")
@pytest.mark.parametrize("who", list(HEADERS))
@pytest.mark.parametrize("path", list(BUDGET))
async def test_a_runs_read_stays_inside_its_statement_budget(
    client, session, users, who, path
) -> None:
    """After the caller is authenticated a read sends at most six statements, a count
    four, whoever asks (it sent nineteen for an operator's page before)."""
    await _built_corpus(session, "published")
    if who == "visitor" and path == "/runs/active":
        pytest.skip("a visitor has no runs in flight to read")
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    async with _counted(session) as seen:
        response = await client.get(path, headers=HEADERS[who])
    assert response.status_code == 200, response.text
    read = _read_by_the_route(seen)
    assert len(read) <= BUDGET[path], "\n".join(read)


@pytest.mark.usefixtures("visitors")
async def test_a_signed_out_page_checks_no_completion_at_read(
    client, session, users, monkeypatch
) -> None:
    """The stored row holds whether a run is graded, so a visitor's list reads no trials
    or job totals (`completed_graded_run`) outside `withheld_runs`' asked-run check."""
    await _built_corpus(session, "published")
    session.info["score_projector"] = False  # the harness's drain reads trials too
    none_withheld = sa.select(RunListRow.job_id).where(sa.false())
    monkeypatch.setattr(run_list_reads, "withheld_runs", lambda *_: none_withheld)
    async with _counted(session) as seen:
        response = await client.get("/runs")
    assert response.status_code == 200 and response.json()["items"]
    assert not [sql for sql in seen if "n_total_trials" in sql or "FROM trials" in sql]


@pytest.mark.usefixtures("visitors")
@pytest.mark.parametrize("who", list(HEADERS))
async def test_the_routes_answer_the_same_from_stored_rows_as_from_live_queries(
    client, session, users, who
) -> None:
    """Each route's body is the same whether the stored rows or the live queries answer
    it, so a deploy that finishes a build changes nothing a caller reads."""
    session.info["score_projector"] = False  # the harness's drain moves rows read live
    ctx = await _built_corpus(session, "published")
    task_ids = list(
        dict.fromkeys(str(j.task_id) for j in ctx.jobs.values() if j.task_id)
    )
    gets = [
        "/runs?include_purged=true",
        "/runs?sort=reward&order=asc&limit=3&offset=2",
        "/runs?status=failed&status=running",
        "/runs?graded_only=true&q=" + ctx.task.name,
        "/runs/count",
        "/runs/count?include_purged=true",
        "/runs/count?status=succeeded",
        "/runs/count?status=failed&status=running",
        "/runs/active",
    ]
    bodies = [
        {"task_ids": task_ids, "limit": 2},
        {"task_ids": task_ids[:1], "offset": 1},
    ]
    answers: dict[bool, dict[str, tuple[int, Any]]] = {}
    for built in (False, True):
        if built:
            await stored.record_built_shape(session)
        else:
            await _unbuilt(session)
        answered: dict[str, tuple[int, Any]] = {}
        for path in gets:
            response = await client.get(path, headers=HEADERS[who])
            answered[path] = (response.status_code, response.json())
        for body in bodies:
            response = await client.post(
                "/runs/by-tasks", json=body, headers=HEADERS[who]
            )
            answered[f"by-tasks {body['task_ids']}"] = (
                response.status_code,
                response.json(),
            )
        answers[built] = answered

    for path, answer in answers[True].items():
        assert answer == answers[False][path], path
    assert any(status == 200 and body for status, body in answers[True].values())


@pytest.mark.usefixtures("visitors")
async def test_a_count_is_the_total_of_the_page_it_counts(
    client, session, users
) -> None:
    """`GET /runs/count` answers the `total` of `GET /runs` for the same filters, and a
    filter a caller may not use is refused as it is there."""
    await _built_corpus(session, "published")
    headers = HEADERS["operator"]
    for query in ("", "?status=failed", "?include_purged=true", "?q=no-such-run"):
        page = (await client.get(f"/runs{query}", headers=headers)).json()
        count = (await client.get(f"/runs/count{query}", headers=headers)).json()
        assert count == {"total": page["total"]}, query
    custom = f"?custom_benchmark={uuid4()}"
    assert (await client.get(f"/runs/count{custom}")).status_code == 401
    assert (
        await client.get(f"/runs/count{custom}", headers=headers)
    ).status_code == 404
    both = f"?custom_benchmark={uuid4()}&dataset={uuid4()}"
    assert (await client.get(f"/runs/count{both}", headers=headers)).status_code == (
        await client.get(f"/runs{both}", headers=headers)
    ).status_code


async def test_the_count_takes_the_filters_the_list_takes(api_app) -> None:
    """`GET /runs` and `GET /runs/count` both take their filters through `run_filters`;
    the two lists, with their types and descriptions, must not drift."""
    paths = api_app.openapi()["paths"]

    def filters(path: str) -> dict[str, Any]:
        """The query parameters of *path*'s GET, less the page and sort ones."""
        return {
            p["name"]: p
            for p in paths[path]["get"]["parameters"]
            if p["name"] not in {"sort", "order", "limit", "offset"}
        }

    assert filters("/runs/count") == filters("/runs")
    assert len(filters("/runs/count")) == 12


async def _counts(session, task_id, principals: dict[str, Any]) -> dict[str, int]:
    """Each reader's stored count of *task_id*'s runs, with the build recorded."""
    assert await session.scalar(sa.select(RunListState.shape)) == stored.SHAPE
    filters = RunFilters(task_id=task_id)
    return {
        name: await count_runs(session, principal, filters)
        for name, principal in principals.items()
    }


async def _live_counts(session, task_id, principals: dict[str, Any]) -> dict[str, int]:
    """Each reader's live total of *task_id*'s runs."""
    filters = RunFilters(task_id=task_id)
    return {
        name: await _live_total(session, principal, filters)
        for name, principal in principals.items()
    }


async def test_a_task_gone_private_is_not_counted_for_a_non_owner_until_the_pass(
    session, users
) -> None:
    """While the ask waits the run still holds the signed-in key, yet a non-owner is not
    counted it; its submitter is, and after the pass both match the live totals."""
    _job, _trial, task = await _public_run(session, owner_only=True)
    readers = {"non-owner": NON_OWNER, "submitter": SUBMITTER}
    assert await _counts(session, task.task_id, readers) == {
        "non-owner": 1,
        "submitter": 1,
    }

    task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    assert await _waiting(session)
    assert await _counts(session, task.task_id, readers) == {
        "non-owner": 0,
        "submitter": 1,
    }
    await _answer_asks(session)
    assert await _counts(session, task.task_id, readers) == await _live_counts(
        session, task.task_id, readers
    )


@pytest.mark.parametrize("narrowing", ["purged", "task private"])
async def test_a_visitor_is_not_counted_a_run_it_no_longer_reads(
    session, users, narrowing
) -> None:
    """A purge or a task gone private leaves the run holding `audience:public` until the
    pass, and the visitor is not counted it meanwhile or after."""
    job, _trial, task = await _public_run(session)
    visitor = {"visitor": None}
    assert await _counts(session, task.task_id, visitor) == {"visitor": 1}

    if narrowing == "purged":
        job.purged_at = datetime.now(UTC)
    else:
        task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    assert await _waiting(session)
    assert await _counts(session, task.task_id, visitor) == {"visitor": 0}
    await _answer_asks(session)
    assert await _counts(session, task.task_id, visitor) == {"visitor": 0}


async def test_a_trial_turned_owner_only_is_counted_for_no_one_until_the_pass(
    session, users
) -> None:
    """The row still shows the trial's reward to every reader, so no reader is counted
    the run while the ask waits; the pass brings each count back to the live total."""
    _job, trial, task = await _public_run(session)
    before = await _counts(session, task.task_id, VIEWERS)
    assert all(before.values()), before

    trial.owner_only = True
    await session.flush()

    assert await _waiting(session)
    assert await _counts(session, task.task_id, VIEWERS) == dict.fromkeys(VIEWERS, 0)
    await _answer_asks(session)
    after = await _counts(session, task.task_id, VIEWERS)
    assert after == await _live_counts(session, task.task_id, VIEWERS)
    assert all(after.values()), after


async def _route_items(client, route: str, task_ids: list[str]) -> list[dict[str, Any]]:
    """The runs *route* answers an operator, as the wire sends them."""
    if route == "/runs/by-tasks":
        response = await client.post(
            route, json={"task_ids": task_ids, "limit": 50}, headers=HEADERS["operator"]
        )
        assert response.status_code == 200, response.text
        return [run for page in response.json()["tasks"] for run in page["items"]]
    response = await client.get(route, headers=HEADERS["operator"])
    assert response.status_code == 200, response.text
    return response.json()["items"]


@pytest.mark.parametrize("route", ["/runs", "/runs/active", "/runs/by-tasks"])
async def test_a_run_whose_ask_waits_is_read_live_on_each_stored_route(
    client, session, users, caplog, route
) -> None:
    """A write after the pass leaves the run's row older than the run until the next
    pass, so each route reads that run live and names it, never its row."""
    session.info["score_projector"] = False  # the harness's drain would add its asks
    ctx = await _built_corpus(session, "published")
    task_ids = list(
        dict.fromkeys(str(j.task_id) for j in ctx.jobs.values() if j.task_id)
    )
    first, *_rest = await _route_items(client, route, task_ids)
    job_id = UUID(first["job_id"])
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job_id)
        .values(estimated_usd=(first["estimated_usd"] or 0) + 1.25)
    )
    assert job_id in await _waiting(session)
    [live] = _dump(
        (await live_run_reads(session, VIEWERS["operator"], [job_id])).values()
    )
    assert live["estimated_usd"] != first["estimated_usd"], (
        "the premise: the row is old"
    )

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=READS_LOG):
        items = await _route_items(client, route, task_ids)

    # By-tasks lists a run under each requested task its family covers.
    found = [run for run in items if run["job_id"] == str(job_id)]
    assert found and all(run == live for run in found)
    assert f"run_list_live_read job={job_id} reason=asked" in caplog.text
