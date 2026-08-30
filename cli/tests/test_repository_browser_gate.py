"""Repository-level browser gate contracts."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_full_gate_runs_fixture_and_live_api_playwright_projects() -> None:
    result = subprocess.run(
        ["make", "--dry-run", "check-full"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )

    fixture_project = "cd web && pnpm exec playwright test"
    api_project = "uv run python services/api/tests/p1_109_playwright.py"
    commands = result.stdout.splitlines()

    assert fixture_project in commands
    assert api_project in commands
    assert commands.index(api_project) < commands.index(fixture_project)
