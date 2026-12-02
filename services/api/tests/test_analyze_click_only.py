"""Analyze runs only when someone starts it: no saved group can be watched, so a run's
end launches no analysis."""

from __future__ import annotations

from pathlib import Path


# No run-end integration test asserts zero analyses: on main the launch was a callback
# the worker's serve() handed AnalyzeRebuildActivities, so such a test passes on main
# too. The constructor now takes only sessions (mypy holds the worker's call), and this
# test holds the launcher's module (2026-11-21 review).
def test_the_run_end_launcher_module_is_gone() -> None:
    """The module that started an analysis when a watched run ended went with the
    watch routes, and nothing may bring it back unused."""
    removed = "services/api/src/ge_api/services/watched_groups.py"
    assert not (Path(__file__).resolve().parents[3] / removed).exists()
