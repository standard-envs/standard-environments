"""What Zero's runs queries read of a viewer: its keys, the live-shared runs beyond them
and the custom benchmarks it may filter to, each equal to the rule REST applies."""

from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from test_run_audience_keys import (
    STATES,
    VIEWERS,
    _corpus,
    _grant_state,
    _old_job_visible_to,
)

from ge_api.db.tables import JobSubmission, RunListAsk, RunListKey, RunListRow, Task
from ge_api.services import run_list_rows as stored
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound, load_owned
from ge_api.services.run_visibility import (
    live_shared_runs,
    viewer_run_extras,
    viewer_run_keys,
)
from ge_api.services.runs import list_runs
from ge_api.services.sync_reads import RunListSelection, readable_run_lists
from ge_api.services.task_access import visible_to
from ge_api.testing import statement_log
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility

SIGNED_IN = {name: who for name, who in VIEWERS.items() if who is not None}


async def _stored_visible(session, keys: list[str], extras: list[UUID]) -> set[UUID]:
    """The stored runs a reader holding *keys* and *extras* sees, as Zero filters."""
    held = sa.select(RunListKey.job_id).where(RunListKey.key.in_(keys))
    return set(
        await session.scalars(
            sa.select(RunListRow.job_id).where(
                sa.or_(RunListRow.job_id.in_(held), RunListRow.job_id.in_(extras))
            )
        )
    )


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("viewer", list(VIEWERS))
async def test_keys_and_extras_name_the_stored_runs_the_live_rule_names(
    session, users, viewer, state
) -> None:
    """A stored run is seen exactly when its keys meet the viewer's or it is an extra,
    for every kind of viewer and every state a share can be in."""
    jobs, benchmark, successor = await _corpus(session)
    await _grant_state(session, benchmark, successor, state)
    principal = VIEWERS[viewer]
    await stored.store_runs(
        session, list(await session.scalars(sa.select(JobSubmission.job_id)))
    )
    listed = set(await session.scalars(sa.select(RunListRow.job_id)))
    expected = (
        set(
            await session.scalars(
                sa.select(JobSubmission.job_id).where(_old_job_visible_to(principal))
            )
        )
        & listed
    )
    keys = await viewer_run_keys(session, principal)
    extras = await viewer_run_extras(session, principal)
    assert await _stored_visible(session, keys, extras) == expected


async def test_only_a_reader_of_the_changed_task_is_lent_a_live_checked_share(
    session, users
) -> None:
    """Extras are the runs whose share crosses a changed task, and only for a reader
    of that task; a visitor and an operator hold none, their keys decide every run."""
    jobs, benchmark, successor = await _corpus(session)
    await stored.store_runs(
        session, list(await session.scalars(sa.select(JobSubmission.job_id)))
    )
    live = {jobs[n].job_id for n in ("changed version", "under changed version")}
    live.add(jobs["retry of legacy parent"].job_id)
    grantee = SIGNED_IN["benchmark grantee"]
    assert not live & set(await viewer_run_extras(session, grantee))
    await _grant_state(session, benchmark, successor, "successor readable")
    assert live <= set(await viewer_run_extras(session, grantee))
    for other in (None, SIGNED_IN["operator"]):
        assert await viewer_run_extras(session, other) == []


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("viewer", list(VIEWERS))
async def test_extras_from_the_stored_flag_equal_the_lineage_walk(
    session, users, viewer, state
) -> None:
    """The extras read each listed run's stored `live_check` and name the same runs the
    lineage walk (`live_shared_runs`) names, for every viewer kind and share state."""
    jobs, benchmark, successor = await _corpus(session)
    await _grant_state(session, benchmark, successor, state)
    await stored.store_runs(
        session, list(await session.scalars(sa.select(JobSubmission.job_id)))
    )
    principal = VIEWERS[viewer]
    listed = set(await session.scalars(sa.select(RunListRow.job_id)))
    walked: set[UUID] = set()
    if principal is not None and not principal.is_admin:
        walked = set(
            await session.scalars(
                sa.select(JobSubmission.job_id).where(live_shared_runs(principal))
            )
        )
    assert set(await viewer_run_extras(session, principal)) == walked & listed
    if viewer == "benchmark grantee" and state == "successor readable":
        assert walked & listed


async def test_the_extras_statement_reads_stored_candidates_not_a_lineage_walk(
    session, users
) -> None:
    """Who is a live-check candidate is decided by the rebuild and read from the row:
    the statement holds no lineage walk, and a cleared flag drops its run."""
    jobs, benchmark, successor = await _corpus(session)
    await stored.store_runs(
        session, list(await session.scalars(sa.select(JobSubmission.job_id)))
    )
    await _grant_state(session, benchmark, successor, "successor readable")
    grantee = SIGNED_IN["benchmark grantee"]
    with statement_log(session) as statements:
        extras = await viewer_run_extras(session, grantee)
    assert extras and len(statements) == 1
    assert "run_lineage" not in statements[0] and "run_list_rows" in statements[0]
    await session.execute(sa.update(RunListRow).values(live_check=False))
    assert await viewer_run_extras(session, grantee) == []
    await session.execute(sa.delete(RunListRow))
    assert await viewer_run_extras(session, grantee) == []


def test_the_default_live_shared_runs_still_walks_lineage_and_stored_does_not() -> None:
    """REST's rule form keeps the recursive lineage walk by default; only the `stored`
    keyword swaps its candidates for the rows' flag, so the tail stays stated once."""
    grantee = SIGNED_IN["benchmark grantee"]
    dialect = postgresql.dialect()
    default, stored_form = (
        str(sa.select(JobSubmission.job_id).where(clause).compile(dialect=dialect))
        for clause in (
            live_shared_runs(grantee),
            live_shared_runs(grantee, stored=True),
        )
    )
    assert "run_lineage" in default and "run_list_rows" not in default
    assert "run_lineage" not in stored_form and "run_list_rows" in stored_form


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("viewer", list(SIGNED_IN))
async def test_a_benchmark_filter_is_granted_where_rest_finds_the_benchmark(
    session, users, viewer, state
) -> None:
    """A custom benchmark scope is honoured exactly where `load_owned` finds the
    benchmark, so a non-owner of a private one gets nothing, as REST answers 404."""
    _, benchmark, successor = await _corpus(session)
    await _grant_state(session, benchmark, successor, state)
    principal = SIGNED_IN[viewer]
    try:
        await load_owned(session, principal, benchmark.benchmark_id, edit=False)
        found = True
    except CustomBenchmarkNotFound:
        found = False
    _keys, resources = await readable_run_lists(
        session,
        principal,
        [RunListSelection(custom_benchmark_id=benchmark.benchmark_id)],
    )
    granted = {r.id for r in resources if r.kind == "run_benchmark_filter"}
    assert granted == ({benchmark.benchmark_id} if found else set())


async def test_a_runs_selection_costs_four_reads_and_one_more_for_any_named_benchmarks(
    session, users
) -> None:
    """Keys are two reads, extras one and withheld runs one; every custom benchmark
    named adds one read together, and an operator reads only its withheld runs."""
    _, benchmark, _successor = await _corpus(session)
    own = RunListSelection(custom_benchmark_id=benchmark.benchmark_id)
    other = RunListSelection(custom_benchmark_id=UUID(int=1))
    many = [RunListSelection(custom_benchmark_id=UUID(int=n)) for n in range(2, 30)]
    grantee, operator = SIGNED_IN["benchmark grantee"], SIGNED_IN["operator"]
    for viewer, asked, reads in (
        (grantee, [RunListSelection()], 4),
        (grantee, [own, own, RunListSelection()], 5),
        (grantee, [own, other], 5),
        (grantee, [own, other, *many], 5),
        (operator, [RunListSelection()], 1),
        (operator, [own], 2),
        (operator, [own, other, *many], 2),
    ):
        with statement_log(session) as statements:
            await readable_run_lists(session, viewer, asked)
        sent = [s for s in statements if not s.lstrip().upper().startswith("SAVEPOINT")]
        assert len(sent) == reads, sent
    _keys, resources = await readable_run_lists(session, operator, [other])
    assert not [r for r in resources if r.kind == "run_benchmark_filter"]
    with statement_log(session) as statements:
        assert await readable_run_lists(session, operator, []) == ([], [])
    assert not statements


async def _rest_family(session, principal, task: Task) -> set[UUID]:
    """The runs REST lists for *task*'s id with every version (`GET /runs`)."""
    rows, _total = await list_runs(
        session, principal, task_id=task.task_id, all_versions=True, limit=500, offset=0
    )
    return {row.job.job_id for row in rows}


async def _zero_family(session, principal, task: Task) -> set[UUID]:
    """The unpurged stored runs holding *task*'s family key that the viewer's keys and
    extras open, as Zero's `runs.list` with that family in its scope returns them."""
    keys = await viewer_run_keys(session, principal)
    extras = await viewer_run_extras(session, principal)
    held = sa.select(RunListKey.job_id).where(
        RunListKey.key == f"family:{task.org}/{task.name}"
    )
    unpurged = sa.select(RunListRow.job_id).where(RunListRow.purged.is_(False))
    return (
        await _stored_visible(session, keys, extras)
        & set(await session.scalars(held))
        & set(await session.scalars(unpurged))
    )


@pytest.mark.parametrize("state", ["view", "successor readable", "published"])
@pytest.mark.parametrize("viewer", list(VIEWERS))
async def test_a_family_key_lists_the_runs_rest_lists_for_every_version_of_a_task(
    session, users, viewer, state
) -> None:
    """For each task its viewer can see, the runs holding the family key and open to the
    viewer are `GET /runs?task_id&all_versions`: every version, a fork returned to it,
    and nothing the viewer's keys do not open."""
    jobs, benchmark, successor = await _corpus(session)
    await _grant_state(session, benchmark, successor, state)
    principal = VIEWERS[viewer]
    await stored.store_runs(
        session, list(await session.scalars(sa.select(JobSubmission.job_id)))
    )
    await session.execute(sa.delete(RunListAsk))
    seen = set(
        await session.scalars(sa.select(Task.task_id).where(visible_to(principal)))
    )
    compared = 0
    for task in await session.scalars(sa.select(Task)):
        if task.task_id in seen:
            expected = await _rest_family(session, principal, task)
            assert await _zero_family(session, principal, task) == expected, (
                task.name,
                task.version,
            )
            compared += bool(expected)
    if viewer == "operator":
        assert compared
        public = await session.get(Task, jobs["visitor graded"].task_id)
        old = await session.get(Task, jobs["launched"].task_id)
        assert public is not None and old is not None
        returned = jobs["returned fork"].job_id
        assert returned in await _zero_family(session, principal, public)
        assert {jobs["launched"].job_id, jobs["changed version"].job_id} <= (
            await _zero_family(session, principal, old)
        )


async def test_a_family_named_by_a_task_the_viewer_cannot_see_lists_what_it_can_read(
    session, users
) -> None:
    """The one difference from REST: REST reads nothing for a task id its caller cannot
    see, where Zero takes the family's name and lists the family's runs that the
    caller's keys already open, so it shows no run the caller may not read."""
    jobs, _benchmark, successor = await _corpus(session)
    old = await session.get(Task, jobs["launched"].task_id)
    assert old is not None
    old.visibility = TaskVisibility.LISTED
    old.state = ReviewState.ACCEPTED
    await session.flush()
    await stored.store_runs(
        session, list(await session.scalars(sa.select(JobSubmission.job_id)))
    )
    await session.execute(sa.delete(RunListAsk))
    reader = SIGNED_IN["grant-less account"]
    assert successor.task_id not in set(
        await session.scalars(sa.select(Task.task_id).where(visible_to(reader)))
    )

    assert await _rest_family(session, reader, successor) == set()
    assert await _zero_family(session, reader, successor) == await _rest_family(
        session, reader, old
    )
    assert await _zero_family(session, reader, successor)
