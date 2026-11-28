"""REST pages from the stored run rows: the page and the by-tasks read equal the live
reads for every kind of reader, in a handful of statements."""

from __future__ import annotations

import itertools
import logging
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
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
from test_runs_surface import visitors  # noqa: F401 -- a fixture

from ge_api.db.tables import JobSubmission, RunListRow, RunListState, Trial
from ge_api.db.tables.jobs import ADDITIONAL_GRADING
from ge_api.routers.runs import _encode_active_cursor
from ge_api.schemas import RunRead
from ge_api.services import run_list_reads
from ge_api.services import run_list_rows as stored
from ge_api.services import runs as live_runs
from ge_api.services.run_list_reads import RunFilters, graded_runs_by_tasks, read_runs
from ge_api.services.runs import (
    RunSort,
    SortOrder,
    list_graded_runs_by_tasks,
    list_runs,
    run_read,
)
from ge_api.testing import as_user, plan_modes_seen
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
BUDGET = {"/runs": 6, "/runs/active": 6, "/runs/by-tasks": 11}
PAGING = {"sort", "order", "limit", "offset"}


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
    rows, total = await list_runs(session, principal, filters, **page)
    return _dump(run_read(row, principal) for row in rows), total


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
    rows, in the same order, with the same total as the live queries."""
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
                mismatches.append(f"{viewer}: {name}")
    assert not mismatches


async def test_a_benchmark_filter_key_does_not_grant_rest_run_visibility(
    session, client, users
) -> None:
    """A View grant on a benchmark filters its runs, but does not expose an
    unrelated private-task run outside a shared evaluation group."""
    benchmark_id, (task,) = await _benchmark_with_forks(session, client, 1)
    await _grant(session, benchmark_id, False)
    job = await _run(session, task, status=RunStatus.SUCCEEDED, submitted_by=OWNER)
    own_job = await _run(
        session, task, status=RunStatus.SUCCEEDED, submitted_by=STRANGER
    )
    await stored.store_runs(session, [job.job_id, own_job.job_id])
    await _asked(session)
    await stored.record_built_shape(session)

    principal = VIEWERS["benchmark grantee"]
    assert f"cb:{benchmark_id}" in await run_list_reads.viewer_run_keys(
        session, principal
    )
    filters = RunFilters(include_purged=True)
    live, _ = await _live(session, principal, filters, limit=50, offset=0)
    page, _ = await read_runs(session, principal, filters, limit=50, offset=0)
    benchmark_filter = RunFilters(
        include_purged=True, custom_benchmark_id=UUID(str(benchmark_id))
    )
    live_filtered, _ = await _live(
        session, principal, benchmark_filter, limit=50, offset=0
    )
    page_filtered, _ = await read_runs(
        session, principal, benchmark_filter, limit=50, offset=0
    )

    assert str(job.job_id) not in {row["job_id"] for row in live}
    assert {row["job_id"] for row in live} == {str(own_job.job_id)}
    assert _dump(page) == live
    assert _dump(page_filtered) == live_filtered
    assert {row["job_id"] for row in _dump(page_filtered)} == {str(own_job.job_id)}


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

    assert {row.job.job_id for row in live} == {kept.job_id}
    assert {run.job_id for run in read} == {kept.job_id}


async def test_a_page_is_read_live_and_logged_until_a_build_finishes(
    session, users, caplog
) -> None:
    """With no recorded build, or one of another shape, a read is the live queries' and
    names that it was; a finished build is read from the rows with no such line."""
    await _runs(session, 2)
    await _stored(session)
    # `_stored` runs the pass, which records the build in `RunListState`; drop that too.
    await session.execute(sa.delete(RunListRow))
    await session.execute(sa.delete(RunListState))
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


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"shape": "sha256:older"}, "shape"),
        ({"row": RunListRow.row.op("-")("kind")}, "schema"),
        ({"row": RunListRow.row.op("-")("trial_rewards")}, "schema"),
    ],
    ids=["another shape", "no longer a RunRead", "no reward map"],
)
async def test_a_row_that_cannot_serve_is_read_live_and_named(
    session, users, caplog, change, reason
) -> None:
    """A row of another shape, one that no longer validates as a `RunRead` and one with
    no reward map are read live and logged by run; the rest of the page is the rows'."""
    ctx = await _built_corpus(session, "published")
    stale = ctx.jobs["launched"].job_id
    await session.execute(
        sa.update(RunListRow).where(RunListRow.job_id == stale).values(**change)
    )
    principal, filters = VIEWERS["operator"], RunFilters(include_purged=True)
    live, live_total = await _live(session, principal, filters, limit=500, offset=0)

    caplog.clear()  # the setup's pass logs its rebuild asks
    with caplog.at_level(logging.WARNING, logger=READS_LOG):
        page, total = await read_runs(session, principal, filters, limit=500, offset=0)

    assert (_dump(page), total) == (live, live_total)
    assert [r.message for r in caplog.records] == [
        f"run_list_live_read job={stale} reason={reason}"
    ]


async def test_a_row_read_live_keeps_an_owner_only_trial_from_other_readers(
    session, users
) -> None:
    """A row that cannot serve is read live as `list_runs` reads it for each reader, so
    an owner-only trial's reward stays off the pages of readers who may not see it."""
    ctx = await _built_corpus(session, "published")
    job_id = ctx.jobs["owner-only trial"].job_id
    trial_id = await session.scalar(
        sa.select(Trial.trial_id).where(Trial.job_id == job_id)
    )
    await session.execute(
        sa.update(RunListRow)
        .where(RunListRow.job_id == job_id)
        .values(row=RunListRow.row.op("-")("kind"))
    )
    hidden_from = []
    for name, principal in VIEWERS.items():
        filters = RunFilters(include_purged=principal is not None)
        live, live_total = await _live(session, principal, filters, limit=500, offset=0)
        page, total = await read_runs(session, principal, filters, limit=500, offset=0)
        assert (_dump(page), total) == (live, live_total), name
        read = next((r for r in _dump(page) if r["job_id"] == str(job_id)), None)
        if read is not None and str(trial_id) not in read["trial_rewards"]:
            hidden_from.append(name)
    assert hidden_from, "the premise: a reader lists the run but not the trial"


async def test_retry_access_is_computed_per_request_and_never_stored(
    client, session, users
) -> None:
    """The stored row holds `can_retry_agent` False for everyone; a read says True to
    the submitter of a task they may run now and follows a downgrade with no rewrite."""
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
    await _asked(session)  # as the pass deletes the asks it answers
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
        assert any("FROM run_list_rows" in sql for sql in seen)
        item = next(i for i in response.json()["items"] if i["job_id"] == job_id)
        return item["can_retry_agent"]

    assert await capability(STRANGER) is True
    assert await capability(ADMIN) is False
    grant.can_edit = False
    await session.flush()
    assert await capability(STRANGER) is False


@pytest.mark.parametrize("sort", list(RunSort))
@pytest.mark.parametrize("order", list(SortOrder))
def test_the_stored_pages_order_by_the_live_orders_one_policy(sort, order) -> None:
    """The stored page orders by `runs._order_by` over the row's columns: the sort
    column nulls last in the asked direction, then `job_id` descending."""
    stored = SimpleNamespace(
        submitted_at=sa.column("s"),
        status_rank=sa.column("r"),
        best_reward=sa.column("b"),
        job_id=sa.column("j"),
    )
    column = {RunSort.SUBMITTED_AT: "s", RunSort.STATUS: "r", RunSort.REWARD: "b"}
    direction = "ASC" if order is SortOrder.ASC else "DESC"
    assert run_list_reads._order_by is live_runs._order_by
    clauses = [str(c) for c in run_list_reads._order(sort, order, stored)]
    assert clauses == [f"{column[sort]} {direction} NULLS LAST", "j DESC"]


@pytest.mark.usefixtures("visitors")
@pytest.mark.parametrize("who", list(HEADERS))
@pytest.mark.parametrize("path", list(BUDGET))
async def test_a_runs_read_stays_inside_its_statement_budget(
    client, session, users, who, path
) -> None:
    """After the caller is authenticated a page sends at most six statements and
    by-tasks eleven, however many tasks it names, whoever asks."""
    ctx = await _built_corpus(session, "published")
    if who == "visitor" and path == "/runs/active":
        pytest.skip("a visitor has no runs in flight to read")
    if who == "visitor" and path == "/runs/by-tasks":
        pytest.skip("by-tasks answers a signed-in reader only")
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    async with _counted(session) as seen:
        if (
            path == "/runs/by-tasks"
        ):  # every task of the corpus: the cost must not follow
            task_ids = {str(j.task_id) for j in ctx.jobs.values() if j.task_id}
            response = await client.post(
                path,
                json={"task_ids": sorted(task_ids), "limit": 50},
                headers=HEADERS[who],
            )
        else:
            response = await client.get(path, headers=HEADERS[who])
    assert response.status_code == 200, response.text
    read = _read_by_the_route(seen)
    assert len(read) <= BUDGET[path], "\n".join(read)


@pytest.mark.usefixtures("visitors")
async def test_the_by_tasks_page_statement_is_planned_generically(
    client, session, users
) -> None:
    """Its custom plan scans every stored run once per asked task, so it runs under the
    generic plan from its first execution."""
    ctx = await _built_corpus(session, "published")
    session.info["score_projector"] = False
    task_ids = sorted({str(j.task_id) for j in ctx.jobs.values() if j.task_id})
    with plan_modes_seen(session, "candidate_runs") as modes:
        response = await client.post(
            "/runs/by-tasks",
            json={"task_ids": task_ids, "limit": 50},
            headers=HEADERS["owner"],
        )
    assert response.status_code == 200, response.text
    assert modes == ["force_generic_plan"]
    assert await session.scalar(sa.text("SHOW plan_cache_mode")) == "auto"


@pytest.mark.usefixtures("visitors")
async def test_a_signed_out_page_checks_no_completion_at_read(
    client, session, users, monkeypatch
) -> None:
    """The stored row holds whether a run is graded, so a visitor's list reads no trials
    or job totals (`completed_graded_run`) outside the checks over asked runs."""
    await _built_corpus(session, "published")
    session.info["score_projector"] = False  # the harness's drain reads trials too
    none_withheld = sa.select(RunListRow.job_id).where(sa.false())
    monkeypatch.setattr(run_list_reads, "withheld_runs", lambda *_: none_withheld)
    monkeypatch.setattr(run_list_reads, "_moving", lambda *_: sa.false())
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


async def _running(session, minutes: list[int]) -> list[JobSubmission]:
    """One running run per entry of *minutes*, submitted by OWNER that many minutes
    after a fixed start, all on one task of a published dataset."""
    dataset = await _publication(
        session, name="runs-active-cursor", seed="runs-active-cursor", task_count=1
    )
    task = await _member(session, dataset, ordinal=0, seed="runs-active-cursor")
    start = datetime(2026, 11, 1, tzinfo=UTC)
    jobs = []
    for minute in minutes:
        job = await _run(session, task, status=RunStatus.RUNNING, submitted_by=OWNER)
        job.submitted_at = start + timedelta(minutes=minute)
        jobs.append(job)
    await session.flush()
    return jobs


async def _set_built(session, built: bool) -> None:
    """Store every run and record the build, or forget it, as the worker leaves them."""
    if built:
        await _stored(session)
        await _asked(session)
        await stored.record_built_shape(session)
    else:
        await _unbuilt(session)


@pytest.mark.parametrize("built", [False, True])
async def test_a_cursor_pages_on_past_a_run_that_finished_between_two_reads(
    client, session, users, built
) -> None:
    """Three runs in flight, two to a page; the first finishes between the reads.
    The cursor carries the second read past it; an offset starts one row too far."""
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    newest, middle, oldest = await _running(session, [2, 1, 0])
    await _set_built(session, built)
    first = await client.get(
        "/runs/active", params={"limit": 2}, headers=HEADERS["owner"]
    )
    assert first.status_code == 200, first.text
    read_one = first.json()["items"]
    assert [run["job_id"] for run in read_one] == [
        str(newest.job_id),
        str(middle.job_id),
    ]
    newest.status = RunStatus.SUCCEEDED
    await session.flush()
    if built:
        await _stored(session)
    second = await client.get(
        "/runs/active",
        params={"limit": 2, "cursor": first.json()["next_cursor"]},
        headers=HEADERS["owner"],
    )
    assert second.status_code == 200, second.text
    assert [run["job_id"] for run in second.json()["items"]] == [str(oldest.job_id)]
    assert second.json()["next_cursor"] is None


@pytest.mark.parametrize("built", [False, True])
async def test_runs_sharing_a_submit_time_are_each_listed_once_across_pages(
    client, session, users, built
) -> None:
    """Two runs share a submit minute, one run to a page. The cursor's time and job id
    together place the second, so the walk lists each run once, in the route's order."""
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    jobs = await _running(session, [1, 1, 0])
    await _set_built(session, built)
    expected = sorted(
        jobs, key=lambda job: (job.submitted_at, job.job_id), reverse=True
    )
    listed: list[str] = []
    params: dict[str, str] = {"limit": "1"}
    for _ in range(
        len(jobs) + 1
    ):  # one more than the runs, so a walk that never ends fails
        response = await client.get(
            "/runs/active", params=params, headers=HEADERS["owner"]
        )
        assert response.status_code == 200, response.text
        body = response.json()
        listed.extend(run["job_id"] for run in body["items"])
        if body["next_cursor"] is None:
            break
        params = {"limit": "1", "cursor": body["next_cursor"]}
    assert listed == [str(job.job_id) for job in expected]


@pytest.mark.parametrize("built", [False, True])
async def test_a_full_page_carries_a_cursor_and_the_page_it_starts_ends_the_walk(
    client, session, users, built
) -> None:
    """Two runs and a page of two: the page is full, so it carries a cursor. The page
    that cursor starts is empty and carries none."""
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    await _running(session, [1, 0])
    await _set_built(session, built)
    first = await client.get(
        "/runs/active", params={"limit": 2}, headers=HEADERS["owner"]
    )
    assert first.status_code == 200, first.text
    assert first.json()["next_cursor"] is not None
    second = await client.get(
        "/runs/active",
        params={"limit": 2, "cursor": first.json()["next_cursor"]},
        headers=HEADERS["owner"],
    )
    assert second.status_code == 200, second.text
    assert second.json()["items"] == []
    assert second.json()["next_cursor"] is None


async def test_a_finish_between_count_and_page_drops_out_and_the_walk_goes_on(
    client, session, users, monkeypatch
) -> None:
    """An ask lands after the count, so the page re-reads and drops the newest run.
    The page comes back short yet names a next page, so the walk goes on past it."""
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    newest, middle, oldest = await _running(session, [2, 1, 0])
    await _set_built(session, True)
    counted = run_list_reads._stored_count

    async def count_then_finish(session_, viewer, filters):
        """The count as it stood, then the newest run finishing before the page."""
        total = await counted(session_, viewer, filters)
        newest.status = RunStatus.SUCCEEDED
        await session_.flush()
        return total

    monkeypatch.setattr(run_list_reads, "_stored_count", count_then_finish)
    first = await client.get(
        "/runs/active", params={"limit": 2}, headers=HEADERS["owner"]
    )
    assert first.status_code == 200, first.text
    assert [run["job_id"] for run in first.json()["items"]] == [str(middle.job_id)]
    assert first.json()["next_cursor"] is not None
    second = await client.get(
        "/runs/active",
        params={"limit": 2, "cursor": first.json()["next_cursor"]},
        headers=HEADERS["owner"],
    )
    assert [run["job_id"] for run in second.json()["items"]] == [str(oldest.job_id)]
    assert second.json()["next_cursor"] is None


@pytest.mark.parametrize("cursor", ["not a cursor!", "é"])
async def test_a_cursor_that_does_not_decode_is_a_422(
    client, session, users, cursor
) -> None:
    """An opaque cursor that does not decode is refused, not read as the first page."""
    response = await client.get(
        "/runs/active", params={"cursor": cursor}, headers=HEADERS["owner"]
    )
    assert response.status_code == 422, response.text


async def test_a_cursor_with_an_offset_is_a_422(client, session, users) -> None:
    """A cursor starts its own page, so an offset cannot be given with one."""
    cursor = _encode_active_cursor((datetime(2026, 11, 1, tzinfo=UTC), uuid4()))
    response = await client.get(
        "/runs/active",
        params={"cursor": cursor, "offset": 1},
        headers=HEADERS["owner"],
    )
    assert response.status_code == 422, response.text


async def test_a_cursor_pages_only_the_submit_time_order(session) -> None:
    """A cursor names a submit time and job id, so it cannot page any other order."""
    with pytest.raises(ValueError):
        await run_list_reads.read_runs_page(
            session,
            None,
            RunFilters(),
            sort=RunSort.REWARD,
            limit=2,
            offset=0,
            after=(datetime(2026, 11, 1, tzinfo=UTC), uuid4()),
        )
