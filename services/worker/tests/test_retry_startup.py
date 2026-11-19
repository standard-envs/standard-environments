"""Startup retry drain supervision."""

from unittest.mock import AsyncMock

from ge_worker import main


async def test_a_failed_drain_is_restarted_after_a_failure_wait(monkeypatch) -> None:
    """An unexpected drain failure is restarted instead of being left until shutdown."""
    drain = AsyncMock(side_effect=[RuntimeError("stopped"), None])
    sleep = AsyncMock()
    monkeypatch.setattr(main, "_drain_automatic_retries", drain)
    service = object()

    await main._supervise_automatic_retry_drain(service, sleep=sleep)

    assert drain.await_count == 2
    sleep.assert_awaited_once_with(5)


async def test_a_held_source_escalates_and_the_drain_reports_completion(caplog) -> None:
    """A source held beyond the existing retry window is reported, then counted."""
    import logging
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api.services.run_group_retries import AutomaticRetryBatchResult

    source = uuid4()
    held = AutomaticRetryBatchResult(0, 0, 0, 0, held=(source,))
    decided = AutomaticRetryBatchResult(1, 0, 1, 0, sources=(source,))
    empty = AutomaticRetryBatchResult(0, 0, 0, 0)
    service = SimpleNamespace(
        automatic_retry_batch=AsyncMock(
            side_effect=[item for _ in range(5) for item in (held, empty)]
            + [decided, empty]
        )
    )
    with caplog.at_level(logging.INFO, logger="ge_worker"):
        await main._drain_automatic_retries(service, sleep=AsyncMock())
    assert any(
        record.levelno == logging.ERROR and str(source) in record.message
        for record in caplog.records
    )
    assert any(
        "decided=1" in record.message
        and "held_retried=5" in record.message
        and "batches=12" in record.message
        for record in caplog.records
    )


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
