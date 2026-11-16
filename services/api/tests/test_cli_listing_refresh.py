"""A CLI command whose commits ask for a benchmark's pass refreshes its public listing
before the process exits, since a CLI process starts no rebuild workflow."""

from __future__ import annotations

from uuid import uuid4

import ge_api.cli as api_cli
from ge_api.services.analyze_parts import RebuildPass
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

    async def rebuild(_sessions, _kind, _owner_id) -> RebuildPass:
        """No board is marked."""
        return RebuildPass()

    async def refresh(_sessions, benchmark_id) -> None:
        """Record the refresh."""
        refreshed.append(benchmark_id)

    async def dispose() -> None:
        """No engine was opened."""

    monkeypatch.setattr(api_cli, "_run_controlled_taxonomy_status", command)
    monkeypatch.setattr(api_cli, "rebuild_owner", rebuild)
    monkeypatch.setattr(api_cli, "refresh_listed", refresh)
    monkeypatch.setattr(api_cli, "get_sessionmaker", lambda: None)
    monkeypatch.setattr(api_cli, "dispose_engine", dispose)
    assert await api_cli._main(["controlled-taxonomy-status"]) == 0
    assert refreshed == [owner]


async def test_a_command_pass_rebuilds_the_boards_before_the_listing(
    monkeypatch,
) -> None:
    """Greptile, PR 1529: the listing reads the saved boards, so the CLI's pass rebuilds
    the marked ones first, as the worker's pass does."""
    owner, calls = uuid4(), []

    async def command(_args) -> int:
        """Commit as a member repoint does: the after-commit hook starts the pass."""
        start_rebuilds([("benchmark", owner)])
        return 0

    async def rebuild(_sessions, kind, owner_id) -> RebuildPass:
        """Record the board rebuild."""
        calls.append(("rebuild", kind, owner_id))
        return RebuildPass()

    async def refresh(_sessions, benchmark_id) -> None:
        """Record the refresh."""
        calls.append(("refresh", "benchmark", benchmark_id))

    async def dispose() -> None:
        """No engine was opened."""

    monkeypatch.setattr(api_cli, "_run_controlled_taxonomy_status", command)
    monkeypatch.setattr(api_cli, "rebuild_owner", rebuild)
    monkeypatch.setattr(api_cli, "refresh_listed", refresh)
    monkeypatch.setattr(api_cli, "get_sessionmaker", lambda: None)
    monkeypatch.setattr(api_cli, "dispose_engine", dispose)
    assert await api_cli._main(["controlled-taxonomy-status"]) == 0
    assert calls == [("rebuild", "benchmark", owner), ("refresh", "benchmark", owner)]


async def test_a_command_runs_a_dataset_pass_with_no_listing(monkeypatch) -> None:
    """Devin, PR 2109: no read or timer asks for a dataset's pass any more, so the CLI
    runs the one its commit asked for; only a benchmark has a listing to refresh."""
    dataset, calls = uuid4(), []

    async def command(_args) -> int:
        """Commit as a dataset publish does: the after-commit hook starts the pass."""
        start_rebuilds([("dataset", dataset)])
        return 0

    async def rebuild(_sessions, kind, owner_id) -> RebuildPass:
        """Record the board rebuild."""
        calls.append(("rebuild", kind, owner_id))
        return RebuildPass()

    async def refresh(_sessions, benchmark_id) -> None:
        """Record the refresh."""
        calls.append(("refresh", "benchmark", benchmark_id))

    async def dispose() -> None:
        """No engine was opened."""

    monkeypatch.setattr(api_cli, "_run_controlled_taxonomy_status", command)
    monkeypatch.setattr(api_cli, "rebuild_owner", rebuild)
    monkeypatch.setattr(api_cli, "refresh_listed", refresh)
    monkeypatch.setattr(api_cli, "get_sessionmaker", lambda: None)
    monkeypatch.setattr(api_cli, "dispose_engine", dispose)
    assert await api_cli._main(["controlled-taxonomy-status"]) == 0
    assert calls == [("rebuild", "dataset", dataset)]


async def test_a_command_pass_whose_step_failed_warns(monkeypatch, caplog) -> None:
    """A failed step keeps its marks and the command's own commits stand, so the command
    still exits 0, and it warns that the owner's pass failed."""
    owner = uuid4()

    async def command(_args) -> int:
        """Commit as a member repoint does: the after-commit hook starts the pass."""
        start_rebuilds([("benchmark", owner)])
        return 0

    async def rebuild(_sessions, _kind, _owner_id) -> RebuildPass:
        """One board's step failed and kept its mark."""
        return RebuildPass(failed=True)

    async def refresh(_sessions, _benchmark_id) -> None:
        """The listing refresh succeeds."""

    async def dispose() -> None:
        """No engine was opened."""

    monkeypatch.setattr(api_cli, "_run_controlled_taxonomy_status", command)
    monkeypatch.setattr(api_cli, "rebuild_owner", rebuild)
    monkeypatch.setattr(api_cli, "refresh_listed", refresh)
    monkeypatch.setattr(api_cli, "get_sessionmaker", lambda: None)
    monkeypatch.setattr(api_cli, "dispose_engine", dispose)
    assert await api_cli._main(["controlled-taxonomy-status"]) == 0
    warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert [m for m in warned if str(owner) in m and "failed" in m]
