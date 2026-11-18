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
