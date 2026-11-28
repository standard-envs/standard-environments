"""The PR 15 proof scripts' setup: where the plans go and which revision is timed."""

from __future__ import annotations

import contextlib
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from ge_api import testing
from scripts import eq15_explain_projection as explain
from scripts import time_score_write as timing

#: PR 15's migration, whose triggers the timing's before side takes off.
PR_15 = "5a1c0e15b7d2"


@contextlib.contextmanager
def _database(dsn: str, *, purpose: str):
    """A stand-in for a temporary migrated database, naming the one asked for."""
    yield f"{dsn}-{purpose}"


def test_a_fresh_machine_has_the_plan_folder_before_any_size_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Each size writes its plan into `OUT`, so `OUT` exists before the first one runs
    even where no earlier proof made it."""
    out = tmp_path / "eq-15"
    seen: list[bool] = []

    async def size(_url: str, _models: int, _deadline: bool) -> None:
        """Whether the plan folder is there when the size starts."""
        seen.append(out.is_dir())

    monkeypatch.setattr(explain, "OUT", out)
    monkeypatch.setattr(explain, "_load_sources", lambda: None)
    monkeypatch.setattr(explain, "_size", size)
    monkeypatch.setattr(testing, "temporary_migrated_database", _database)
    monkeypatch.setattr(testing, "configure_test_database_url", lambda _url: None)

    explain.main()

    assert seen == [True] * len(explain.SIZES)


def test_the_timing_before_side_takes_off_only_pr_15s_migration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The before side downgrades to the revision under PR 15's migration, so a later
    column the timed write reads is never dropped."""
    targets: list[str] = []

    async def seed(_url: str) -> dict[str, int]:
        """No seed: only the migration targets are under test."""
        return {}

    async def block(_url: str, _n0: int) -> tuple[list[float], int]:
        """Writes of a fixed length, enough for the summary's quantiles."""
        return [0.01, 0.02] * (timing.WRITES // 2), 0

    monkeypatch.setenv(
        "GE_API_TEST_DATABASE_URL",
        "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_x",
    )
    monkeypatch.setattr(timing, "_load_sources", lambda: None)
    monkeypatch.setattr(timing, "_seed", seed)
    monkeypatch.setattr(timing, "_block", block)
    monkeypatch.setattr(timing, "_migrate", lambda _url, target: targets.append(target))
    monkeypatch.setattr(testing, "temporary_migrated_database", _database)
    monkeypatch.setattr(testing, "configure_test_database_url", lambda _url: None)

    timing.main()

    config = Config(str(testing.API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(testing.API_ROOT / "migrations"))
    script = ScriptDirectory.from_config(config)
    (before,) = {target for target in targets if target != "head"}
    undone = [revision.revision for revision in script.iterate_revisions(PR_15, before)]
    assert undone == [PR_15], before
