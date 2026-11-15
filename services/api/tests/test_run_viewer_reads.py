"""`GET /runs/viewer-reads`: what no stored run row holds for everyone, read for one
signed-in viewer in a constant number of statements."""

from __future__ import annotations

import re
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
from test_run_list_rows import _runs, _stored
from test_runs_surface import visitors  # noqa: F401 -- a fixture

from ge_api.db.tables import (
    DraftRevision,
    DraftRevisionRun,
    JobSubmission,
    RunListRow,
    TaskDraft,
)
from ge_api.services import run_list_rows as stored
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


async def _build(session) -> dict[UUID, Any]:
    """Every run stored and the build recorded; each stored row by run."""
    rows, _parts = await _stored(session)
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
