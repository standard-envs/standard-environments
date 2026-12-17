"""The reconcile's idle probe answers before any run or round history is read."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import visitors

from ge_worker import human_reviews
from ge_worker.human_reviews import prepare_reviews

_CAPTURE = {
    "human_review_requests",
    "human_review_capture_state",
    "human_review_recipients",
}


def _tables(statement: Any) -> set[str]:
    """Name every table a statement reads."""
    return {n.name for n in visitors.iterate(statement) if isinstance(n, sa.Table)}


def _answer(*, idle: bool | None = None) -> MagicMock:
    """A result answering the probe with *idle* and the full selector with no rows."""
    result = MagicMock()
    result.scalar_one.return_value = idle
    result.all.return_value = []
    return result


def _session(*answers: Any) -> tuple[MagicMock, MagicMock]:
    """A sessionmaker whose one session returns *answers* in order."""
    sessions = MagicMock()
    session = sessions.return_value.__aenter__.return_value
    session.execute = AsyncMock(side_effect=list(answers))
    return sessions, session


@pytest.mark.parametrize("deployment", ["prod", "dev"])
async def test_idle_probe_stops_before_the_history_selector(
    deployment: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An idle answer ends the pass after one statement over the capture tables."""
    expand = AsyncMock()
    monkeypatch.setattr(human_reviews, "expand_requests", expand)
    sessions, session = _session(_answer(idle=True))
    with caplog.at_level("INFO", logger=human_reviews.__name__):
        prepared = await prepare_reviews(
            sessions, MagicMock(), MagicMock(), deployment=deployment
        )
    assert prepared == 0
    (call,) = session.execute.await_args_list
    assert _tables(call.args[0]) == _CAPTURE
    bound = call.args[0].compile(dialect=postgresql.dialect()).params
    assert list(bound.values()) == [deployment]
    session.rollback.assert_awaited_once()
    session.commit.assert_not_awaited()
    expand.assert_not_awaited()
    assert f"human review idle deployment={deployment}" in caplog.text


async def test_probe_asks_not_raw_or_unseeded_or_a_recipient_here() -> None:
    """Idle is NOT (a raw request OR seeding unfinished OR a recipient here)."""
    sessions, session = _session(_answer(idle=True))
    await prepare_reviews(sessions, MagicMock(), MagicMock(), deployment="prod")
    compiled = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert " ".join(str(compiled).split()) == (
        "SELECT NOT ((EXISTS (SELECT * FROM human_review_requests)) "
        "OR NOT (EXISTS (SELECT * FROM human_review_capture_state "
        "WHERE human_review_capture_state.seed_completed_at IS NOT NULL)) "
        "OR (EXISTS (SELECT * FROM human_review_recipients "
        "WHERE human_review_recipients.deployment = %(deployment_1)s))) AS anon_1"
    )


async def test_busy_probe_runs_the_full_selector_next() -> None:
    """A busy answer leaves the full selector, with its history reads, to run next."""
    sessions, session = _session(_answer(idle=False), _answer())
    prepared = await prepare_reviews(
        sessions, MagicMock(), MagicMock(), deployment="prod"
    )
    assert prepared == 0
    probe, selector = (call.args[0] for call in session.execute.await_args_list)
    assert _tables(probe) == _CAPTURE
    assert {"run_groups", "human_review_collections"} <= _tables(selector)


async def test_probe_failure_falls_back_to_the_due_pick() -> None:
    """A probe error rolls back and takes the plain due pick, as a shadow error does."""
    sessions, session = _session(sa.exc.SQLAlchemyError("probe unavailable"), [])
    prepared = await prepare_reviews(
        sessions, MagicMock(), MagicMock(), deployment="prod"
    )
    assert prepared == 0
    probe, pick = (call.args[0] for call in session.execute.await_args_list)
    assert _tables(probe) == _CAPTURE
    assert "run_groups" in _tables(pick)
    assert not _tables(pick) & _CAPTURE
    session.rollback.assert_awaited_once()


async def test_a_job_finish_never_asks_the_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A finish names its job, so it goes straight to that job's pick."""
    probe = AsyncMock(return_value=True)
    monkeypatch.setattr(human_reviews, "_is_idle", probe)
    sessions, session = _session(_answer())
    await prepare_reviews(
        sessions, MagicMock(), MagicMock(), deployment="prod", job_id=uuid4()
    )
    probe.assert_not_awaited()
    (call,) = session.execute.await_args_list
    assert "run_groups" in _tables(call.args[0])
