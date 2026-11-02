"""A model setup's stored row is a board like Standard's: a row per model group, served
by Zero only to its readers, and built once for setups saved before rows were stored."""

import pytest
import sqlalchemy as sa
from test_custom_benchmark_rounds_api import OWNER, STRANGER
from test_leaderboard_model_lifetime import _setup

from ge_api.db.tables import (
    AnalyzeDatasetModelStats,
    AnalyzeModelStats,
    ScoreRefreshQueue,
    Task,
)
from ge_api.services import analyze_parts
from ge_api.services.analyze_stats import zero_readable_boards
from ge_api.services.leaderboard_model_refresh import backfill_model_setups
from ge_api.testing import stored_setup, worker_sessions
from ge_core.ports.identity import Principal, Role


async def test_two_groups_of_one_model_are_two_board_rows(session, users):
    """Groups of the same model share a configuration id, yet each keeps its own row."""
    _, context = await _setup(session, "benchmark", evidence=True)
    stored = await stored_setup(session, context.row)
    board = await analyze_parts.read_document(session, stored.board_id)
    configurations = board["configurations"]
    assert [c["name"] for c in configurations] == ["First model", "Second model"]
    assert len({c["id"] for c in configurations}) == 1
    assert len({c["key"] for c in configurations}) == 2


async def _granted(session, contexts, principal):
    """The names of the setups whose stored board Zero would serve this reader."""
    boards = {
        name: (await stored_setup(session, context.row)).board_id
        for name, context in contexts.items()
    }
    granted = await zero_readable_boards(session, principal, set(boards.values()))
    return {name for name, board in boards.items() if board in granted}


async def test_zero_serves_a_benchmark_model_board_to_its_owner_alone(session, users):
    """A benchmark setup's board goes to the benchmark owner alone, as Standard's does
    (other readers read REST), and a public dataset setup's to everyone."""
    actor, benchmark = await _setup(session, "benchmark")
    _, public = await _setup(session, "public")
    contexts = {"benchmark": benchmark, "public": public}
    for principal, expected in (
        (Principal(user_id=OWNER, role=Role.CONTRIBUTOR), {"benchmark", "public"}),
        (Principal(user_id=actor.user_id, role=actor.role), {"public"}),
        (Principal(user_id=STRANGER, role=Role.CONTRIBUTOR), {"public"}),
    ):
        assert await _granted(session, contexts, principal) == expected


async def test_zero_serves_a_personal_model_board_to_its_creator_alone(session, users):
    """A personal dataset setup's board goes only to the reader who saved it."""
    creator, personal = await _setup(session, "custom")
    contexts = {"personal": personal}
    owner = Principal(user_id=creator.user_id, role=creator.role)
    stranger = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    assert await _granted(session, contexts, owner) == {"personal"}
    assert await _granted(session, contexts, stranger) == set()


async def test_backfill_marks_each_unstored_setup_once(session, users):
    """A setup saved before rows were stored gets its placeholder and mark once."""
    _, benchmark = await _setup(session, "benchmark")
    _, public = await _setup(session, "public")
    for table, context in (
        (AnalyzeModelStats, benchmark),
        (AnalyzeDatasetModelStats, public),
    ):
        await session.execute(
            sa.delete(table).where(table.settings_id == context.row.id)
        )
    await session.flush()
    sessions = worker_sessions(session)
    assert await backfill_model_setups(sessions) == 2
    for context in (benchmark, public):
        await session.refresh(context.row)
        assert context.row.dirty
        stored = await stored_setup(session, context.row)
        assert stored is not None and stored.page is None
        assert await analyze_parts.marks_of(session, [stored.board_id])
    assert await backfill_model_setups(sessions) == 0


@pytest.mark.parametrize("audience", ["benchmark", "public"])
async def test_stored_model_flags_follow_the_queue_and_the_mark(
    session, users, audience
):
    """A model setup's stored flags follow the score queue and its board's mark, as
    Standard's stored page flags do, so a Zero-served page says it is updating."""
    _, context = await _setup(session, audience, evidence=True)
    await session.execute(
        sa.text(
            "SET CONSTRAINTS stored_page_flags, stored_page_mark_flag_insert,"
            " stored_page_mark_flag_delete IMMEDIATE"
        )
    )
    stored = await stored_setup(session, context.row)
    assert (stored.scores_updating, stored.scores_stale) == (False, False)
    task = await session.get(Task, stored.task_ids[0])
    queued = ScoreRefreshQueue(
        task_org=task.org, task_name=task.name, failed_at=sa.func.now()
    )
    session.add(queued)
    await session.flush()
    stored = await stored_setup(session, context.row)
    assert (stored.scores_updating, stored.scores_stale) == (False, True)
    await session.delete(queued)
    await session.flush()
    await analyze_parts.mark_boards(session, [stored.board_id])
    await session.flush()
    stored = await stored_setup(session, context.row)
    assert (stored.scores_updating, stored.scores_stale) == (True, False)
