"""The startup pass retries only harnesses whose feed failed."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from ge_api.services.harness_releases import (
    HarnessCatalogUnavailable,
    HarnessSyncOutcome,
    HarnessSyncReport,
)
from ge_worker import main


async def test_start_retries_only_failed_harnesses(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A good registry is not fetched again when another is unavailable."""
    report = HarnessSyncReport(
        (
            HarnessSyncOutcome("codex", 2),
            HarnessSyncOutcome("claude-code", None, "unavailable"),
        )
    )
    sync = AsyncMock(side_effect=[HarnessCatalogUnavailable(report), 1])
    sleep = AsyncMock()
    await main._sync_harness_releases_at_start(
        SimpleNamespace(sync_harness_releases=sync), sleep
    )
    assert sync.await_args_list == [call(None), call(("claude-code",))]
    sleep.assert_awaited_once_with(5)
    assert "claude-code" in caplog.text
