"""The shared ask loop, run through each consumer's own wiring: a failed pass backs
off and doubles, and an idle queue waits for an event with no timer."""

from __future__ import annotations

import asyncio
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_run_group_summary_consumer import WAKE_DEADLINE_SECONDS

from ge_api.services import (
    ask_consumer,
    board_keys,
    campaign_follow_asks,
    comparison_asks,
    run_group_summaries,
    run_list_rows,
)
from ge_api.services.worker_wakes import LIVE_CHANNEL, WorkerWakes

#: Each consumer: its module, its loop, the names of its start ask and its pass, the
#: gap it leaves after a pass that did work, and the subject its asks wake it on.
CONSUMERS: dict[str, tuple[ModuleType, Any, str, str, list[float], str]] = {
    "run group summaries": (
        run_group_summaries,
        run_group_summaries.run_group_summaries,
        "ask_for_stale_rows",
        "drain_asks",
        [run_group_summaries.SPACING_SECONDS],
        run_group_summaries.SUMMARY_SUBJECT,
    ),
    "run list rows": (
        run_list_rows,
        run_list_rows.run_list_rows,
        "ask_for_stale_rows",
        "drain_run_asks",
        [],
        run_list_rows.RUN_LIST_SUBJECT,
    ),
    "campaign follows": (
        campaign_follow_asks,
        campaign_follow_asks._campaign_follow_asks,
        "_nothing_stale",
        "drain_follow_asks",
        [],
        campaign_follow_asks.FOLLOW_SUBJECT,
    ),
    "campaign comparisons": (
        campaign_follow_asks,
        campaign_follow_asks._campaign_comparisons,
        "seed_campaign_comparisons",
        "drain_campaign_comparisons",
        [],
        campaign_follow_asks.CAMPAIGN_COMPARISON_SUBJECT,
    ),
    "comparison asks": (
        comparison_asks,
        comparison_asks.comparison_asks,
        "_nothing_stale",
        "drain_comparison_asks",
        [],
        comparison_asks.COMPARISON_SUBJECT,
    ),
    "public Analyze asks": (
        board_keys,
        board_keys._public_asks,
        "seed_missing_authorized_asks",
        "drain_public_asks",
        [],
        board_keys.PAGE_KEY_SUBJECT,
    ),
    "public rounds asks": (
        board_keys,
        board_keys._public_round_asks,
        "seed_missing_round_asks",
        "drain_public_round_asks",
        [],
        board_keys.PAGE_KEY_SUBJECT,
    ),
    "reader page asks": (
        board_keys,
        board_keys._reader_page_asks,
        "seed_reader_page_asks",
        "drain_reader_page_asks",
        [],
        board_keys.PAGE_KEY_SUBJECT,
    ),
    "page key asks": (
        board_keys,
        board_keys._page_key_asks,
        "_nothing_stale",
        "drain_page_key_asks",
        [],
        board_keys.PAGE_KEY_SUBJECT,
    ),
}


@pytest.mark.parametrize("consumer", list(CONSUMERS))
async def test_each_consumer_backs_off_on_failure_and_idles_with_no_timer(
    monkeypatch, consumer
) -> None:
    """The start ask runs once; two failed passes rest 1 s then 2 s, the clearing pass
    leaves its gap, and the idle wait after it has no deadline."""
    module, loop, start, drain, gap, _subject = CONSUMERS[consumer]
    wakes = WorkerWakes()
    wakes.resync()
    outcomes = [(True, True), (True, True), (True, False)]
    rests: list[float] = []
    delays: list[float | None] = []
    stop = asyncio.Event()

    async def passing(_factory: object) -> tuple[bool, bool]:
        """Fail twice, then clear the ask; an empty queue finds no work."""
        return outcomes.pop(0) if outcomes else (False, False)

    async def resting(_stop: asyncio.Event, seconds: float) -> None:
        """Record the backoff and retry at once."""
        rests.append(seconds)

    async def waiting(_changed, _stop, delay: float | None) -> None:
        """Record the idle wait's deadline, then stop the loop."""
        delays.append(delay)
        stop.set()

    monkeypatch.setattr(ask_consumer, "worker_wakes", wakes)
    started = AsyncMock()
    monkeypatch.setattr(module, start, started)
    monkeypatch.setattr(module, drain, passing)
    monkeypatch.setattr(ask_consumer, "rest", resting)
    monkeypatch.setattr(ask_consumer, "wait_for_change", waiting)
    await asyncio.wait_for(loop(object(), stop), WAKE_DEADLINE_SECONDS)

    assert rests == [1.0, 2.0, *gap]
    assert delays == [None]
    started.assert_awaited_once()


@pytest.mark.parametrize("consumer", list(CONSUMERS))
async def test_an_ask_landing_during_a_pass_starts_the_next_pass_with_no_new_event(
    monkeypatch, consumer
) -> None:
    """A notice that lands while a pass reads its queue is kept, so the pass after it
    starts with no further notice."""
    module, loop, start, drain, _gap, subject = CONSUMERS[consumer]
    wakes = WorkerWakes()
    wakes.resync()
    entered, release, again = asyncio.Event(), asyncio.Event(), asyncio.Event()
    passes: list[int] = []

    async def passing(_factory: object) -> tuple[bool, bool]:
        """Hold the first pass open, read an empty queue, and report no work."""
        passes.append(len(passes))
        if len(passes) == 1:
            entered.set()
            await release.wait()
        else:
            again.set()
        return False, False

    monkeypatch.setattr(ask_consumer, "worker_wakes", wakes)
    monkeypatch.setattr(module, start, AsyncMock())
    monkeypatch.setattr(module, drain, passing)
    stop = asyncio.Event()
    running = asyncio.create_task(loop(object(), stop))
    try:
        await asyncio.wait_for(entered.wait(), WAKE_DEADLINE_SECONDS)
        wakes.receive(None, 0, LIVE_CHANNEL, subject)
        release.set()
        await asyncio.wait_for(again.wait(), WAKE_DEADLINE_SECONDS)
    finally:
        stop.set()
        await asyncio.wait_for(running, WAKE_DEADLINE_SECONDS)

    assert len(passes) == 2


@pytest.mark.parametrize("consumer", list(CONSUMERS))
async def test_a_start_ask_that_fails_rests_one_backoff_and_runs_before_any_pass(
    monkeypatch, consumer
) -> None:
    """A start ask that raises once is awaited again after one 1 s rest, and no pass
    runs before it succeeds."""
    module, loop, start, drain, _gap, _subject = CONSUMERS[consumer]
    wakes = WorkerWakes()
    wakes.resync()
    started = AsyncMock(side_effect=[RuntimeError("down"), None])
    rests: list[float] = []
    starts_at_pass: list[int] = []
    stop = asyncio.Event()

    async def passing(_factory: object) -> tuple[bool, bool]:
        """Record how many start asks had run, and find no work."""
        starts_at_pass.append(started.await_count)
        return False, False

    async def resting(_stop: asyncio.Event, seconds: float) -> None:
        """Record the backoff and retry at once."""
        rests.append(seconds)

    async def waiting(_changed, _stop, _delay: float | None) -> None:
        """Stop the loop at its idle wait."""
        stop.set()

    monkeypatch.setattr(ask_consumer, "worker_wakes", wakes)
    monkeypatch.setattr(module, start, started)
    monkeypatch.setattr(module, drain, passing)
    monkeypatch.setattr(ask_consumer, "rest", resting)
    monkeypatch.setattr(ask_consumer, "wait_for_change", waiting)
    await asyncio.wait_for(loop(object(), stop), WAKE_DEADLINE_SECONDS)

    assert started.await_count == 2
    assert rests == [1.0]
    assert starts_at_pass == [2]


async def test_follow_notice_runs_while_a_campaign_comparison_build_is_held(
    monkeypatch,
) -> None:
    """A pending comparison must leave follow and publication asks free to run."""
    wakes = WorkerWakes()
    wakes.resync()
    entered, release, followed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    passes = 0

    async def follow(_factory: object) -> tuple[bool, bool]:
        """Recognize the follow pass caused by the notification."""
        nonlocal passes
        passes += 1
        if passes == 2:
            followed.set()
        return False, False

    async def compare(_factory: object) -> tuple[bool, bool]:
        """Hold the comparison build until the follow has had its chance to run."""
        entered.set()
        await release.wait()
        return False, False

    monkeypatch.setattr(ask_consumer, "worker_wakes", wakes)
    monkeypatch.setattr(campaign_follow_asks, "seed_campaign_comparisons", AsyncMock())
    monkeypatch.setattr(campaign_follow_asks, "drain_follow_asks", follow)
    monkeypatch.setattr(campaign_follow_asks, "drain_campaign_comparisons", compare)
    stop = asyncio.Event()
    running = asyncio.create_task(
        campaign_follow_asks.campaign_follows(async_sessionmaker(), stop)
    )
    try:
        await asyncio.wait_for(entered.wait(), 0.2)
        wakes.receive(None, 0, LIVE_CHANNEL, campaign_follow_asks.FOLLOW_SUBJECT)
        await asyncio.wait_for(followed.wait(), 0.2)
        assert not release.is_set()
    finally:
        stop.set()
        release.set()
        await asyncio.wait_for(running, 0.2)

    assert passes == 2


async def test_page_key_wake_serves_each_independent_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The control worker drains each independent queue on a page-key wake."""
    drained: set[str] = set()

    async def serve(queue: ask_consumer.AskQueue, stop: asyncio.Event) -> None:
        """Dispatch one pass for a matching subscription."""
        if queue.subject == "queue:analyze-page-keys":
            await queue.drain()

    def record(name: str) -> Any:
        """Record the queue that received work from the control entry point."""

        async def drain(_factory: object) -> tuple[bool, bool]:
            """Mark the queue as served."""
            drained.add(name)
            return False, False

        return drain

    monkeypatch.setattr(board_keys, "serve_asks", serve)
    for name in ("page_key", "public", "public_round", "reader_page"):
        monkeypatch.setattr(
            board_keys, f"drain_{name}_asks", record(name), raising=False
        )
    await asyncio.wait_for(
        board_keys.page_key_asks(async_sessionmaker(), asyncio.Event()),
        WAKE_DEADLINE_SECONDS,
    )
    assert drained == {"page_key", "public", "public_round", "reader_page"}
