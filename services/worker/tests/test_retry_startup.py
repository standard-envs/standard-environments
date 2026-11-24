"""Worker startup retry supervision."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from db_errors import lock_timeout

from ge_worker import main


@pytest.mark.parametrize("failure_kind", ["batch", "deferred"])
async def test_failure_backoff_precedes_the_next_batch(failure_kind: str) -> None:
    """Both failure paths wait before attempting another batch."""
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api.services.run_group_retries import AutomaticRetryBatchResult

    events: list[str] = []
    empty = AutomaticRetryBatchResult(0, 0, 0, 0)
    deferred = AutomaticRetryBatchResult(0, 0, 0, 0, deferred=(uuid4(),))
    results = iter([deferred, empty, empty] if failure_kind == "deferred" else [empty])
    calls = 0

    async def batch(**kwargs: object) -> AutomaticRetryBatchResult:
        """Record the batch and simulate the selected failure once."""
        nonlocal calls
        events.append("batch")
        calls += 1
        if failure_kind == "batch" and calls == 1:
            raise OSError("database down")
        return next(results)

    async def sleep(delay: float) -> None:
        """Record the wait without introducing a real delay."""
        events.append("sleep")

    await main._drain_automatic_retries(
        SimpleNamespace(automatic_retry_batch=batch), sleep=sleep
    )

    assert events == (
        ["batch", "sleep", "batch"]
        if failure_kind == "batch"
        else ["batch", "batch", "sleep", "batch"]
    )


async def test_runner_start_waits_after_each_failure_then_quits(monkeypatch) -> None:
    """Recover holds once and wait on the schedule until the registry check succeeds."""
    expected_delays = [2, 4, 6, 8, 10, 12, 14]
    delays: list[float] = []

    @asynccontextmanager
    async def expire_at_next_await(delay: float) -> AsyncIterator[None]:
        """Record the configured wait and advance its clock at the next await."""
        delays.append(delay)
        async with asyncio.timeout(0):
            yield

    monkeypatch.setattr(main, "asyncio", SimpleNamespace(timeout=expire_at_next_await))
    prepare = AsyncMock(side_effect=[True] * len(expected_delays) + [False])
    recover = AsyncMock()
    service = SimpleNamespace(
        prepare_runner_images=prepare, recover_held_preparations=recover
    )

    await main._prepare_runner_images_at_start(service, asyncio.Event())

    assert delays == expected_delays
    assert prepare.await_count == len(expected_delays) + 1
    recover.assert_awaited_once()


async def test_runner_start_stops_after_losing_control() -> None:
    """The control-worker stop event ends the failure backoff immediately."""
    stop = asyncio.Event()
    failed = asyncio.Event()

    async def prepare() -> bool:
        """Signal one failed check that would otherwise retry."""
        failed.set()
        return True

    check = AsyncMock(side_effect=prepare)
    service = SimpleNamespace(
        prepare_runner_images=check, recover_held_preparations=AsyncMock()
    )
    startup = asyncio.create_task(main._prepare_runner_images_at_start(service, stop))
    await failed.wait()
    stop.set()
    await asyncio.wait_for(startup, timeout=1)

    check.assert_awaited_once()


async def test_a_failed_drain_is_restarted_after_a_failure_wait(monkeypatch) -> None:
    """An unexpected drain failure is restarted instead of being left until shutdown."""
    drain = AsyncMock(side_effect=[RuntimeError("stopped"), None])
    sleep = AsyncMock()
    monkeypatch.setattr(main, "_drain_automatic_retries", drain)
    service = object()

    await main._supervise_automatic_retry_drain(service, sleep=sleep)

    assert drain.await_count == 2
    assert all(
        call.kwargs.get("sleep") is sleep or sleep in call.args
        for call in drain.await_args_list
    )
    sleep.assert_awaited_once_with(5)


async def test_a_deferred_source_waits_after_healthy_work_then_recovers() -> None:
    """A storage outage skips the source, backs off, then retries it once."""
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api.services.run_group_retries import AutomaticRetryBatchResult

    bad, healthy = uuid4(), uuid4()
    empty = AutomaticRetryBatchResult(0, 0, 0, 0)
    batch = AsyncMock(
        side_effect=[
            AutomaticRetryBatchResult(1, 1, 0, 0, sources=(healthy,), deferred=(bad,)),
            empty,
            AutomaticRetryBatchResult(1, 1, 0, 0, sources=(bad,)),
            empty,
        ]
    )
    service: Any = SimpleNamespace(automatic_retry_batch=batch)
    sleep = AsyncMock()

    await main._drain_automatic_retries(service, sleep=sleep)

    sleep.assert_awaited_once_with(5)
    assert [call.kwargs for call in batch.await_args_list] == [
        {"exclude_source_job_ids": ()},
        {"exclude_source_job_ids": (bad,)},
        {"exclude_source_job_ids": ()},
        {"exclude_source_job_ids": ()},
    ]


async def test_a_persistent_source_outage_backs_off_without_starving_other_work() -> (
    None
):
    """A repeated source failure backs off while later healthy work still commits."""
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api.services.run_group_retries import AutomaticRetryBatchResult

    bad, healthy = uuid4(), uuid4()
    empty = AutomaticRetryBatchResult(0, 0, 0, 0)
    deferred = AutomaticRetryBatchResult(0, 0, 0, 0, deferred=(bad,))
    decided = AutomaticRetryBatchResult(1, 1, 0, 0, sources=(healthy,))
    recovered = AutomaticRetryBatchResult(1, 1, 0, 0, sources=(bad,))
    batch = AsyncMock(
        side_effect=[deferred, decided, empty, deferred, empty, recovered, empty]
    )
    service: Any = SimpleNamespace(automatic_retry_batch=batch)
    sleep = AsyncMock()

    await main._drain_automatic_retries(service, sleep=sleep)

    assert [call.args for call in sleep.await_args_list] == [(5,), (10,)]
    assert [call.kwargs for call in batch.await_args_list] == [
        {"exclude_source_job_ids": ()},
        {"exclude_source_job_ids": (bad,)},
        {"exclude_source_job_ids": (bad,)},
        {"exclude_source_job_ids": ()},
        {"exclude_source_job_ids": (bad,)},
        {"exclude_source_job_ids": ()},
        {"exclude_source_job_ids": ()},
    ]


async def test_a_held_source_is_decided_by_one_waiting_call_and_never_a_sleep(
    caplog,
) -> None:
    """Once the skip-locked batches find nothing else, one call names the held source,
    so Postgres holds that call until the lock is free and the drain never sleeps."""
    import logging
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api.services.run_group_retries import AutomaticRetryBatchResult

    source = uuid4()
    held = AutomaticRetryBatchResult(0, 0, 0, 0, held=(source,))
    decided = AutomaticRetryBatchResult(1, 0, 1, 0, sources=(source,))
    empty = AutomaticRetryBatchResult(0, 0, 0, 0)
    batch = AsyncMock(side_effect=[held, empty, decided, empty])
    service: Any = SimpleNamespace(automatic_retry_batch=batch)
    sleep = AsyncMock()
    with caplog.at_level(logging.INFO, logger="ge_worker"):
        await main._drain_automatic_retries(service, sleep=sleep)
    sleep.assert_not_awaited()
    assert [call.kwargs for call in batch.await_args_list] == [
        {"exclude_source_job_ids": ()},
        {"exclude_source_job_ids": (source,)},
        {"source_job_ids": (source,)},
        {"exclude_source_job_ids": ()},
    ]
    assert any(
        "decided=1" in record.message
        and "held_retried=1" in record.message
        and "batches=4" in record.message
        for record in caplog.records
    )


async def test_a_waiting_call_that_decides_nothing_reports_no_held_source_retried(
    caplog,
) -> None:
    """When a held source's own `finish` decides it first, the waiting call decides
    nothing, so the completion log counts it in neither `decided` nor `held_retried`."""
    import logging
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api.services.run_group_retries import AutomaticRetryBatchResult

    held = AutomaticRetryBatchResult(0, 0, 0, 0, held=(uuid4(),))
    empty = AutomaticRetryBatchResult(0, 0, 0, 0)
    service: Any = SimpleNamespace(
        automatic_retry_batch=AsyncMock(side_effect=[held, empty, empty, empty])
    )
    with caplog.at_level(logging.INFO, logger="ge_worker"):
        await main._drain_automatic_retries(service, sleep=AsyncMock())
    assert any(
        "decided=0" in record.message
        and "held_retried=0" in record.message
        and "batches=4" in record.message
        for record in caplog.records
    )


async def test_a_timed_out_waiting_call_backs_off_then_a_batch_decides_a_freed_source(
    caplog,
) -> None:
    """After a waiting call times out on one stuck lock, the drain backs off once, a
    batch decides the source whose lock freed, and the stuck one is named again."""
    import logging
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api.services.run_group_retries import AutomaticRetryBatchResult

    stuck, freed = uuid4(), uuid4()
    empty = AutomaticRetryBatchResult(0, 0, 0, 0)
    batch = AsyncMock(
        side_effect=[
            AutomaticRetryBatchResult(0, 0, 0, 0, held=(stuck, freed)),
            empty,
            lock_timeout(),
            AutomaticRetryBatchResult(1, 0, 1, 0, sources=(freed,), held=(stuck,)),
            empty,
            AutomaticRetryBatchResult(1, 0, 1, 0, sources=(stuck,)),
            empty,
        ]
    )
    service: Any = SimpleNamespace(automatic_retry_batch=batch)
    sleep = AsyncMock()
    with caplog.at_level(logging.INFO, logger="ge_worker"):
        await main._drain_automatic_retries(service, sleep=sleep)

    sleep.assert_awaited_once_with(5)
    calls = [
        {key: set(ids) for key, ids in call.kwargs.items()}
        for call in batch.await_args_list
    ]
    assert calls == [
        {"exclude_source_job_ids": set()},
        {"exclude_source_job_ids": {stuck, freed}},
        {"source_job_ids": {stuck, freed}},
        {"exclude_source_job_ids": set()},
        {"exclude_source_job_ids": {stuck}},
        {"source_job_ids": {stuck}},
        {"exclude_source_job_ids": set()},
    ]
    assert any(
        "decided=2" in record.message
        and "held_retried=1" in record.message
        and "batches=6" in record.message
        for record in caplog.records
    )


async def test_a_lock_timeout_returns_a_deferred_source_on_the_same_backoff() -> None:
    """A stuck lock's timeout backs off, then the deferred source is eligible again.
    One stuck lock does not keep a recovered source out of the next batch."""
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api.services.run_group_retries import AutomaticRetryBatchResult

    deferred, stuck = uuid4(), uuid4()
    empty = AutomaticRetryBatchResult(0, 0, 0, 0)
    calls: list[dict[str, set]] = []

    async def batch(**kwargs: object) -> AutomaticRetryBatchResult:
        """Record each batch and finish on both the old and the fixed call order."""
        calls.append({key: set(ids) for key, ids in kwargs.items()})
        step = len(calls)
        if step == 1:
            return AutomaticRetryBatchResult(
                0, 0, 0, 0, held=(stuck,), deferred=(deferred,)
            )
        if step == 3:
            raise lock_timeout()
        if step == 4:
            return AutomaticRetryBatchResult(
                1, 1, 0, 0, sources=(deferred,), held=(stuck,)
            )
        if step == 6:
            return AutomaticRetryBatchResult(1, 0, 1, 0, sources=(stuck,))
        return empty

    service: Any = SimpleNamespace(automatic_retry_batch=batch)
    sleep = AsyncMock()

    await main._drain_automatic_retries(service, sleep=sleep)

    sleep.assert_awaited_once_with(5)
    assert calls == [
        {"exclude_source_job_ids": set()},
        {"exclude_source_job_ids": {deferred, stuck}},
        {"source_job_ids": {stuck}},
        {"exclude_source_job_ids": set()},
        {"exclude_source_job_ids": {stuck}},
        {"source_job_ids": {stuck}},
        {"exclude_source_job_ids": set()},
    ]


async def test_a_lock_stuck_through_every_waiting_call_backs_off_further_and_escalates(
    caplog,
) -> None:
    """A batch that re-holds a stuck source does not reset the failure backoff, so the
    waits grow and the drain logs ERROR past the step's maximum retry interval."""
    import logging
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api.services.run_group_retries import AutomaticRetryBatchResult

    stuck = uuid4()
    held = AutomaticRetryBatchResult(0, 0, 0, 0, held=(stuck,))
    empty = AutomaticRetryBatchResult(0, 0, 0, 0)
    timed_out_cycles = [
        step for _ in range(5) for step in (lock_timeout(), held, empty)
    ]
    decided = AutomaticRetryBatchResult(1, 0, 1, 0, sources=(stuck,))
    batch = AsyncMock(side_effect=[held, empty, *timed_out_cycles, decided, empty])
    service: Any = SimpleNamespace(automatic_retry_batch=batch)
    sleep = AsyncMock()
    with caplog.at_level(logging.INFO, logger="ge_worker"):
        await main._drain_automatic_retries(service, sleep=sleep)

    assert [call.args[0] for call in sleep.await_args_list] == [5, 10, 20, 30, 30]
    assert [
        record.levelname
        for record in caplog.records
        if "batch failed" in record.getMessage()
    ] == ["WARNING"] * 4 + ["ERROR"]


async def test_a_storage_outage_through_the_retry_window_escalates(caplog) -> None:
    """A source deferred on every pass keeps the backoff growing, so the drain logs
    ERROR past the step's maximum retry interval, then decides it once storage is up."""
    import logging
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api.services.run_group_retries import AutomaticRetryBatchResult

    bad = uuid4()
    deferred = AutomaticRetryBatchResult(0, 0, 0, 0, deferred=(bad,))
    empty = AutomaticRetryBatchResult(0, 0, 0, 0)
    recovered = AutomaticRetryBatchResult(1, 1, 0, 0, sources=(bad,))
    outage = [step for _ in range(5) for step in (deferred, empty)]
    batch = AsyncMock(side_effect=[*outage, recovered, empty])
    service: Any = SimpleNamespace(automatic_retry_batch=batch)
    sleep = AsyncMock()
    with caplog.at_level(logging.INFO, logger="ge_worker"):
        await main._drain_automatic_retries(service, sleep=sleep)

    assert [call.args[0] for call in sleep.await_args_list] == [5, 10, 20, 30, 30]
    assert [
        record.levelname
        for record in caplog.records
        if "automatic retry backing off" in record.getMessage()
    ] == ["WARNING"] * 4 + ["ERROR"]
    assert batch.await_count == 12


async def test_repeated_drain_crashes_escalate_after_backoff(
    monkeypatch, caplog
) -> None:
    """An unexpectedly dying drain becomes an error after the retry window."""
    import logging

    drain = AsyncMock(side_effect=[RuntimeError("crash")] * 5 + [None])
    monkeypatch.setattr(main, "_drain_automatic_retries", drain)
    with caplog.at_level(logging.WARNING, logger="ge_worker"):
        await main._supervise_automatic_retry_drain(object(), sleep=AsyncMock())
    assert drain.await_count == 6
    assert any(record.levelno == logging.ERROR for record in caplog.records)


async def test_repeated_batch_failures_escalate(monkeypatch, caplog) -> None:
    """A persistently failing batch emits an error before eventual completion."""
    import logging
    from types import SimpleNamespace

    from ge_api.services.run_group_retries import AutomaticRetryBatchResult

    service = SimpleNamespace(
        automatic_retry_batch=AsyncMock(
            side_effect=[OSError("database down")] * 5
            + [AutomaticRetryBatchResult(0, 0, 0, 0)]
        )
    )
    with caplog.at_level(logging.WARNING, logger="ge_worker"):
        await main._drain_automatic_retries(service, sleep=AsyncMock())
    assert any(
        record.levelno == logging.ERROR and "batch failed" in record.message
        for record in caplog.records
    )


async def test_batch_failure_backoff_resets_after_clean_batch() -> None:
    """A clean batch resets the failure backoff attempt counter to its initial delay."""
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api.services.run_group_retries import AutomaticRetryBatchResult

    decided = AutomaticRetryBatchResult(1, 0, 1, 0, sources=(uuid4(),))
    empty = AutomaticRetryBatchResult(0, 0, 0, 0)
    service = SimpleNamespace(
        automatic_retry_batch=AsyncMock(
            side_effect=[
                OSError("db down"),
                OSError("db down"),
                decided,
                OSError("db down"),
                empty,
            ]
        )
    )
    sleep = AsyncMock()

    await main._drain_automatic_retries(service, sleep=sleep)

    assert [call.args[0] for call in sleep.await_args_list] == [5, 10, 5]
