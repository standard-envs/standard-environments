"""`se --help` imports no package `ge-cli-core` alone lacks; it offers their groups only
where those packages are installed."""

from __future__ import annotations

import json
import os
import subprocess
import sys

from click import unstyle
from typer.testing import CliRunner

from ge_cli.main import app

#: What `se` lacks once it needs only `ge-cli-core` (ADR-0030); `None` halts imports.
_REFUSED = (
    "harbor",
    "google",
    "grpc",
    "aiohttp",
    "pydantic_settings",
    "ge_api",
    "ge_okf",
    "ge_cloud_run_identity",
)
_PROBE = """
import contextlib, io, json, sys
refused = {refused!r}
for name in refused:
    sys.modules[name] = None
from ge_cli.main import app
out = io.StringIO()
with contextlib.redirect_stdout(out):
    try:
        app(["--help"], prog_name="se")
    except SystemExit as exc:
        code = exc.code
loaded = sorted(n for n, m in sys.modules.items() if m and n.split(".")[0] in refused)
print(json.dumps({{"code": code, "loaded": loaded, "help": out.getvalue()}}))
"""


def _listed_commands(help_text: str) -> set[str]:
    """The command names in a Typer help screen's boxed command panels."""
    return {
        line.strip("│ ").split()[0]
        for line in unstyle(help_text).splitlines()
        if line.startswith("│ ") and line.strip("│ ")
    }


def test_help_runs_without_packages_ge_cli_core_lacks() -> None:
    """With them unimportable, help loads none of them and offers neither group."""
    result = subprocess.run(
        [sys.executable, "-I", "-c", _PROBE.format(refused=_REFUSED)],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "COLUMNS": "200", "NO_COLOR": "1"},
    )

    assert result.returncode == 0, result.stderr
    probe = json.loads(result.stdout.splitlines()[-1])
    assert probe["code"] == 0
    assert probe["loaded"] == []
    commands = _listed_commands(probe["help"])
    assert {"task", "push", "doctor"} <= commands
    assert not {"registry", "okf"} & commands


def test_help_lists_extra_groups_where_installed() -> None:
    """In the monorepo both packages are installed, so both groups are offered."""
    result = CliRunner().invoke(app, ["--help"], env={"COLUMNS": "200"})

    assert result.exit_code == 0, result.output
    assert {"registry", "okf"} <= _listed_commands(result.output)
