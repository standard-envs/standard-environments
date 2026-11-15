"""`GET /runs/viewer-reads`: what no stored run row holds for everyone, read for one
signed-in viewer in a constant number of statements."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_draft_retry_capability import _source
from test_run_audience_keys import STATES, VIEWERS
from test_run_list_reads import (
    HEADERS,
    _built_corpus,
    _counted,
    _read_by_the_route,
    _unbuilt,
)
from test_run_list_rows import _asked, _runs, _stored
from test_run_withheld import _answer_asks
from test_run_withheld import _asked as _waiting
from test_runs_surface import visitors  # noqa: F401 -- a fixture

from ge_api.db.tables import (
    DraftRevision,
    DraftRevisionRun,
    JobSubmission,
    RunGroup,
    RunGroupJob,
    RunListPart,
    RunListRow,
    Task,
    TaskDraft,
)
from ge_api.schemas import HumanPreferenceRead
from ge_api.services import run_list_rows as stored
from ge_api.services.run_list_reads import _viewer
from ge_api.services.runs import list_runs, run_read

PRINCIPALS = {
    "owner": VIEWERS["benchmark owner"],
    "grantee": VIEWERS["benchmark grantee"],
    "operator": VIEWERS["operator"],
}
#: The one statement that reads a stored row and its unlocked parts.
STORED_READ = re.compile(r"run_list_rows\.row\b")
#: Statements a call sends after authentication, measured 2026-11-15: the viewer's keys
#: and shares, the build record, the stored read, retry access.
STATEMENTS = {"owner": 6, "operator": 3}
#: The same calls for asked runs, at 1 run and at 50, measured 2026-11-15: `STATEMENTS`
#: plus the live visibility check and `live_run_reads`, as many as a `GET /runs` page.
ASKED_STATEMENTS = {"owner": (29, 29), "operator": (26, 26)}
#: The statements a 50-run `GET /runs` page sends after authentication, for comparison.
RUNS_PAGE_STATEMENTS = 23


async def _build(session) -> dict[UUID, Any]:
    """Every run stored, its asks answered as the pass deletes them, and the build
    recorded; each stored row by run."""
    rows, _parts = await _stored(session)
    await _asked(session)
    await stored.record_built_shape(session)
    return rows


async def _move_draft_on(session, job_id: UUID) -> None:
    """Make a newer revision the current one of the draft that launched *job_id*."""
    launched = await session.scalar(
        sa.select(DraftRevisionRun).where(DraftRevisionRun.job_id == job_id)
    )
    revision = await session.get(DraftRevision, launched.revision_id)
    newer = DraftRevision(
        revision_id=uuid4(),
        draft_id=revision.draft_id,
        sequence=revision.sequence + 1,
        parent_revision_id=revision.revision_id,
        manifest_digest=revision.manifest_digest,
        harbor_digest=revision.harbor_digest,
        created_by=revision.created_by,
    )
    session.add(newer)
    await session.flush()
    draft = await session.get(TaskDraft, revision.draft_id)
    draft.current_revision_id = newer.revision_id
    await session.flush()


async def _ask(client, who: str, job_ids) -> dict[str, Any]:
    """What `who` is told about *job_ids*."""
    response = await client.get(
        "/runs/viewer-reads",
        params=[("job_id", str(job_id)) for job_id in job_ids],
        headers=HEADERS[who],
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_the_stored_read_reads_no_owner_part(client, session, users) -> None:
    """The answer tells only preferences, which no owner part carries, so the one
    stored read unlocks the submitter's keyed parts and never the owner part."""
    made = await _runs(session, 1)
    await _build(session)
    session.info["score_projector"] = False  # the harness's drain is no part of a read

    async with _counted(session) as seen:
        await _ask(client, "owner", [made[0][0].job_id])

    read = [sql for sql in _read_by_the_route(seen) if STORED_READ.search(sql)]
    assert len(read) == 1
    assert read[0].count("FROM run_list_parts") == 1, read[0]


@pytest.mark.parametrize("scope", ["current", "stale", "foreign", "absent"])
async def test_an_own_run_is_listed_while_its_draft_is_the_current_one(
    client, session, users, scope
) -> None:
    """A draft run is listed as retryable for its submitter while its revision is the
    draft's current one, and for no one else, whatever the stored row says."""
    job_id = await _source(session, scope)
    await _build(session)

    mine = await _ask(client, "owner", [job_id])
    theirs = await _ask(client, "operator", [job_id])

    assert mine["can_retry_agent"] == ([str(job_id)] if scope == "current" else [])
    assert theirs["can_retry_agent"] == []


async def test_the_answer_follows_a_draft_that_moves_on_with_no_row_rewritten(
    client, session, users
) -> None:
    """The stored row holds no retry access, so moving the draft on changes the next
    answer with no store pass in between."""
    job_id = await _source(session, "current")
    await _build(session)
    assert (await _ask(client, "owner", [job_id]))["can_retry_agent"] == [str(job_id)]

    await _move_draft_on(session, job_id)

    assert (await _ask(client, "owner", [job_id]))["can_retry_agent"] == []


@pytest.mark.parametrize("who", list(PRINCIPALS))
async def test_a_run_the_viewer_cannot_read_is_absent_from_both_fields(
    client, session, users, who
) -> None:
    """Whatever ids are asked, each one named in the answer is one the viewer lists."""
    ctx = await _built_corpus(session, "published")
    principal = PRINCIPALS[who]
    listed, _total = await list_runs(
        session, principal, include_purged=True, limit=500, offset=0
    )
    readable = {str(row.job.job_id) for row in listed}
    asked = [job.job_id for job in ctx.jobs.values()] + [uuid4()]
    assert {str(job_id) for job_id in asked} - readable, "nothing is hidden here"

    answer = await _ask(client, who, asked)

    named = set(answer["can_retry_agent"]) | set(answer["human_preference"])
    assert named <= readable


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("who", list(PRINCIPALS))
async def test_a_preference_is_told_where_the_viewers_read_differs_from_the_row(
    client, session, users, who, state
) -> None:
    """A run's preference is in the answer for exactly the viewers whose REST read of it
    differs from the row's: those whose keys unlock a redirected one, or none."""
    session.info["score_projector"] = False  # its writes would ask: the stored path
    ctx = await _built_corpus(session, state)
    rows = await _build(session)
    principal = PRINCIPALS[who]
    listed, _total = await list_runs(
        session, principal, include_purged=True, limit=500, offset=0
    )
    expected: dict[str, Any] = {}
    for row in listed:
        read = run_read(row, principal).human_preference
        told = read.model_dump(mode="json") if read else None
        if told != rows[row.job.job_id]["human_preference"]:
            expected[str(row.job.job_id)] = told

    answer = await _ask(client, who, [job.job_id for job in ctx.jobs.values()])

    assert answer["human_preference"] == expected


async def test_a_redirected_preference_reaches_the_keys_that_unlock_it_alone(
    client, session, users
) -> None:
    """Viewers whose keys unlock different redirected preferences are told different
    runs, so one preference held in the row for everyone would be wrong for some."""
    session.info["score_projector"] = False  # the harness's drain moves rows read live
    ctx = await _built_corpus(session, "successor readable")
    asked = [job.job_id for job in ctx.jobs.values()]
    told = {
        who: set((await _ask(client, who, asked))["human_preference"])
        for who in PRINCIPALS
    }

    assert all(told.values())
    assert len({frozenset(runs) for runs in told.values()}) == len(PRINCIPALS)


@pytest.mark.usefixtures("visitors")
async def test_a_visitor_is_refused(client, session, users) -> None:
    """A signed-out reader has no viewer-specific read, so the route needs a sign-in."""
    job_id = await _source(session, "current")
    await _build(session)

    response = await client.get(
        "/runs/viewer-reads", params=[("job_id", str(job_id))], headers={}
    )

    assert response.status_code == 401, response.text


async def test_no_run_asked_for_is_an_empty_answer_with_no_read(
    client, session, users
) -> None:
    """With no id asked the answer is empty and nothing is read after authentication."""
    await _built_corpus(session, "published")
    session.info["score_projector"] = False
    async with _counted(session) as seen:
        response = await client.get("/runs/viewer-reads", headers=HEADERS["owner"])
    assert response.status_code == 200, response.text
    assert response.json() == {"can_retry_agent": [], "human_preference": {}}
    assert not _read_by_the_route(seen)


@pytest.mark.parametrize("who", ["owner", "operator"])
async def test_the_statements_sent_do_not_grow_with_the_runs_asked(
    client, session, users, who
) -> None:
    """One call reads the stored rows once, in as many statements for 50 runs as 1."""
    made = await _runs(session, 50)
    await _build(session)
    job_ids = [job.job_id for job, _trial in made]
    session.info["score_projector"] = False  # the harness's drain is no part of a read

    async def statements(ids: list[UUID]) -> list[str]:
        """The statements one call sends for *ids*, less authentication."""
        async with _counted(session) as seen:
            await _ask(client, who, ids)
        return _read_by_the_route(seen)

    one, fifty = await statements(job_ids[:1]), await statements(job_ids)

    assert len(one) == len(fifty) == STATEMENTS[who], "\n".join(fifty)
    assert len([sql for sql in fifty if STORED_READ.search(sql)]) == 1

    async with _counted(session) as seen:
        page = await client.get("/runs?limit=50", headers=HEADERS[who])
    assert page.status_code == 200, page.text
    assert len(_read_by_the_route(seen)) == RUNS_PAGE_STATEMENTS

    task = await session.get(Task, made[0][0].task_id)
    task.title = "Renamed"  # a write that asks for every run of the task
    await session.flush()
    assert set(job_ids) <= await _waiting(session)
    one, fifty = await statements(job_ids[:1]), await statements(job_ids)

    assert (len(one), len(fifty)) == ASKED_STATEMENTS[who], "\n".join(fifty)


@asynccontextmanager
async def _bound(session) -> AsyncIterator[list[tuple[str, Any]]]:
    """The statements the session's connection sends, each with its bound values."""
    seen: list[tuple[str, Any]] = []
    connection = (await session.connection()).sync_connection

    def capture(_conn, _cursor, statement, parameters, _context, _many) -> None:
        """Keep each statement and the values it was sent with."""
        seen.append((statement, parameters))

    sa.event.listen(connection, "before_cursor_execute", capture)
    try:
        yield seen
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture)


def _values(parameters: Any) -> set[str]:
    """Every value in *parameters*, lists and tuples flattened, as text."""
    if isinstance(parameters, list | tuple | set):
        return {text for inner in parameters for text in _values(inner)}
    return {str(parameters)}


async def _live_shared(session, who: str) -> list[UUID]:
    """The live-checked runs `shared_job` shares with *who*, among every stored run."""
    return (await _viewer(session, PRINCIPALS[who])).live


async def test_the_share_check_reads_the_asked_runs_not_every_live_checked_run(
    client, session, users
) -> None:
    """Asking about one run checks that run's share and no other live-checked run's."""
    session.info["score_projector"] = False  # the harness's drain moves rows read live
    await _built_corpus(session, "successor readable")
    shared = await _live_shared(session, "grantee")
    assert len(shared) > 1, "the premise: the grantee shares several live-checked runs"

    async with _bound(session) as seen:
        await _ask(client, "grantee", [shared[0]])

    [checked] = [
        parameters for sql, parameters in seen if "run_list_rows.live_check" in sql
    ]
    sent = _values(checked)
    assert str(shared[0]) in sent
    assert not sent & {str(job_id) for job_id in shared[1:]}


async def test_a_part_keyed_by_a_source_run_is_unlocked_by_that_runs_live_share(
    client, session, users
) -> None:
    """A regrade's part is keyed `live:<its source>`; asking about the regrade alone
    still checks the source's share, so the viewer is told the part's preference."""
    session.info["score_projector"] = False  # the harness's drain moves rows read live
    ctx = await _built_corpus(session, "successor readable")
    shared = await _live_shared(session, "grantee")
    asked = ctx.jobs["grantee's own"].job_id
    source = next(job_id for job_id in shared if job_id != asked)
    told = HumanPreferenceRead(
        machine_result_role="task_score", review_enabled=True, preferred_count=7
    ).model_dump(mode="json")
    session.add(
        RunListPart(
            job_id=asked,
            part="share_part",
            key=f"live:{source}",
            body={"human_preference": told},
        )
    )
    await session.flush()

    assert (await _ask(client, "grantee", [asked]))["human_preference"] == {
        str(asked): told
    }


@pytest.mark.parametrize("who", list(PRINCIPALS))
async def test_before_a_build_the_answer_is_the_one_a_finished_build_gives(
    client, session, users, who
) -> None:
    """Until a build finished the live reads answer, as `GET /runs/count` does, and the
    answer is the one the stored rows give once it has."""
    session.info["score_projector"] = False  # the harness's drain moves rows read live
    ctx = await _built_corpus(session, "successor readable")
    asked = [job.job_id for job in ctx.jobs.values()]
    draft = await _source(session, "current")
    await _build(session)
    asked.append(draft)

    answers = {}
    for built in (False, True):
        if built:
            await stored.record_built_shape(session)
        else:
            await _unbuilt(session)
        answers[built] = await _ask(client, who, asked)

    listed = answers[True]["can_retry_agent"]
    submitted = set(
        await session.scalars(
            sa.select(JobSubmission.job_id).where(
                JobSubmission.submitted_by == PRINCIPALS[who].user_id
            )
        )
    )
    assert answers[False] == answers[True]
    assert (str(draft) in listed) == (who == "owner")
    assert {UUID(job_id) for job_id in listed} <= submitted


async def test_a_row_of_another_shape_is_answered_from_the_live_read(
    client, session, users, caplog
) -> None:
    """A row written for another shape is read live and named in the log; the answer is
    the one the stored rows gave."""
    session.info["score_projector"] = False  # the harness's drain moves rows read live
    ctx = await _built_corpus(session, "successor readable")
    asked = [job.job_id for job in ctx.jobs.values()]
    whole = await _ask(client, "operator", asked)
    await session.execute(sa.update(RunListRow).values(shape="sha256:older"))

    with caplog.at_level("WARNING", logger="ge_api.services.run_list_reads"):
        again = await _ask(client, "operator", asked)

    assert again == whole
    assert "run_list_live_read" in caplog.text


async def _told_regrade(client, session) -> tuple[UUID, UUID]:
    """The corpus regrade the grantee is told a redirected preference of, with no ask
    waiting, and its source run."""
    session.info["score_projector"] = False  # the harness's drain would answer the ask
    ctx = await _built_corpus(session, "successor readable")
    regrade = ctx.jobs["regrade"].job_id
    source = await session.scalar(
        sa.select(JobSubmission.source_agent_job_id).where(
            JobSubmission.job_id == regrade
        )
    )
    assert source is not None and not await _waiting(session)
    told = await _ask(client, "grantee", [regrade])
    assert str(regrade) in told["human_preference"], "the premise: a redirect is told"
    return regrade, source


async def _rest_answer(session, job_id: UUID) -> dict[str, Any]:
    """The `human_preference` the grantee's REST read of *job_id* gives where it differs
    from the stored row's, empty when it does not or the grantee cannot read the run."""
    principal = PRINCIPALS["grantee"]
    listed, _total = await list_runs(
        session, principal, include_purged=True, limit=500, offset=0
    )
    row = await session.scalar(
        sa.select(RunListRow.row).where(RunListRow.job_id == job_id)
    )
    for read in listed:
        if read.job.job_id == job_id:
            preference = run_read(read, principal).human_preference
            told = preference.model_dump(mode="json") if preference else None
            return {} if told == row["human_preference"] else {str(job_id): told}
    return {}


async def test_a_run_its_group_hides_is_absent_while_its_ask_waits(
    client, session, users, caplog
) -> None:
    """The run still holds the grantee's share key until the pass, but an asked run is
    read live, so a run the live rule now refuses is in neither field."""
    regrade, source = await _told_regrade(client, session)
    group = await session.scalar(
        sa.select(RunGroup)
        .join(RunGroupJob, RunGroupJob.group_id == RunGroup.group_id)
        .where(RunGroupJob.job_id == source)
    )
    group.owner_only = True  # private credentials: no benchmark share exposes it
    await session.flush()
    assert regrade in await _waiting(session)

    with caplog.at_level("WARNING", logger="ge_api.services.run_list_reads"):
        answer = await _ask(client, "grantee", [regrade])

    assert answer == {"can_retry_agent": [], "human_preference": {}}
    assert "reason=asked" in caplog.text


async def test_a_regrade_of_a_purged_source_is_read_as_rest_reads_it_until_the_pass(
    client, session, users, caplog
) -> None:
    """While the regrade's ask waits its part still redirects the preference, so the
    answer is REST's own; after the pass the stored read answers it again."""
    regrade, source = await _told_regrade(client, session)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == source)
        .values(purged_at=datetime.now(UTC))
    )
    assert regrade in await _waiting(session)

    with caplog.at_level("WARNING", logger="ge_api.services.run_list_reads"):
        answer = await _ask(client, "grantee", [regrade])
    assert answer["human_preference"] == await _rest_answer(session, regrade)
    assert "reason=asked" in caplog.text

    await _answer_asks(session)
    caplog.clear()
    async with _counted(session) as seen:
        after = await _ask(client, "grantee", [regrade])
    assert after["human_preference"] == await _rest_answer(session, regrade)
    assert len([sql for sql in seen if STORED_READ.search(sql)]) == 1
    assert "run_list_live_read" not in caplog.text


@pytest.mark.parametrize("who", list(PRINCIPALS))
async def test_runs_the_score_drain_asks_for_are_read_live_as_rest_reads_them(
    client, session, users, caplog, who
) -> None:
    """With the drain on, as a grade's commit runs it in production, its writes ask for
    the runs; each asked run is read live and told where REST differs from its row."""
    ctx = await _built_corpus(session, "successor readable")
    asked = [job.job_id for job in ctx.jobs.values()]

    with caplog.at_level("WARNING", logger="ge_api.services.run_list_reads"):
        answer = await _ask(client, who, asked)

    assert "reason=asked" in caplog.text
    principal = PRINCIPALS[who]
    listed, _total = await list_runs(
        session, principal, include_purged=True, limit=500, offset=0
    )
    rows = dict(
        (await session.execute(sa.select(RunListRow.job_id, RunListRow.row))).all()
    )
    expected: dict[str, Any] = {}
    for row in listed:
        read = run_read(row, principal).human_preference
        told = read.model_dump(mode="json") if read else None
        if told != rows[row.job.job_id]["human_preference"]:
            expected[str(row.job.job_id)] = told
    assert answer["human_preference"] == expected


async def test_another_shapes_row_without_a_preference_still_tells_a_redirect(
    client, session, users, caplog
) -> None:
    """A row of another shape is compared as it is: with no `human_preference` it holds
    none, so the grantee's live redirect is told, and nothing raises."""
    regrade, _source = await _told_regrade(client, session)
    await session.execute(
        sa.update(RunListRow)
        .where(RunListRow.job_id == regrade)
        .values(shape="sha256:older", row=RunListRow.row.op("-")("human_preference"))
    )
    principal = PRINCIPALS["grantee"]
    listed, _total = await list_runs(
        session, principal, include_purged=True, limit=500, offset=0
    )
    read = next(run_read(r, principal) for r in listed if r.job.job_id == regrade)
    assert read.human_preference is not None

    with caplog.at_level("WARNING", logger="ge_api.services.run_list_reads"):
        answer = await _ask(client, "grantee", [regrade])

    assert answer["human_preference"] == {
        str(regrade): read.human_preference.model_dump(mode="json")
    }
    assert "reason=shape" in caplog.text
