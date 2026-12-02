"""The score drain starts when rows queue; a failed start is asked for again."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.services import score_drain
from ge_api.services.score_drain import START_PASS

Work = Callable[[], Awaitable[object]]
SESSIONS = cast(async_sessionmaker[AsyncSession], SimpleNamespace())


class _Beside:
    """What the drain hands the background runner: runs and retries, in order."""

    def __init__(self) -> None:
        """Start with nothing scheduled and nothing started."""
        self.runs: list[tuple[Work, str]] = []
        self.retries: list[tuple[Work, str, object]] = []
        self.events: list[str] = []
        self.waits: object = False
        self.read_with: list[object] = []

    def run(self, start: Work, what: str) -> None:
        """Record the work the drain asked to run in the background."""
        self.runs.append((start, what))

    def retry(self, attempt: Work, what: str, key: object) -> None:
        """Record the retry the drain asked for."""
        self.retries.append((attempt, what, key))

    async def queue_waits(self, sessions: object) -> bool:
        """Answer whether a change waits (or fail, when *waits* is an exception)."""
        self.read_with.append(sessions)
        if isinstance(self.waits, Exception):
            raise self.waits
        return cast(bool, self.waits)

    def starter(self, *, fails: bool = False) -> Callable[[], Awaitable[None]]:
        """A starter that notes it ran, and fails when asked."""

        async def start() -> None:
            """Start the drain."""
            self.events.append("started")
            if fails:
                raise RuntimeError("boom")

        return start


@pytest.fixture
def beside(monkeypatch: pytest.MonkeyPatch) -> _Beside:
    """The drain's background runner replaced by a recorder, its globals reset."""
    recorder = _Beside()
    monkeypatch.setattr(score_drain, "run_beside", recorder.run)
    monkeypatch.setattr(score_drain, "retry_beside", recorder.retry)
    monkeypatch.setattr(score_drain, "_starter", None)
    monkeypatch.setattr(score_drain, "_sessions", None)
    monkeypatch.setattr(
        "ge_api.services.score_projection.queue_waits", recorder.queue_waits
    )
    return recorder


def test_a_commit_asks_for_the_drain_through_its_session_info() -> None:
    """The flag the commit hook reads is set on the session's own info."""
    info: dict[str, Any] = {}
    score_drain.request_score_drain(
        cast(AsyncSession, SimpleNamespace(sync_session=SimpleNamespace(info=info)))
    )
    assert info == {score_drain.DRAIN_KEY: True}


def test_a_process_with_no_starter_cannot_drain_and_starts_nothing(
    beside: _Beside,
) -> None:
    """With no starter the commit projects itself: nothing is scheduled."""
    assert score_drain.can_drain() is False
    score_drain.start_score_drain()
    assert beside.runs == []


async def test_a_named_starter_makes_a_commit_start_the_drain(beside: _Beside) -> None:
    """The background start awaits the process's starter and reports it started."""
    score_drain.set_score_drain_starter(beside.starter())
    assert score_drain.can_drain() is True
    score_drain.start_score_drain()
    [(start, what)] = beside.runs
    assert what == "score drain start"
    assert await start() is True
    assert beside.events == ["started"]


async def test_a_failed_start_is_logged_and_asks_the_start_pass_to_retry(
    beside: _Beside, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A starter that raises is logged, not raised, and the start pass retries once."""
    monkeypatch.setattr(score_drain, "_sessions", SESSIONS)
    score_drain.set_score_drain_starter(beside.starter(fails=True))
    score_drain.start_score_drain()
    with caplog.at_level(logging.WARNING, logger=score_drain.logger.name):
        assert await beside.runs[0][0]() is False
    assert "score drain start failed: RuntimeError: boom" in caplog.text
    assert [(what, key) for _, what, key in beside.retries] == [
        (START_PASS, START_PASS)
    ]


async def test_a_failed_start_in_a_process_with_no_start_pass_asks_no_retry(
    beside: _Beside,
) -> None:
    """Only a process that ran a start pass has sessions to retry it over."""
    score_drain.set_score_drain_starter(beside.starter(fails=True))
    score_drain.start_score_drain()
    assert await beside.runs[0][0]() is False
    assert beside.retries == []


async def test_the_retry_reads_the_queue_over_this_processs_sessions(
    beside: _Beside, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retry the start pass is asked for reads over the sessions it was given."""
    monkeypatch.setattr(score_drain, "_sessions", SESSIONS)
    score_drain.set_score_drain_starter(beside.starter(fails=True))
    score_drain.start_score_drain()
    await beside.runs[0][0]()
    assert await beside.retries[0][0]() is False
    assert beside.read_with == [SESSIONS]


async def test_unsetting_the_starter_turns_the_start_pass_retry_off(
    beside: _Beside, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no starter named any more, a failed start no longer asks for a retry."""
    monkeypatch.setattr(score_drain, "_sessions", SESSIONS)
    score_drain.set_score_drain_starter(None)
    assert await score_drain._start(beside.starter(fails=True)) is False
    assert beside.retries == []


async def test_nothing_waiting_starts_nothing(beside: _Beside) -> None:
    """The start pass asks the starter only when an untried change waits."""
    score_drain.set_score_drain_starter(beside.starter())
    assert await score_drain.ask_waiting_drain(SESSIONS) is False
    assert beside.events == []


async def test_a_waiting_change_in_a_process_with_no_starter_starts_nothing(
    beside: _Beside,
) -> None:
    """A process that cannot drain leaves the queued change for one that can."""
    beside.waits = True
    assert await score_drain.ask_waiting_drain(SESSIONS) is False
    assert beside.retries == []


async def test_a_waiting_change_starts_the_drain(beside: _Beside) -> None:
    """A change that waits makes the start pass start the drain and say it did."""
    beside.waits = True
    score_drain.set_score_drain_starter(beside.starter())
    assert await score_drain.ask_waiting_drain(SESSIONS) is True
    assert beside.events == ["started"]


async def test_a_failed_queue_read_asks_the_retry_and_raises(
    beside: _Beside, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read that fails is raised to the caller, after one retry is asked for."""
    monkeypatch.setattr(score_drain, "_sessions", SESSIONS)
    beside.waits = OSError("db down")
    with pytest.raises(OSError, match="db down"):
        await score_drain.ask_waiting_drain(SESSIONS)
    assert [what for _, what, _ in beside.retries] == [START_PASS]


async def test_a_failed_start_in_the_start_pass_raises_so_the_wait_doubles(
    beside: _Beside, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass's own failed start is raised, and has asked for the retry again."""
    monkeypatch.setattr(score_drain, "_sessions", SESSIONS)
    beside.waits = True
    score_drain.set_score_drain_starter(beside.starter(fails=True))
    with pytest.raises(RuntimeError, match="score drain start failed"):
        await score_drain.ask_waiting_drain(SESSIONS)
    assert [what for _, what, _ in beside.retries] == [START_PASS]


async def test_the_start_pass_waits_for_the_startup_projection_even_if_it_failed(
    beside: _Beside,
) -> None:
    """The start pass runs after the projection it follows, whatever its outcome."""

    async def projection() -> None:
        """A start-up projection that fails after it ran."""
        beside.events.append("projection")
        raise RuntimeError("projection failed")

    beside.waits = True
    score_drain.set_score_drain_starter(beside.starter())
    score_drain.ask_waiting_beside(SESSIONS, projection())
    [(start, what)] = beside.runs
    assert what == START_PASS
    await start()
    assert beside.events == ["projection", "started"]


async def test_the_start_pass_with_no_projection_asks_at_once(beside: _Beside) -> None:
    """With nothing to follow, the start pass reads the queue and starts the drain."""
    beside.waits = True
    score_drain.set_score_drain_starter(beside.starter())
    score_drain.ask_waiting_beside(SESSIONS)
    await beside.runs[0][0]()
    assert beside.events == ["started"]
    assert beside.read_with == [SESSIONS]


async def test_the_start_pass_keeps_its_sessions_for_a_failed_start_to_retry_over(
    beside: _Beside,
) -> None:
    """A start that fails after the pass named its sessions asks for the retry."""
    beside.waits = True
    score_drain.set_score_drain_starter(beside.starter(fails=True))
    score_drain.ask_waiting_beside(SESSIONS)
    with pytest.raises(RuntimeError, match="score drain start failed"):
        await beside.runs[0][0]()
    assert [what for _, what, _ in beside.retries] == [START_PASS]
