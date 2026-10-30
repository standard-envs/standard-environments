"""A board is marked stale by a reserved part of its own parts; the mark is no part of
the document, a rebuild never erases one set during it, and it dies with its board."""

import sqlalchemy as sa
from test_analyze_board import _boards, _scored

from ge_api.db.tables import AnalyzeBoardPart, AnalyzeGroupStats
from ge_api.services import analyze_parts
from ge_api.testing import drain_score_queue


async def _board(session):
    """A scored benchmark's one stored board row and its assembled document."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    [stored] = await _boards(session, benchmark)
    return benchmark, stored


async def test_a_rebuild_keeps_a_mark_set_during_it(session, users):
    """`store_parts` deletes parts a new document lacks; the mark is not one."""
    _, stored = await _board(session)
    await analyze_parts.mark_boards(session, [stored.board_id])
    await analyze_parts.store_parts(session, stored.board_id, stored.document)
    assert set(await analyze_parts.marks_of(session, [stored.board_id])) == {
        stored.board_id
    }


async def test_a_mark_is_not_part_of_the_document(session, users):
    """The document a board reads back is the one its refresh stored, mark or none."""
    _, stored = await _board(session)
    await analyze_parts.mark_boards(session, [stored.board_id])
    assert (
        await analyze_parts.read_document(session, stored.board_id) == stored.document
    )
    assert analyze_parts.assemble([(analyze_parts.MARK, {"why": "data"})]) == {}


async def test_clearing_a_mark_only_clears_the_mark_it_saw(session, users):
    """A mark set after a rebuild read it has a new digest, so the clear leaves it."""
    _, stored = await _board(session)
    await analyze_parts.mark_boards(session, [stored.board_id])
    seen = (await analyze_parts.marks_of(session, [stored.board_id]))[stored.board_id][
        0
    ]
    await analyze_parts.mark_boards(session, [stored.board_id])
    assert not await analyze_parts.clear_mark(session, stored.board_id, seen)
    now = (await analyze_parts.marks_of(session, [stored.board_id]))[stored.board_id][0]
    assert now != seen
    assert await analyze_parts.clear_mark(session, stored.board_id, now)
    assert await analyze_parts.marks_of(session, [stored.board_id]) == {}


async def test_a_definition_mark_is_never_weakened_to_a_data_mark(session, users):
    """A job end after a group save must not make the old page servable again."""
    _, stored = await _board(session)
    await analyze_parts.mark_boards(
        session, [stored.board_id], analyze_parts.DEFINITION
    )
    await analyze_parts.mark_boards(session, [stored.board_id])
    why = (await analyze_parts.marks_of(session, [stored.board_id]))[stored.board_id][1]
    assert why == analyze_parts.DEFINITION
    assert not analyze_parts.serves_stored_page(why)
    assert analyze_parts.serves_stored_page(analyze_parts.DATA)


async def test_a_placeholder_holds_only_its_mark(session, users):
    """A board with a mark and no `board` part is not built."""
    _, stored = await _board(session)
    assert await analyze_parts.built_boards(session, [stored.board_id]) == {
        stored.board_id
    }
    await session.execute(
        sa.delete(AnalyzeBoardPart).where(AnalyzeBoardPart.board_id == stored.board_id)
    )
    await analyze_parts.mark_boards(session, [stored.board_id])
    assert await analyze_parts.built_boards(session, [stored.board_id]) == set()


async def test_deleting_a_board_row_deletes_its_mark(session, users):
    """The board row's delete trigger removes every part, the mark included."""
    benchmark, stored = await _board(session)
    await analyze_parts.mark_boards(session, [stored.board_id])
    await session.execute(
        sa.delete(AnalyzeGroupStats).where(
            AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id
        )
    )
    assert await analyze_parts.marks_of(session, [stored.board_id]) == {}
