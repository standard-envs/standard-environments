"""A CLI command whose commits ask for a listing's refresh runs it before the process
exits, after the board passes they asked, since a CLI process starts no workflow."""

from __future__ import annotations

from uuid import uuid4

import ge_api.cli as api_cli
from ge_api.services import public_benchmarks
from ge_api.services.analyze_rebuild import LISTING, RebuildPass, start_rebuilds


def _command_asking(monkeypatch, *owners: tuple, raises: bool = False) -> list[tuple]:
    """Run `controlled-taxonomy-status` as a command whose commit asks *owners*, with
    each board pass recorded (raising when *raises*) in place of the database."""
    calls: list[tuple] = []

    async def command(_args) -> int:
        """Commit as the taxonomy backfill does: the after-commit hook starts passes."""
        start_rebuilds(list(owners))
        return 0

    real = api_cli.rebuild_owner

    async def rebuild(sessions, kind, owner_id) -> RebuildPass:
        """Record a board pass; a listing's pass runs the real refresh dispatch."""
        if kind == LISTING:
            return await real(sessions, kind, owner_id)
        calls.append(("rebuild", kind, owner_id))
        if raises:
            raise RuntimeError("the board pass failed")
        return RebuildPass()

    async def refresh(_sessions, benchmark_id) -> None:
        """Record the refresh."""
        calls.append(("refresh", LISTING, benchmark_id))

    async def dispose() -> None:
        """No engine was opened."""

    monkeypatch.setattr(api_cli, "_run_controlled_taxonomy_status", command)
    monkeypatch.setattr(api_cli, "rebuild_owner", rebuild)
    monkeypatch.setattr(public_benchmarks, "refresh_listed", refresh)
    monkeypatch.setattr(api_cli, "get_sessionmaker", lambda: None)
    monkeypatch.setattr(api_cli, "dispose_engine", dispose)
    return calls


async def test_a_command_that_asks_for_a_listing_refreshes_it(monkeypatch) -> None:
    """The listing's ask reaches the end of the command; a board pass refreshes none."""
    owner, dataset = uuid4(), uuid4()
    calls = _command_asking(
        monkeypatch, ("benchmark", owner), (LISTING, owner), ("dataset", dataset)
    )
    assert await api_cli._main(["controlled-taxonomy-status"]) == 0
    assert [call for call in calls if call[0] == "refresh"] == [
        ("refresh", LISTING, owner)
    ]


async def test_a_command_refreshes_the_listing_after_its_board_passes(
    monkeypatch,
) -> None:
    """Greptile, PR 1529: the listing reads the stored boards, so the CLI runs a
    listing's refresh after every board pass, whatever order the asks came in."""
    owner = uuid4()
    calls = _command_asking(monkeypatch, (LISTING, owner), ("benchmark", owner))
    assert await api_cli._main(["controlled-taxonomy-status"]) == 0
    assert calls == [("rebuild", "benchmark", owner), ("refresh", LISTING, owner)]


async def test_a_board_pass_that_raises_still_lets_the_listing_refresh(
    monkeypatch,
) -> None:
    """Each asked pass fails alone, so a benchmark pass that raises still leaves its
    listing's refresh to run after it, and the command's own commits stand."""
    owner = uuid4()
    calls = _command_asking(
        monkeypatch, ("benchmark", owner), (LISTING, owner), raises=True
    )
    assert await api_cli._main(["controlled-taxonomy-status"]) == 0
    assert calls == [("rebuild", "benchmark", owner), ("refresh", LISTING, owner)]


async def test_a_command_runs_a_dataset_pass_with_no_listing(monkeypatch) -> None:
    """No read or timer asks for a dataset's pass, so the CLI runs the one its commit
    asked for; a dataset has no listing to refresh."""
    dataset = uuid4()
    calls = _command_asking(monkeypatch, ("dataset", dataset))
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

    async def dispose() -> None:
        """No engine was opened."""

    monkeypatch.setattr(api_cli, "_run_controlled_taxonomy_status", command)
    monkeypatch.setattr(api_cli, "rebuild_owner", rebuild)
    monkeypatch.setattr(api_cli, "get_sessionmaker", lambda: None)
    monkeypatch.setattr(api_cli, "dispose_engine", dispose)
    assert await api_cli._main(["controlled-taxonomy-status"]) == 0
    warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert [m for m in warned if str(owner) in m and "failed" in m]
