"""The complete local gate retains the same checks as the default gate."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_full_gate_is_an_alias_for_the_complete_remaining_gate() -> None:
    def commands(target: str) -> str:
        return subprocess.run(
            ["make", "--dry-run", target],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    assert commands("check-full") == commands("check")
