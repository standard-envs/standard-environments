"""REST reads of the stored run rows: the count of a reader's list equals the live
total for every kind of reader, whichever side of the first build the read falls on."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_custom_benchmark_rounds_api import ADMIN, OWNER, STRANGER
from test_dataset_reads_api import _member, _publication, _run
from test_run_audience_keys import STATES, VIEWERS, _grant_state
from test_run_list_rows import _asked, _parity_corpus, _runs, _stored
from test_run_withheld import NON_OWNER, SUBMITTER, _answer_asks, _public_run
from test_run_withheld import _asked as _waiting
from test_runs_surface import visitors  # noqa: F401 -- a fixture

from ge_api.db.tables import JobSubmission, RunListRow, RunListState
from ge_api.services import run_list_rows as stored
from ge_api.services.run_list_reads import RunFilters, count_runs
from ge_api.services.runs import list_runs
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
#: The statements a count sends after the caller is authenticated.
# Review finding (a cap with no incident) shown invalid: this is the test's bound on
# statements sent, not a limit the product enforces, so Code rule 12 does not apply.
COUNT_BUDGET = 4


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


async def _live_total(session, principal, filters: RunFilters) -> int:
    """How many runs the live queries list under *filters*."""
    _rows, total = await list_runs(
        session, principal, **asdict(filters), limit=1, offset=0
    )
    return total


def _cases(
    ctx: SimpleNamespace, held: list[JobSubmission]
) -> dict[str, dict[str, Any]]:
    """Each filter `list_runs` takes, from the corpus's own values."""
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
    return cases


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


async def test_every_filter_counts_as_rest_totals_it(session, users) -> None:
    """Each filter counts the runs the live queries total, for every kind of reader."""
    ctx = await _built_corpus(session, "published")
    held = list(ctx.jobs.values())
    mismatches: list[str] = []
    for viewer, principal in VIEWERS.items():
        for name, case in _cases(ctx, held).items():
            filters = RunFilters(include_purged=principal is not None, **case)
            if await count_runs(session, principal, filters) != await _live_total(
                session, principal, filters
            ):
                mismatches.append(f"{viewer}: {name}")
    assert not mismatches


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


async def test_a_build_record_that_failed_is_written_by_the_next_pass_with_no_asks(
    session, users, monkeypatch
) -> None:
    """The record is written after the last batch commits and clears its asks; when
    that write fails, the retry finds no ask and still records the build."""
    await _runs(session, 2)
    factory, state = worker_sessions(session), sa.select(RunListState.shape)
    await _asked(session)
    await stored.ask_for_stale_rows(factory)
    record, attempts = stored.record_built_shape, []

    async def fails_once(db) -> None:
        """Fail the first write of the record, as a lost connection would."""
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("the record's transaction was lost")
        await record(db)

    monkeypatch.setattr(stored, "record_built_shape", fails_once)
    with pytest.raises(RuntimeError):
        await stored.drain_run_asks(factory)
    assert await _waiting(session) == set()
    assert await session.scalar(state) is None

    assert await stored.drain_run_asks(factory) == (False, False)
    assert await session.scalar(state) == stored.SHAPE


@pytest.mark.usefixtures("visitors")
@pytest.mark.parametrize("who", list(HEADERS))
async def test_a_count_stays_inside_its_statement_budget(
    client, session, users, who
) -> None:
    """After the caller is authenticated a count sends at most four statements, whoever
    asks."""
    await _built_corpus(session, "published")
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    async with _counted(session) as seen:
        response = await client.get("/runs/count", headers=HEADERS[who])
    assert response.status_code == 200, response.text
    read = _read_by_the_route(seen)
    assert len(read) <= COUNT_BUDGET, "\n".join(read)


@pytest.mark.usefixtures("visitors")
@pytest.mark.parametrize("who", list(HEADERS))
async def test_a_count_before_the_first_build_sends_one_statement_more_than_after(
    client, session, users, who
) -> None:
    """The live fallback counts and reads no page, so it adds one statement to the
    stored read's, whoever asks."""
    await _built_corpus(session, "published")
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    sent: dict[bool, int] = {}
    for built in (True, False):
        if not built:
            await _unbuilt(session)
        async with _counted(session) as seen:
            response = await client.get("/runs/count", headers=HEADERS[who])
        assert response.status_code == 200, response.text
        sent[built] = len(_read_by_the_route(seen))
    assert sent[False] == sent[True] + 1, sent


@pytest.mark.usefixtures("visitors")
@pytest.mark.parametrize("who", list(HEADERS))
async def test_a_count_answers_the_same_from_stored_rows_as_from_live_queries(
    client, session, users, who
) -> None:
    """The route's body is the same whether the stored rows or the live queries answer
    it, so a deploy that finishes a build changes nothing a caller reads."""
    session.info["score_projector"] = False  # the harness's drain moves rows read live
    await _built_corpus(session, "published")
    paths = (
        "/runs/count",
        "/runs/count?include_purged=true",
        "/runs/count?status=succeeded",
        "/runs/count?status=failed&status=running",
    )
    answers: dict[bool, dict[str, tuple[int, Any]]] = {}
    for built in (False, True):
        if built:
            await stored.record_built_shape(session)
        else:
            await _unbuilt(session)
        answers[built] = {}
        for path in paths:
            response = await client.get(path, headers=HEADERS[who])
            answers[built][path] = (response.status_code, response.json())

    assert answers[True] == answers[False]
    assert any(
        status == 200 and body["total"] for status, body in answers[True].values()
    )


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
    """Both routes take their filters through `run_filters`; the published lists, with
    their types and descriptions, stay equal."""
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


@pytest.mark.usefixtures("visitors")
@pytest.mark.parametrize("window", ["ask waiting", "after the pass"])
async def test_a_visitor_asking_for_purged_runs_is_not_counted_a_purged_public_run(
    client, session, users, window
) -> None:
    """A visitor's `include_purged` is dropped, so a purged public run is in neither its
    count nor its list; an operator's count has it once the pass ran, not before."""
    session.info["score_projector"] = False  # the harness's drain would answer the ask
    job, _trial, task = await _public_run(session)
    await stored.record_built_shape(session)
    query = f"?task_id={task.task_id}&include_purged=true"
    assert (await client.get(f"/runs/count{query}")).json() == {"total": 1}

    job.purged_at = datetime.now(UTC)
    await session.flush()
    if window == "after the pass":
        await _answer_asks(session)
    else:
        assert job.job_id in await _waiting(session)

    waiting = window == "ask waiting"
    # (count, list) per reader: the list is the live rule's, the count the stored one's.
    expected = {"visitor": (0, 0), "operator": (0 if waiting else 1, 1)}
    for who, (counted, listed) in expected.items():
        count = (await client.get(f"/runs/count{query}", headers=HEADERS[who])).json()
        page = (await client.get(f"/runs{query}", headers=HEADERS[who])).json()
        assert (count["total"], page["total"]) == (counted, listed), who


async def test_a_run_listed_after_the_build_is_counted_once_its_row_is_stored(
    session, users
) -> None:
    """The build record is not taken back by a later run, so the count lacks it until
    the pass its ask starts stores its row, and equals the live total after."""
    await _built_corpus(session, "published")
    principal, filters = VIEWERS["operator"], RunFilters()
    before = await count_runs(session, principal, filters)

    await _runs(session, 1)

    assert await _live_total(session, principal, filters) == before + 1
    assert await count_runs(session, principal, filters) == before
    await _answer_asks(session)
    assert await count_runs(session, principal, filters) == before + 1
