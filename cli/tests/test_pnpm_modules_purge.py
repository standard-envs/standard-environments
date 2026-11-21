"""Each pnpm root recreates a stale node_modules with no TTY, not aborting (#2498)."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LAYOUT = re.compile(r'("?layoutVersion"?:\s*)(\d+)')


def _pnpm(project: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run pnpm in *project* as the gate does: stdin is no TTY and CI is unset."""
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.lower().startswith(("npm_config_", "pnpm_config_"))
    } | {"CI": "false"}
    return subprocess.run(
        ["pnpm", *args],
        cwd=project,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )


def _workspaces() -> list[Path]:
    """Every pnpm root git tracks, so a new root is held to the same install."""
    listed = subprocess.run(
        ["git", "ls-files", "*pnpm-workspace.yaml"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    ).stdout.split()
    return sorted(Path(p) for p in listed if Path(p).name == "pnpm-workspace.yaml")


def _reinstall_stale(scratch: Path, workspace: Path) -> str | None:
    """Install a scratch copy of *workspace*'s root, mark its node_modules stale, and
    reinstall with no TTY; the failure, or None once pnpm recreated the folder."""
    pinned = json.loads((ROOT / workspace.parent / "package.json").read_text())[
        "packageManager"
    ]
    (scratch / "local-a").mkdir(parents=True)
    (scratch / "local-a" / "package.json").write_text(
        json.dumps({"name": "local-a", "version": "1.0.0"})
    )
    project = scratch / "project"
    project.mkdir()
    shutil.copy(ROOT / workspace, project / "pnpm-workspace.yaml")
    (project / "package.json").write_text(
        json.dumps(
            {
                "name": "scratch",
                "version": "1.0.0",
                "packageManager": pinned,
                "dependencies": {"local-a": "file:../local-a"},
            }
        )
    )
    version = _pnpm(project, "--version")
    if version.returncode or version.stdout.strip() != pinned.removeprefix("pnpm@"):
        pytest.skip(f"{pinned} cannot run here: {version.stdout}{version.stderr}")
    # Review (pre-push), shown invalid: only the store is test temp; the pinned pnpm
    # lives in pnpm's own tool cache, which every real install of these roots fills.
    store = ["--store-dir", str(scratch / "store")]
    first = _pnpm(project, "install", *store)
    if first.returncode:
        return f"first install: {first.stdout}{first.stderr}"
    modules = project / "node_modules" / ".modules.yaml"
    layout = LAYOUT.search(modules.read_text())
    if layout is None:
        return f"no layoutVersion in {modules.read_text()}"
    modules.write_text(LAYOUT.sub(rf"\g<1>{int(layout[2]) - 1}", modules.read_text()))
    done = _pnpm(project, "install", "--frozen-lockfile", *store)
    rebuilt = LAYOUT.search(modules.read_text())
    if done.returncode or rebuilt is None or rebuilt[2] != layout[2]:
        return f"reinstall exit {done.returncode}: {done.stdout}{done.stderr}"
    if not (project / "node_modules" / "local-a" / "package.json").exists():
        return "reinstall left local-a out"
    return None


def test_a_stale_node_modules_is_recreated_without_a_tty(tmp_path: Path) -> None:
    """A node_modules whose recorded settings no longer match, which pnpm asks before
    purging, is recreated by each root's pinned pnpm when the install has no TTY."""
    if shutil.which("pnpm") is None:
        pytest.skip("pnpm is not installed")
    workspaces = _workspaces()
    if not workspaces:
        pytest.skip("git lists no pnpm-workspace.yaml here")

    failures = {
        str(workspace.parent): failure
        for index, workspace in enumerate(workspaces)
        if (failure := _reinstall_stale(tmp_path / str(index), workspace))
    }

    assert failures == {}
