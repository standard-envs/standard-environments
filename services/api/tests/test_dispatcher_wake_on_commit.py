"""An asked dispatcher wake is sent inside the commit that asked for it."""

from __future__ import annotations

from unittest.mock import Mock

from sqlalchemy.orm import Session

from ge_api.db.session import wake_dispatcher_on_commit
from ge_api.services.worker_wakes import DISPATCHER_SUBJECT, QUEUE_CHANNEL


def _session() -> Session:
    """A real session, with its commit hooks, that records SQL instead of sending it."""
    session = Session()
    session.execute = Mock()  # type: ignore[method-assign]
    return session


def _sent(session: Session) -> list[tuple[object, ...]]:
    """The channel and payload of each notice the session sent."""
    calls = session.execute.call_args_list  # type: ignore[attr-defined]
    return [tuple(call.args[0].compile().params.values()) for call in calls]


NOTICE = (QUEUE_CHANNEL, DISPATCHER_SUBJECT)


def test_an_asked_wake_is_sent_once_by_the_commit() -> None:
    """The commit that asked sends one notice, however often it asked; the next none."""
    session = _session()
    wake_dispatcher_on_commit(session)
    wake_dispatcher_on_commit(session)
    assert _sent(session) == []

    session.begin()
    session.commit()
    session.begin()
    session.commit()

    assert _sent(session) == [NOTICE]


def test_a_rolled_back_ask_sends_nothing() -> None:
    """A rolled-back change gave the dispatcher no work, then or at a later commit."""
    session = _session()
    session.begin()
    wake_dispatcher_on_commit(session)
    session.rollback()
    session.begin()
    session.commit()

    assert _sent(session) == []


def test_a_savepoint_leaves_the_notice_to_the_outer_commit() -> None:
    """Releasing a savepoint sends nothing, so an outer rollback still can undo it."""
    session = _session()
    session.begin()
    with session.begin_nested():
        wake_dispatcher_on_commit(session)
    assert _sent(session) == []

    session.commit()

    assert _sent(session) == [NOTICE]
