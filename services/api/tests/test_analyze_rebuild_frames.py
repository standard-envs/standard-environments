"""An ask waits in the frame of the transaction or savepoint that made it: a released
savepoint merges into its parent, a rolled-back one is discarded, and only the outermost
commit starts work."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db import background
from ge_api.services import analyze_parts, analyze_rebuild
from ge_api.services.analyze_rebuild import (
    REBUILD_KEY,
    RUN_FINISHED_KEY,
    request_rebuilds,
)


async def test_a_rolled_back_savepoint_keeps_its_transactions_rebuild_asks(
    isolated_engine, monkeypatch, caplog
):
    """A released savepoint unions its causes into the outer ask, a rolled-back one
    discards its causes, run-end flag, mark and ask, and outer rollback starts none."""
    started: list[tuple[str, object, bool]] = []

    async def start(kind, owner, run_finished):
        """Record the start instead of calling Temporal."""
        started.append((kind, owner, run_finished))

    monkeypatch.setattr(analyze_rebuild, "_starter", start)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner_a, owner_b = ("benchmark", uuid4()), ("benchmark", uuid4())
    board_a, board_b = uuid4(), uuid4()
    async with factory() as session:
        await analyze_parts.mark_boards(session, [board_a])
        request_rebuilds(session, [owner_a], cause="definition")
        analyze_rebuild.note_held_scores(session, [owner_b, owner_b])
        async with session.begin_nested():
            request_rebuilds(session, [owner_a], cause="removal")
            analyze_rebuild.note_held_scores(session, [owner_b])
        with pytest.raises(RuntimeError):
            async with session.begin_nested():
                await analyze_parts.mark_boards(session, [board_b])
                request_rebuilds(
                    session,
                    [owner_a, owner_b],
                    run_finished=True,
                    cause="run_completion",
                )
                analyze_rebuild.note_held_scores(session, [owner_b])
                raise RuntimeError("this family failed")
        assert analyze_rebuild.rebuild_causes(session) == {
            owner_a: ("definition", "removal")
        }
        assert not [
            r for r in caplog.records if r.name == analyze_rebuild._ask_line.name
        ]
        await session.commit()
        assert analyze_rebuild.rebuild_causes(session) == {}
    async with factory() as session:
        assert set(await analyze_parts.marks_of(session, [board_a, board_b])) == {
            board_a
        }
        await analyze_parts.mark_boards(session, [board_b])
        request_rebuilds(session, [owner_b], cause="definition")
        async with session.begin_nested():
            request_rebuilds(
                session, [owner_b], run_finished=True, cause="run_completion"
            )
            analyze_rebuild.note_held_scores(session, [owner_b])
        await session.rollback()
        assert analyze_rebuild.rebuild_causes(session) == {}
    await background.drain_beside()
    assert started == [(*owner_a, False)]
    assert [
        r.getMessage()
        for r in caplog.records
        if r.name == analyze_rebuild._ask_line.name
    ] == [
        f"analyze rebuild ask kind=benchmark owner={owner_a[1]} "
        "reasons=definition,removal gap_bypass=false",
        f"analyze held score kind=benchmark owner={owner_b[1]} arrivals=2",
    ]


async def test_closing_a_session_or_savepoint_discards_uncommitted_rebuild_asks(
    isolated_engine, monkeypatch
):
    """Closing a session or savepoint without commit drops its asks, including pre-SQL
    asks, while a closed nested savepoint leaves the outer transaction's ask intact."""
    started: list[tuple[str, object, bool]] = []

    async def start(kind, owner, run_finished):
        """Record the start instead of calling Temporal."""
        started.append((kind, owner, run_finished))

    monkeypatch.setattr(analyze_rebuild, "_starter", start)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner_a, owner_b, owner_c = (
        ("benchmark", uuid4()),
        ("benchmark", uuid4()),
        ("benchmark", uuid4()),
    )
    board_a = uuid4()
    async with factory() as session:
        await analyze_parts.mark_boards(session, [board_a])
        request_rebuilds(session, [owner_a], run_finished=True, cause="definition")
    assert analyze_rebuild.rebuild_causes(session) == {}
    assert not (
        {REBUILD_KEY, RUN_FINISHED_KEY, analyze_rebuild._FRAMES_KEY}
        & session.sync_session.info.keys()
    )
    await session.execute(sa.select(1))
    await session.commit()
    await background.drain_beside()
    assert started == []

    request_rebuilds(session, [owner_b], cause="removal")
    await session.close()
    assert analyze_rebuild.rebuild_causes(session) == {}
    assert not (
        {REBUILD_KEY, RUN_FINISHED_KEY, analyze_rebuild._FRAMES_KEY}
        & session.sync_session.info.keys()
    )
    await session.execute(sa.select(1))
    await session.commit()
    await background.drain_beside()
    assert started == []

    await session.execute(sa.select(1))
    assert await analyze_parts.marks_of(session, [board_a]) == {}
    request_rebuilds(session, [owner_a], cause="definition")
    await session.begin_nested()
    request_rebuilds(
        session, [owner_a, owner_c], run_finished=True, cause="run_completion"
    )
    await session.run_sync(lambda s: s.get_nested_transaction().close())
    assert analyze_rebuild.rebuild_causes(session) == {owner_a: ("definition",)}
    await session.commit()
    await session.close()
    await background.drain_beside()
    assert started == [(*owner_a, False)]


async def test_an_ask_made_before_the_first_statement_starts_at_the_commit(
    isolated_engine, monkeypatch
):
    """An ask made before any SQL owns the session's own transaction, so it survives
    the commit and starts the rebuild."""
    started: list[tuple[str, object, bool]] = []

    async def start(kind, owner, run_finished):
        """Record the start instead of calling Temporal."""
        started.append((kind, owner, run_finished))

    monkeypatch.setattr(analyze_rebuild, "_starter", start)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner = ("benchmark", uuid4())
    async with factory() as session:
        request_rebuilds(session, [owner], cause="definition")
        assert session.sync_session.get_transaction() is not None
        assert REBUILD_KEY in session.sync_session.info
        await session.commit()
    await background.drain_beside()
    assert started == [(*owner, False)]


async def test_a_released_savepoint_carries_the_run_end_flag_to_the_outer_commit(
    isolated_engine, monkeypatch, caplog
):
    """A released savepoint's run-end flag merges into the outer ask, so its owner's
    rebuild starts past the gap once the outer commit succeeds."""
    started: list[tuple[str, object, bool]] = []

    async def start(kind, owner, run_finished):
        """Record the start instead of calling Temporal."""
        started.append((kind, owner, run_finished))

    monkeypatch.setattr(analyze_rebuild, "_starter", start)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner = ("benchmark", uuid4())
    async with factory() as session:
        request_rebuilds(session, [owner])
        async with session.begin_nested():
            request_rebuilds(session, [owner], run_finished=True)
        root = analyze_rebuild.root_rebuild_frame(session.sync_session)
        assert root.run_finished == {owner}
        await session.commit()
    await background.drain_beside()
    assert started == [(*owner, True)]
    assert [
        r.getMessage()
        for r in caplog.records
        if r.name == analyze_rebuild._ask_line.name
    ] == [
        f"analyze rebuild ask kind=benchmark owner={owner[1]} "
        "reasons=unknown gap_bypass=true"
    ]


async def test_a_savepoint_released_inside_a_savepoint_asks_at_the_outer_commit(
    isolated_engine, monkeypatch
):
    """An ask released by a savepoint inside a savepoint merges through both frames, so
    it starts past the gap only once the outermost commit succeeds."""
    started: list[tuple[str, object, bool]] = []

    async def start(kind, owner, run_finished):
        """Record the start instead of calling Temporal."""
        started.append((kind, owner, run_finished))

    monkeypatch.setattr(analyze_rebuild, "_starter", start)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner = ("benchmark", uuid4())
    async with factory() as session:
        async with session.begin_nested():
            async with session.begin_nested():
                request_rebuilds(session, [owner], run_finished=True)
            assert analyze_rebuild.rebuild_causes(session) == {}
        assert analyze_rebuild.root_rebuild_frame(
            session.sync_session
        ).run_finished == {owner}
        await background.drain_beside()
        assert started == []
        await session.commit()
    await background.drain_beside()
    assert started == [(*owner, True)]


async def test_a_nested_savepoints_ask_is_dropped_when_the_transaction_rolls_back(
    isolated_engine, monkeypatch
):
    """An ask merged up through two savepoints starts nothing when the outermost
    transaction rolls back, and leaves no frame behind for a later commit."""
    started: list[tuple[str, object, bool]] = []

    async def start(kind, owner, run_finished):
        """Record the start instead of calling Temporal."""
        started.append((kind, owner, run_finished))

    monkeypatch.setattr(analyze_rebuild, "_starter", start)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner = ("benchmark", uuid4())
    async with factory() as session:
        async with session.begin_nested(), session.begin_nested():
            request_rebuilds(session, [owner], run_finished=True)
        assert analyze_rebuild.root_rebuild_frame(
            session.sync_session
        ).run_finished == {owner}
        await session.rollback()
        assert analyze_rebuild.rebuild_causes(session) == {}
        assert not (
            {REBUILD_KEY, RUN_FINISHED_KEY, analyze_rebuild._FRAMES_KEY}
            & session.sync_session.info.keys()
        )
        await session.execute(sa.select(1))
        await session.commit()
    await background.drain_beside()
    assert started == []
