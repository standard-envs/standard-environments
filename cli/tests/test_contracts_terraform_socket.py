"""Terraform's plugins can open their socket under a gate's long TMPDIR."""

from __future__ import annotations

import os
import shlex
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
print(folder)
"""
#: Every Makefile target that runs Terraform.
TERRAFORM_TARGETS = ["contracts-terraform", "tf-plan", "tf-apply"]
#: contracts-terraform lists roots with `uv run`, so uv's cache stays in the real HOME.
UV_CACHE = os.environ.get("UV_CACHE_DIR") or str(Path.home() / ".cache" / "uv")


def caller_env(**extra: str) -> dict[str, str]:
    """This process's environment without its own socket folder, plus *extra*."""
    env = {k: v for k, v in os.environ.items() if k != "PLUGIN_UNIX_SOCKET_DIR"}
    return env | {"UV_CACHE_DIR": UV_CACHE} | extra


def make_command(target: str, plugin: Path, *settings: str) -> list[str]:
    """The `make` command that runs *target* with the stand-in as Terraform."""
    terraform = shlex.join([sys.executable, str(plugin)])
    return ["make", "-s", target, f"TERRAFORM={terraform}", *settings]


@pytest.fixture
def home() -> Iterator[Path]:
    """A short HOME with a space and no `.cache`: the Makefile makes its folder."""
    base = Path.home() / ".cache"
    base.mkdir(exist_ok=True)
    # Review finding shown invalid: this adds 20 bytes to the real HOME, so it needs
    # one of 37 or less; every lane runs on this Mac (HOME is 10), and a longer one
    # fails here with "path too long", never silently.
    path = Path(tempfile.mkdtemp(prefix="t s-", dir=base))
    yield path
    shutil.rmtree(path)


@pytest.fixture
def plugin(tmp_path: Path) -> Path:
    """A script that opens a unix socket where Terraform's plugin would."""
    script = tmp_path / "stand in" / "plugin.py"
    script.parent.mkdir()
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
        env=caller_env(TMPDIR=str(long_tmpdir)),
    )

    assert result.returncode != 0
    assert "path too long" in result.stderr


@pytest.mark.parametrize(
    ("caller", "settings"),
    [
        ({}, ()),
        ({"PLUGIN_UNIX_SOCKET_DIR": ""}, ()),
        ({}, ("PLUGIN_UNIX_SOCKET_DIR=",)),
    ],
    ids=["unset", "empty", "empty-on-command-line"],
)
@pytest.mark.parametrize("target", TERRAFORM_TARGETS)
def test_terraform_plugins_open_their_socket_under_a_long_tmpdir(
    target: str,
    caller: dict[str, str],
    settings: tuple[str, ...],
    plugin: Path,
    long_tmpdir: Path,
    home: Path,
) -> None:
    """Each Terraform the Makefile runs binds its socket in the default folder."""
    result = subprocess.run(
        make_command(target, plugin, *settings),
        cwd=ROOT,
        capture_output=True,
        text=True,
        env=caller_env(TMPDIR=str(long_tmpdir), HOME=str(home), **caller),
    )

    assert result.returncode == 0, result.stderr
    default = home / ".cache" / "ge-gate-tmp" / "contracts"
    assert set(result.stdout.splitlines()) == {str(default)}


@pytest.mark.parametrize("via", ["environment", "command-line"])
@pytest.mark.parametrize("target", TERRAFORM_TARGETS)
def test_a_socket_folder_the_caller_names_is_kept(
    target: str, via: str, plugin: Path, long_tmpdir: Path, home: Path
) -> None:
    """A folder the caller names, by environment or command line, is made and used."""
    own = home / "own sockets"
    caller = {"PLUGIN_UNIX_SOCKET_DIR": str(own)} if via == "environment" else {}
    settings = (f"PLUGIN_UNIX_SOCKET_DIR={own}",) if via == "command-line" else ()

    result = subprocess.run(
        make_command(target, plugin, *settings),
        cwd=ROOT,
        capture_output=True,
        text=True,
        env=caller_env(TMPDIR=str(long_tmpdir), HOME=str(home), **caller),
    )

    assert result.returncode == 0, result.stderr
    assert set(result.stdout.splitlines()) == {str(own)}
    assert own.is_dir()
    assert not (home / ".cache").exists()


@pytest.mark.parametrize("target", TERRAFORM_TARGETS)
def test_a_relative_socket_folder_reaches_terraform_as_given(
    target: str, plugin: Path, long_tmpdir: Path, home: Path
) -> None:
    """A relative folder the caller made reaches Terraform as named."""
    own = home / "own sockets"
    own.mkdir()
    named = os.path.relpath(own, ROOT)

    result = subprocess.run(
        make_command(target, plugin),
        cwd=ROOT,
        capture_output=True,
        text=True,
        env=caller_env(
            TMPDIR=str(long_tmpdir), HOME=str(home), PLUGIN_UNIX_SOCKET_DIR=named
        ),
    )

    assert result.returncode == 0, result.stderr
    assert set(result.stdout.splitlines()) == {named}
    assert not (home / ".cache").exists()


def test_a_relative_socket_folder_is_left_to_the_caller(tmp_path: Path) -> None:
    """Terraform resolves a relative folder after `-chdir`; the Makefile makes none."""
    own = tmp_path / "relative sockets"

    result = subprocess.run(
        ["make", "-s", "tf-sockets"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env=caller_env(PLUGIN_UNIX_SOCKET_DIR=os.path.relpath(own, ROOT)),
    )

    assert result.returncode == 0, result.stderr
    assert not own.exists()
