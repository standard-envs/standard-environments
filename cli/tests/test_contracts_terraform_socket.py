"""Terraform's plugins can open their socket under a gate's long TMPDIR (2026-11-21)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
#: A socket path length over both limits: macOS refuses over 104 bytes, Linux over 108.
SOCKET_PATH_OVER_ANY_LIMIT = 120
#: go-plugin makes `plugin<digits>` in PLUGIN_UNIX_SOCKET_DIR, else in TMPDIR.
PLUGIN = """\
import os
import socket

folder = os.environ.get("PLUGIN_UNIX_SOCKET_DIR") or os.environ["TMPDIR"]
path = os.path.join(folder, f"plugin{os.getpid():010d}")
with socket.socket(socket.AF_UNIX) as plugin:
    plugin.bind(path)
os.unlink(path)
"""
#: Every Makefile target that runs Terraform.
TERRAFORM_TARGETS = ["contracts-terraform", "tf-plan", "tf-apply"]


@pytest.fixture
def home() -> Iterator[Path]:
    """A short HOME with no `.cache`, so the Makefile must make its socket folder."""
    base = Path.home() / ".cache"
    base.mkdir(exist_ok=True)
    path = Path(tempfile.mkdtemp(prefix="ge-tf-", dir=base))
    yield path
    shutil.rmtree(path)


@pytest.fixture
def plugin(tmp_path: Path) -> Path:
    """A script that opens a unix socket where Terraform's plugin would."""
    script = tmp_path / "plugin.py"
    script.write_text(PLUGIN)
    return script


@pytest.fixture
def long_tmpdir(tmp_path: Path) -> Path:
    """A TMPDIR as long as a gate's, so a socket made in it is too long."""
    pad = max(1, SOCKET_PATH_OVER_ANY_LIMIT - len(str(tmp_path)) - len("/plugin") - 11)
    path = tmp_path / ("x" * pad)
    path.mkdir()
    return path


def test_a_plugin_socket_in_a_long_tmpdir_is_refused(
    plugin: Path, long_tmpdir: Path
) -> None:
    """Without a socket folder the stand-in fails as Terraform's plugin did."""
    result = subprocess.run(
        [sys.executable, str(plugin)],
        capture_output=True,
        text=True,
        env=os.environ | {"TMPDIR": str(long_tmpdir)},
    )

    assert result.returncode != 0
    assert "path too long" in result.stderr


@pytest.mark.parametrize("target", TERRAFORM_TARGETS)
def test_terraform_plugins_open_their_socket_under_a_long_tmpdir(
    target: str, plugin: Path, long_tmpdir: Path, home: Path
) -> None:
    """Each Terraform the Makefile runs gets a folder short enough for the socket."""
    result = subprocess.run(
        ["make", "-s", target, f"TERRAFORM={sys.executable} {plugin}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env=os.environ | {"TMPDIR": str(long_tmpdir), "HOME": str(home)},
    )

    assert result.returncode == 0, result.stderr
