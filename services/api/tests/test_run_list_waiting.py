"""REST pages while a run's ask waits: a withheld row is left out, a page whose asked
runs the live rule lists otherwise is read live, and an asked row is read live."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_custom_benchmark_rounds_api import _benchmark, _group
from test_custom_benchmark_rounds_api import _trial as _graded_trial
from test_dataset_reads_api import CURATOR, _member, _publication, _run
from test_fork_run_returns import _fork
from test_fork_run_returns import _scored as _scored_fork
from test_run_audience_keys import VIEWERS
from test_run_holds import _filters, _keys, _zero_keys
from test_run_list_pages import (
    HEADERS,
    READS_LOG,
    _built_corpus,
    _dump,
    _live,
)
from test_run_list_rows import _asked, _runs, _stored
from test_run_withheld import NON_OWNER, SUBMITTER, _answer_asks, _public_run
from test_run_withheld import _asked as _waiting

from ge_api.db.tables import JobSubmission, RunListHold
from ge_api.services import run_list_reads
from ge_api.services import run_list_rows as stored
from ge_api.services.run_list_reads import RunFilters, graded_runs_by_tasks, read_runs
from ge_api.services.runs import list_graded_runs_by_tasks, live_run_reads, run_read
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus

PENDING_READ = "run_list_live_read reason=pending"
SIGNED_IN = [p for p in VIEWERS.values() if p is not None]


async def _page_ids(session, principal, task_id) -> set[UUID]:
    """The runs of *task_id* that *principal*'s stored page lists."""
    page, _total = await read_runs(
        session, principal, RunFilters(task_id=task_id), limit=50, offset=0
    )
    return {run.job_id for run in page}


async def _live_page_ids(session, principal, task_id) -> set[UUID]:
    """The runs of *task_id* that the live queries list *principal*."""
    live, _total = await _live(
        session, principal, RunFilters(task_id=task_id), limit=50, offset=0
    )
    return {UUID(run["job_id"]) for run in live}


async def _same_page(
    session, principal, filters: RunFilters, caplog, limit: int = 500
) -> list[dict]:
    """*principal*'s page under *filters*, asserted equal to the live one, page and
    total, and logged as read live; the live page."""
    live, live_total = await _live(session, principal, filters, limit=limit, offset=0)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=READS_LOG):
        page, total = await read_runs(
            session, principal, filters, limit=limit, offset=0
        )
    assert (_dump(page), total) == (live, live_total)
    assert PENDING_READ in caplog.text
    return live


async def test_a_page_leaves_out_a_task_gone_private_for_a_non_owner_until_the_pass(
    session, users
) -> None:
    """Every page omits a held run until the pass; after it, each page is live."""
    job, _trial, task = await _public_run(session, owner_only=True)
    readers = {"non-owner": NON_OWNER, "submitter": SUBMITTER}
    for reader in readers.values():
        assert await _page_ids(session, reader, task.task_id) == {job.job_id}

    task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    assert await _waiting(session)
    assert await _page_ids(session, NON_OWNER, task.task_id) == set()
    assert await _page_ids(session, SUBMITTER, task.task_id) == set()
    await _answer_asks(session)
    for reader in readers.values():
        assert await _page_ids(session, reader, task.task_id) == (
            await _live_page_ids(session, reader, task.task_id)
        )


@pytest.mark.parametrize("narrowing", ["purged", "task private"])
async def test_a_page_leaves_out_a_run_a_visitor_no_longer_reads(
    session, users, narrowing
) -> None:
    """A purge or a task gone private leaves the run holding `audience:public` until the
    pass, and the visitor's page omits it meanwhile and after."""
    job, _trial, task = await _public_run(session)
    assert await _page_ids(session, None, task.task_id) == {job.job_id}

    if narrowing == "purged":
        job.purged_at = datetime.now(UTC)
    else:
        task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    assert await _waiting(session)
    assert await _page_ids(session, None, task.task_id) == set()
    await _answer_asks(session)
    assert await _page_ids(session, None, task.task_id) == set()


async def test_a_trial_turned_owner_only_stays_off_every_page_until_the_pass(
    session, users
) -> None:
    """Every page omits the held row until the pass; afterward reward access is live."""
    _job, trial, task = await _public_run(session)
    trial.owner_only = True
    await session.flush()

    assert await _waiting(session)
    rewards: dict[Any, bool] = {}
    for _name, principal in VIEWERS.items():
        assert await _page_ids(session, principal, task.task_id) == set()
    await _answer_asks(session)
    for name, principal in VIEWERS.items():
        assert await _page_ids(session, principal, task.task_id) == (
            await _live_page_ids(session, principal, task.task_id)
        )
        page = await read_runs(
            session, principal, RunFilters(task_id=task.task_id), limit=50, offset=0
        )
        rewards[name] = any(
            str(trial.trial_id) in read["trial_rewards"] for read in _dump(page[0])
        )
    assert rewards["benchmark owner"] and not rewards["visitor"]
    assert not rewards["grant-less account"], rewards


async def _by_tasks(session, principal, task_ids, **page) -> dict[UUID, Any]:
    """Each task's stored by-tasks runs as the wire sends them, and if more follow."""
    read = await graded_runs_by_tasks(session, principal, task_ids=task_ids, **page)
    return {task_id: (_dump(runs), more) for task_id, (runs, more) in read.items()}


async def _live_by_tasks(session, principal, task_ids, **page) -> dict[UUID, Any]:
    """Each task's live by-tasks runs as the wire sends them, and if more follow."""
    live = await list_graded_runs_by_tasks(
        session, principal, task_ids=task_ids, **page
    )
    return {
        task_id: (_dump(run_read(row, principal) for row in rows), more)
        for task_id, (rows, more) in live.items()
    }


async def test_by_tasks_omits_a_trial_turned_owner_only_until_the_pass(
    session, users
) -> None:
    """While the ask waits no reader is served the row holding the trial's reward, and
    each by-tasks read omits it; after the pass each read is live."""
    _job, trial, task = await _public_run(session)
    trial.owner_only = True
    await session.flush()

    assert await _waiting(session)
    for principal in SIGNED_IN:
        page = await _by_tasks(session, principal, [task.task_id], limit=50)
        assert page[task.task_id][0] == []
    await _answer_asks(session)
    for principal in SIGNED_IN:
        assert await _by_tasks(session, principal, [task.task_id], limit=50) == (
            await _live_by_tasks(session, principal, [task.task_id], limit=50)
        ), principal.user_id


@pytest.mark.parametrize("include_purged", [False, True])
async def test_a_run_purged_while_its_ask_waits_stays_absent_until_the_pass(
    session, users, caplog, include_purged
) -> None:
    """A hold hides a purged run from every viewer until its ask is consumed, and
    keeps only the keys a filter reads."""
    session.info["score_projector"] = False  # the harness's drain would add its asks
    ctx = await _built_corpus(session, "published")
    purged = ctx.jobs["dataset run failed"]
    principal = VIEWERS["operator"]
    before = await _keys(session, purged.job_id)
    assert _filters(before)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == purged.job_id)
        .values(purged_at=datetime.now(UTC))
    )
    assert purged.job_id in await _waiting(session)
    assert purged.job_id in set(await session.scalars(sa.select(RunListHold.job_id)))
    filters = RunFilters(include_purged=include_purged)
    held = await _keys(session, purged.job_id)
    for viewer, reader in VIEWERS.items():
        assert not held & await _zero_keys(session, reader), viewer
        page, _total = await read_runs(session, reader, filters, limit=500, offset=0)
        assert purged.job_id not in {run.job_id for run in page}, viewer
    assert held == _filters(before)

    live, live_total = await _live(session, principal, filters, limit=500, offset=0)
    page, total = await read_runs(session, principal, filters, limit=500, offset=0)
    assert (_dump(page), total) == (live, live_total)
    assert purged.job_id not in {UUID(run["job_id"]) for run in live}
    if not include_purged:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=READS_LOG):
            page, total = await read_runs(
                session, principal, filters, limit=500, offset=0
            )
        assert PENDING_READ not in caplog.text

    await _answer_asks(session)
    page, _total = await read_runs(session, principal, filters, limit=500, offset=0)
    assert (purged.job_id in {run.job_id for run in page}) is include_purged


@pytest.mark.parametrize("route", ["/runs", "/runs/active"])
async def test_a_run_submitted_after_the_build_is_listed_before_its_row_is_written(
    client, session, users, caplog, route
) -> None:
    """A run with an ask and no row yet is in its submitter's list and its total at
    once, as the live queries list it, then from its row after the pass."""
    session.info["score_projector"] = False  # the harness's drain would add its asks
    ctx = await _built_corpus(session, "published")
    principal = VIEWERS["benchmark owner"]
    new = await _run(
        session, ctx.task, status=RunStatus.PENDING, submitted_by=principal.user_id
    )
    assert new.job_id in await _waiting(session)

    response = await client.get(route, headers=HEADERS["owner"])
    assert response.status_code == 200, response.text
    filters = RunFilters(
        statuses=[RunStatus.PENDING, RunStatus.RUNNING] if route != "/runs" else None
    )
    live = await _same_page(session, principal, filters, caplog, limit=50)
    assert str(new.job_id) in {run["job_id"] for run in live}
    assert response.json()["items"] == live

    await _answer_asks(session)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=READS_LOG):
        page, _total = await read_runs(session, principal, filters, limit=50, offset=0)
    assert new.job_id in {run.job_id for run in page}
    assert "run_list_live_read" not in caplog.text


@pytest.mark.parametrize("move", ["starts running", "finishes"])
async def test_a_run_whose_status_changes_is_live_unless_held_until_the_pass(
    session, users, caplog, move
) -> None:
    """A status-only ask holds nothing, so the run shows under its new status, read
    live, before the pass; `test_run_holds` owns the hold that hides a run."""
    session.info["score_projector"] = False  # the harness's drain would add its asks
    ctx = await _built_corpus(session, "published")
    if move == "starts running":
        moved = await _run(session, ctx.task, status=RunStatus.PENDING)
        await stored.store_runs(session, [moved.job_id])
        await _asked(session)  # as the pass deletes the asks it answers
        status = RunStatus.RUNNING
    else:
        moved, status = ctx.jobs["dataset run running"], RunStatus.SUCCEEDED
    principal, filters = VIEWERS["operator"], RunFilters(statuses=[status])
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == moved.job_id)
        .values(status=status)
    )
    assert moved.job_id in await _waiting(session)
    assert moved.job_id not in set(await session.scalars(sa.select(RunListHold.job_id)))
    live = await _same_page(session, principal, filters, caplog)
    assert str(moved.job_id) in {run["job_id"] for run in live}
    await _answer_asks(session)
    live, _total = await _live(session, principal, filters, limit=500, offset=0)
    assert str(moved.job_id) in {run["job_id"] for run in live}


@pytest.mark.parametrize("reader", ["runs", "by-tasks"])
async def test_a_run_that_leaves_the_page_after_the_check_looked_is_left_off(
    session, users, monkeypatch, reader
) -> None:
    """An ask committed after `_moving` read the asks (between the statements) still
    cannot show a run the page's live rule no longer lists; the live swap applies it."""
    session.info["score_projector"] = False  # the harness's drain would add its asks
    principal = VIEWERS["operator"]
    if reader == "runs":
        ctx = await _built_corpus(session, "published")
        left = await _run(session, ctx.task, status=RunStatus.RUNNING)
        await stored.store_runs(session, [left.job_id])
        await _asked(session)
        await stored.record_built_shape(session)
        status, task_id = RunStatus.SUCCEEDED, ctx.task.task_id
    else:
        benchmark, tasks = await _benchmark(session, 1)
        group, task = await _group(session, benchmark, tasks), tasks[0]
        left, _trial = await _graded_trial(session, group, task)
        await _stored(session)
        await _asked(session)  # as the pass deletes the asks it answers
        await stored.record_built_shape(session)
        status, task_id = RunStatus.FAILED, task.task_id

    async def listed() -> set[UUID]:
        """The job ids *reader*'s stored read lists for the operator."""
        if reader == "runs":
            filters = RunFilters(statuses=[RunStatus.RUNNING])
            page, _total = await read_runs(
                session, principal, filters, limit=500, offset=0
            )
            return {read.job_id for read in page}
        pages = await graded_runs_by_tasks(
            session, principal, task_ids=[task_id], limit=50
        )
        return {read.job_id for reads, _more in pages.values() for read in reads}

    assert left.job_id in await listed(), "the premise: the page lists it"
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == left.job_id)
        .values(status=status)
    )
    assert left.job_id in await _waiting(session)
    # As if the ask committed after `_moving` read the asks, before the page read.
    monkeypatch.setattr(run_list_reads, "_moving", lambda *_a, **_k: sa.false())

    assert left.job_id not in await listed()


@pytest.mark.parametrize(
    ("change", "both"),
    [("returned", False), ("returned", True), ("undone", True)],
    ids=["returned", "returned beside the fork", "undone beside the fork"],
)
async def test_by_tasks_follows_a_fork_return_while_its_asks_wait(
    client, session, users, caplog, change, both
) -> None:
    """Returning a graded fork puts its run in the parent's history and undoing it takes
    it out at once, alone or beside the fork's own, before any row is rewritten."""
    # An undo read for the parent alone is no case: the fork is private, so the run's
    # stored audience is wider than its live one and `withheld_runs` leaves it out.
    dataset = await _publication(
        session, name="returned", seed="returned", task_count=1
    )
    parent = await _member(session, dataset, ordinal=0, seed="returned")
    fork = await _fork(session, parent)
    trial = await _scored_fork(session, fork, seed="on-fork")
    session.info["score_projector"] = False  # the harness's drain would add its asks
    url, admin = f"/forks/{fork.task_id}/return-runs", as_user(CURATOR)
    if change == "undone":
        assert (await client.post(url, headers=admin)).status_code == 200
    await _stored(session)
    await _asked(session)  # as the pass deletes the asks it answers
    await stored.record_built_shape(session)
    session.expunge(fork)  # the route loads its own, as its request session would
    if change == "returned":
        assert (await client.post(url, headers=admin)).status_code == 200
    else:
        assert (await client.delete(url, headers=admin)).status_code == 204
    assert trial.job_id in await _waiting(session)
    principal = VIEWERS["operator"]
    task_ids = [parent.task_id, fork.task_id] if both else [parent.task_id]

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=READS_LOG):
        read = await _by_tasks(session, principal, task_ids, limit=20)
    live = await _live_by_tasks(session, principal, task_ids, limit=20)

    assert read == live
    listed = {run["job_id"] for run in live[parent.task_id][0]}
    assert (str(trial.job_id) in listed) is (change == "returned")
    if change == "undone":
        assert trial.job_id in set(await session.scalars(sa.select(RunListHold.job_id)))
        assert all(
            str(trial.job_id) not in {run["job_id"] for run in page[0]}
            for page in live.values()
        )
    assert (PENDING_READ in caplog.text) is (change == "returned")


@pytest.mark.parametrize("change", ["a run finishes", "a retry replaces a run"])
async def test_by_tasks_lists_a_run_moving_while_its_ask_waits_as_live(
    session, users, caplog, change
) -> None:
    """A run finishing joins its task's graded history and a retry finishing replaces
    the run it retried at once, page and `has_more`, before either row is rewritten."""
    session.info["score_projector"] = False  # the harness's drain would add its asks
    benchmark, tasks = await _benchmark(session, 1)
    group, task = await _group(session, benchmark, tasks), tasks[0]
    runs = [(await _graded_trial(session, group, task))[0] for _ in range(3)]
    if change == "a run finishes":
        moving = runs[-1]
    else:
        moving, _trial = await _graded_trial(session, group, task, retry_of=runs[-1])
        runs.append(moving)
    start = datetime(2026, 11, 1, tzinfo=UTC)
    for minute, job in enumerate(runs):
        job.submitted_at = start + timedelta(minutes=minute)
    moving.status = RunStatus.RUNNING
    await session.flush()
    await _stored(session)
    await _asked(session)  # as the pass deletes the asks it answers
    await stored.record_built_shape(session)
    principal, task_ids = VIEWERS["operator"], [task.task_id]
    before = await _by_tasks(session, principal, task_ids, limit=2)
    assert str(moving.job_id) not in {run["job_id"] for run in before[task.task_id][0]}

    moving.status = RunStatus.SUCCEEDED
    await session.flush()
    assert moving.job_id in await _waiting(session)

    pages = [{"limit": 2}, {"limit": 2, "offset": 2}, {"limit": 50}]
    for page in pages:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=READS_LOG):
            read = await _by_tasks(session, principal, task_ids, **page)
        assert read == await _live_by_tasks(session, principal, task_ids, **page), page
        assert PENDING_READ in caplog.text
    [(newest, *_rest), _more] = read[task.task_id]
    assert newest["job_id"] == str(moving.job_id)
    if change == "a retry replaces a run":
        listed = {run["job_id"] for run in read[task.task_id][0]}
        assert str(runs[-2].job_id) not in listed


@pytest.mark.parametrize("route", ["/runs", "/runs/active", "/runs/by-tasks"])
async def test_a_run_whose_ask_waits_is_read_live_on_each_stored_route(
    client, session, users, caplog, route
) -> None:
    """A write after the pass leaves the run's row older than the run until the next
    pass, so each route reads that run live and names it, never its row."""
    session.info["score_projector"] = False  # the harness's drain would add its asks
    if route == "/runs/by-tasks":
        benchmark, tasks = await _benchmark(session, 1)
        task = tasks[0]
        group = await _group(session, benchmark, tasks)
        await _graded_trial(session, group, task)
        task_ids = [str(task.task_id)]
        await _stored(session)
    else:
        ctx = await _built_corpus(session, "published")
        task = ctx.task
        new = await _run(session, task, status=RunStatus.RUNNING)
        task_ids = []
        await stored.store_runs(session, [new.job_id])
    await _asked(session)
    await stored.record_built_shape(session)

    async def items() -> list[dict[str, Any]]:
        """The runs *route* answers an operator, as the wire sends them."""
        if route == "/runs/by-tasks":
            body = {"task_ids": task_ids, "limit": 50}
            response = await client.post(route, json=body, headers=HEADERS["operator"])
            assert response.status_code == 200, response.text
            return [run for page in response.json()["tasks"] for run in page["items"]]
        response = await client.get(route, headers=HEADERS["operator"])
        assert response.status_code == 200, response.text
        return response.json()["items"]

    first, *_rest = await items()
    job_id = UUID(first["job_id"])
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job_id)
        .values(estimated_usd=(first["estimated_usd"] or 0) + 1.25)
    )
    assert job_id in await _waiting(session)
    [live] = _dump(
        (
            await live_run_reads(session, VIEWERS["operator"], [job_id], sa.true())
        ).values()
    )
    assert live["estimated_usd"] != first["estimated_usd"], "the premise: row is old"

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=READS_LOG):
        found = [run for run in await items() if run["job_id"] == str(job_id)]

    # By-tasks lists a run under each requested task its family covers.
    assert found and all(run == live for run in found)
    assert f"run_list_live_read job={job_id} reason=asked" in caplog.text
    assert PENDING_READ not in caplog.text


async def test_by_tasks_pages_by_the_rows_it_fetched_when_a_run_vanishes(
    session, users, monkeypatch
) -> None:
    """A run asked for and gone before its live read leaves a hole in the page, not a
    shorter page that ends the history or repeats the next page's first run."""
    session.info["score_projector"] = False  # the harness's drain would add its asks
    runs = await _runs(session, 3)
    start = datetime(2026, 11, 1, tzinfo=UTC)
    for minute, (job, _trial) in enumerate(runs):
        job.submitted_at = start + timedelta(minutes=minute)
    await session.flush()
    await _stored(session)
    await stored.record_built_shape(session)
    principal, task_ids = VIEWERS["operator"], [runs[0][0].task_id]
    [(whole, _more)] = (
        await graded_runs_by_tasks(session, principal, task_ids=task_ids, limit=3)
    ).values()
    newest, second, third = (run.job_id for run in whole)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == newest)
        .values(estimated_usd=1.25)
    )
    assert newest in await _waiting(session)
    live_reads = run_list_reads.live_run_reads

    async def vanished(db, who, job_ids, listed):
        """The live read, less the run that was deleted since the page was selected."""
        return {
            job_id: read
            for job_id, read in (await live_reads(db, who, job_ids, listed)).items()
            if job_id != newest
        }

    monkeypatch.setattr(run_list_reads, "live_run_reads", vanished)

    [(page, more)] = (
        await graded_runs_by_tasks(session, principal, task_ids=task_ids, limit=2)
    ).values()

    assert [run.job_id for run in page] == [second]
    assert more is True, third
