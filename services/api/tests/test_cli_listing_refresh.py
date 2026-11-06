"""A CLI command whose commits ask for a benchmark's pass refreshes its public listing
before the process exits, since a CLI process starts no rebuild workflow."""

from __future__ import annotations

from uuid import uuid4

import ge_api.cli as api_cli
from ge_api.services.analyze_rebuild import start_rebuilds


async def test_a_command_that_asks_for_a_pass_refreshes_the_listing(
    monkeypatch,
) -> None:
    """The benchmark's ask reaches the end of the command; a dataset has no listing."""
    owner, refreshed = uuid4(), []

    async def command(_args) -> int:
        """Commit as the taxonomy backfill does: the after-commit hook starts passes."""
        start_rebuilds([("benchmark", owner), ("dataset", uuid4())])
        return 0

    async def refresh(_sessions, benchmark_id) -> None:
        """Record the refresh."""
        refreshed.append(benchmark_id)

    async def dispose() -> None:
        """No engine was opened."""

    monkeypatch.setattr(api_cli, "_run_controlled_taxonomy_status", command)
    monkeypatch.setattr(api_cli, "refresh_listed", refresh)
    monkeypatch.setattr(api_cli, "get_sessionmaker", lambda: None)
    monkeypatch.setattr(api_cli, "dispose_engine", dispose)
    assert await api_cli._main(["controlled-taxonomy-status"]) == 0
    assert refreshed == [owner]
