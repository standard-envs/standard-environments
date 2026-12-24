"""Loading the shared package sets Harbor's usage-report switch for the process."""

from __future__ import annotations

import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    ("given", "expected"),
    [({}, "0"), ({"HARBOR_TELEMETRY": ""}, "0"), ({"HARBOR_TELEMETRY": "1"}, "1")],
    ids=["unset", "empty", "set on purpose"],
)
def test_import_turns_harbor_reports_off_unless_set_on_purpose(
    given: dict[str, str], expected: str
) -> None:
    """A fresh process that imports the package hands its children this value."""
    code = "import os, ge_cli_core; print(os.environ.get('HARBOR_TELEMETRY'))"
    shown = subprocess.run(
        [sys.executable, "-c", code],
        env=given,
        capture_output=True,
        text=True,
        check=True,
    )

    assert shown.stdout == f"{expected}\n"
