"""One-shot ranked search builds and cleanup."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from ge_worker import search_v2_build_job as job


def test_one_incremental_build_and_selftest(monkeypatch: pytest.MonkeyPatch) -> None:
    """The image check needs no database and an ordinary run writes projections once."""
    sessions = MagicMock()
    build = AsyncMock(return_value={"words": 3})
    dispose = AsyncMock()
    monkeypatch.setattr(job, "get_sessionmaker", lambda: sessions)
    monkeypatch.setattr(job, "build_zero_search", build)
    monkeypatch.setattr(job, "dispose_engine", dispose)
    job.main(["--selftest"])
    build.assert_not_awaited()
    job.main([])
    build.assert_awaited_once_with(sessions)
    dispose.assert_awaited_once_with()


def test_failure_escapes_and_closes_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """Failed writes must fail the execution and release its connection pool."""
    dispose = AsyncMock()
    monkeypatch.setattr(job, "get_sessionmaker", MagicMock())
    monkeypatch.setattr(job, "dispose_engine", dispose)
    monkeypatch.setattr(
        job, "build_zero_search", AsyncMock(side_effect=OSError("write"))
    )
    with pytest.raises(OSError, match="write"):
        job.main([])
    dispose.assert_awaited_once_with()
