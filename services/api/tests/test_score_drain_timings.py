"""The score drain's timing frames: measurements are held until the projection
commits, merged out of released savepoints, and logged with the commit window."""

from __future__ import annotations

from typing import Any
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from score_drain_support import Clock, SyncSession, _lines
from sqlalchemy.orm import Session

from ge_api.db import session as session_module
from ge_api.services import score_projection as sp

VALUES = tuple(range(20))


def _line(clock: Clock, values: tuple[int, ...] | None = VALUES) -> sp._DrainLine:
    """A drain line on *clock* holding *values*, None while its drain is unfinished."""
    return sp._DrainLine(clock, values)


def _held(logger: Mock) -> list[int]:
    """The commit window, in ms, each logged line carried as its last argument."""
    return [call.args[-1] for call in logger.info.call_args_list]


@pytest.mark.parametrize(
    ("event", "listener", "function", "args"),
    [
        pytest.param(
            "after_commit",
            "_log_score_drain_timings",
            "commit_drain_timings",
            ("session",),
            id="commit",
        ),
        pytest.param(
            "after_transaction_end",
            "_end_score_drain_timings",
            "discard_drain_timings",
            ("session", "transaction"),
            id="transaction-end",
        ),
    ],
)
def test_the_session_events_hand_the_timing_functions_their_arguments(
    monkeypatch, event, listener, function, args
) -> None:
    """Each timing function is reached by a listener registered on `Session`, which
    passes it the session, and the ended transaction for the end event."""
    hook = getattr(session_module, listener)
    called = Mock()
    monkeypatch.setattr(sp, function, called)

    hook(*args)

    assert sa.event.contains(Session, event, hook)
    called.assert_called_once_with(*args)


@pytest.mark.parametrize(
    ("values", "projected_at", "held"),
    [
        pytest.param(None, 2.0, None, id="unfinished-logs-nothing"),
        pytest.param(VALUES, None, 0, id="nothing-committed-holds-zero"),
        pytest.param(VALUES, 2.0, 3000, id="commit-window-in-ms"),
    ],
)
def test_a_line_logs_its_measurements_and_the_commit_window(
    monkeypatch, values, projected_at, held
) -> None:
    """A finished drain logs its values and the time since its projection ended, zero
    when none committed; an unfinished one logs nothing."""
    logger, clock = _lines(monkeypatch), Clock()
    clock.now = 5.0

    _line(clock, values).log(projected_at)

    if held is None:
        logger.info.assert_not_called()
        return
    message, *args = logger.info.call_args.args
    assert args == [*VALUES, held]
    assert message.count("%d") == len(args)


def test_a_projection_is_noted_once_per_transaction_at_its_first_end(
    monkeypatch,
) -> None:
    """The first projection end a line records in a transaction stands, as the frame of
    the savepoint it ran in."""
    _lines(monkeypatch)
    clock, session = Clock(), SyncSession()
    line = _line(clock)
    clock.now = 1.0
    sp._note_projection(session, line)
    clock.now = 4.0
    sp._note_projection(session, line)
    savepoint = session.savepoint()
    clock.now = 6.0
    sp._note_projection(session, line)

    assert session.info[sp._DRAIN_TIMING_KEY] == {
        session.root: {line: 1.0},
        savepoint: {line: 6.0},
    }


def test_a_commit_with_no_frames_logs_nothing(monkeypatch) -> None:
    """A commit with no held measurements, or an emptied registry, logs nothing."""
    logger, session = _lines(monkeypatch), SyncSession()

    sp.commit_drain_timings(session)
    session.info[sp._DRAIN_TIMING_KEY] = {}
    sp.commit_drain_timings(session)

    logger.info.assert_not_called()


@pytest.mark.parametrize(
    ("parent_end", "kept"),
    [
        pytest.param(None, 3.0, id="parent-had-none"),
        pytest.param(5.0, 3.0, id="savepoint-ended-first"),
        pytest.param(2.0, 2.0, id="parent-ended-first"),
    ],
)
def test_a_released_savepoint_merges_its_earliest_end_into_its_parent(
    monkeypatch, parent_end, kept
) -> None:
    """Releasing a savepoint moves its lines into the parent's frame at the earlier
    end, logs nothing and drops its own frame."""
    logger, clock, session = _lines(monkeypatch), Clock(), SyncSession()
    line = _line(clock)
    savepoint = session.savepoint()
    frames: dict[Any, dict[Any, float]] = {savepoint: {line: 3.0}}
    if parent_end is not None:
        frames[session.root] = {line: parent_end}
    session.info[sp._DRAIN_TIMING_KEY] = frames

    sp.commit_drain_timings(session)

    assert session.info[sp._DRAIN_TIMING_KEY] == {session.root: {line: kept}}
    logger.info.assert_not_called()


def test_a_root_commit_logs_every_held_line_with_its_commit_window(
    monkeypatch,
) -> None:
    """The root commit logs each held line against its own projection end and drops
    the registry."""
    logger, clock, session = _lines(monkeypatch), Clock(), SyncSession()
    first, second = _line(clock), _line(clock)
    savepoint = session.savepoint()
    session.info[sp._DRAIN_TIMING_KEY] = {
        session.root: {first: 4.0},
        savepoint: {second: 1.0},
    }
    session.nested.clear()
    clock.now = 10.0

    sp.commit_drain_timings(session)

    assert sorted(_held(logger)) == [6000, 9000]
    assert sp._DRAIN_TIMING_KEY not in session.info


def test_discarding_without_a_registry_does_nothing(monkeypatch) -> None:
    """A transaction that ended with no held measurements has nothing to log."""
    logger, session = _lines(monkeypatch), SyncSession()

    sp.discard_drain_timings(session, session.savepoint())

    logger.info.assert_not_called()
    assert session.info == {}


def test_a_discarded_savepoint_logs_its_lines_with_no_commit_window(
    monkeypatch,
) -> None:
    """A rolled-back savepoint logs its own completed drains with zero hold time and
    leaves the other frames held."""
    logger, clock, session = _lines(monkeypatch), Clock(), SyncSession()
    kept, dropped, unfinished = _line(clock), _line(clock), _line(clock, None)
    savepoint = session.savepoint()
    other = session.savepoint()
    session.info[sp._DRAIN_TIMING_KEY] = {
        session.root: {kept: 1.0},
        savepoint: {dropped: 2.0, unfinished: 2.5},
        other: {},
    }
    clock.now = 9.0

    sp.discard_drain_timings(session, savepoint)

    assert _held(logger) == [0]
    assert session.info[sp._DRAIN_TIMING_KEY] == {session.root: {kept: 1.0}, other: {}}


def test_a_discarded_root_logs_every_line_and_drops_the_registry(
    monkeypatch,
) -> None:
    """An ended root transaction logs each line still held, with zero hold time."""
    logger, clock, session = _lines(monkeypatch), Clock(), SyncSession()
    first, second = _line(clock), _line(clock)
    savepoint = session.savepoint()
    session.info[sp._DRAIN_TIMING_KEY] = {
        session.root: {first: 1.0},
        savepoint: {second: 2.0},
    }

    sp.discard_drain_timings(session, session.root)

    assert _held(logger) == [0, 0]
    assert sp._DRAIN_TIMING_KEY not in session.info


@pytest.mark.parametrize(
    ("raised", "held_in_frame", "logged"),
    [
        pytest.param(False, True, False, id="projected-waits-for-commit"),
        pytest.param(True, True, True, id="raised-logs-at-exit"),
        pytest.param(False, False, True, id="no-projection-logs-at-exit"),
    ],
)
def test_a_finished_drain_logs_now_unless_a_commit_will_log_it(
    monkeypatch, raised, held_in_frame, logged
) -> None:
    """A drain that projected and returned stays held for its commit; one that raised
    or projected nothing logs at exit, with no frame still naming it."""
    logger, clock, session = _lines(monkeypatch), Clock(), SyncSession()
    line = _line(clock)
    if held_in_frame:
        session.info[sp._DRAIN_TIMING_KEY] = {session.root: {line: 1.0}}

    sp._finish_drain_line(session, line, raised)

    assert logger.info.called is logged
    if logged:
        assert _held(logger) == [0]
    frames = session.info.get(sp._DRAIN_TIMING_KEY, {}).values()
    assert any(line in frame for frame in frames) is not logged
