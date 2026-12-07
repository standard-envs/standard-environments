"""A startup reconcile logs whether it obtained the lock and completed its work."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
import sqlalchemy as sa

from ge_api.services import pass_timing, startup_reconcile


@pytest.mark.parametrize("outcome", ["skipped", "done", "failed"])
async def test_startup_reconcile_reports_only_the_actual_outcome(
    monkeypatch, caplog, outcome
):
    """Only an acquired and completed pass logs done with its elapsed time."""
    clock = iter([2.0, 5.0])
    monkeypatch.setattr(
        pass_timing, "time", SimpleNamespace(monotonic=lambda: next(clock))
    )
    conn = Mock(
        scalar=AsyncMock(return_value=outcome != "skipped"),
        scalars=AsyncMock(return_value=Mock(all=Mock(return_value=[]))),
        rollback=AsyncMock(),
        execute=AsyncMock(),
        commit=AsyncMock(),
    )
    bind = MagicMock()
    bind.connect.return_value.__aenter__.return_value = conn
    sessions = Mock(kw={"bind": bind})
    repair = AsyncMock()
    if outcome == "failed":
        conn.scalars.side_effect = RuntimeError("scan failed")
    run = startup_reconcile.run_startup_reconcile_pass(
        sessions,
        caller="test",
        lock_name="ge.test.startup",
        drift_stmt=sa.select(sa.literal(1)),
        repair=repair,
    )
    if outcome == "failed":
        with pytest.raises(RuntimeError, match="scan failed"):
            await run
    else:
        assert await run == 0
    lines = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("startup pass ")
    ]
    if outcome == "skipped":
        assert lines == ["startup pass skipped pass=ge.test.startup"]
        conn.scalars.assert_not_awaited()
        conn.execute.assert_not_awaited()
    elif outcome == "done":
        assert lines == ["startup pass done pass=ge.test.startup seconds=3.000"]
        conn.commit.assert_awaited_once()
    else:
        assert lines == []
        conn.commit.assert_awaited_once()
    repair.assert_not_awaited()
