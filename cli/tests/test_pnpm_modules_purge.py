"""Each pnpm root recreates a stale node_modules with no TTY, not aborting (#2498)."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from ge_core.runner_contract import _REPOSITORY_ENV
from scripts.repo_scans import scanned_files

ROOT = Path(__file__).resolve().parents[2]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("**/pnpm-workspace.yaml",)
LAYOUT = re.compile(r'("?layoutVersion"?:\s*)(\d+)')


def _pnpm(project: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run pnpm in *project* as the gate does: stdin is no TTY and CI is unset."""
    # Review (PR 2515, github-actions), shown invalid: user config stays, since the
    # pinned pnpm 10.32.1 has no confirm-modules-purge rc option and reads no global
    # yaml; set off in its global rc and ~/.npmrc, a file lacking it still aborts.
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


def _workspaces(root: Path = ROOT) -> list[Path]:
    """Every pnpm root *root*'s git tracks, so a new root is held to the same install,
    read past a hook's GIT_INDEX_FILE or GIT_DIR; raises when git cannot list."""
    return [
        path.relative_to(root) for path in scanned_files(root, SCANS, untracked=False)
    ]


def _scratch_project(scratch: Path, workspace: Path) -> tuple[Path, str]:
    """A project pinned to *workspace*'s root pnpm, with a local `file:` dependency and
    no workspace file yet; the project and its pin."""
    pinned = json.loads((ROOT / workspace.parent / "package.json").read_text())[
        "packageManager"
    ]
    (scratch / "local-a").mkdir(parents=True)
    (scratch / "local-a" / "package.json").write_text(
        json.dumps({"name": "local-a", "version": "1.0.0"})
    )
    project = scratch / "project"
    project.mkdir()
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
    return project, pinned


def _reinstall_stale(project: Path, workspace: Path) -> str | None:
    """Copy in *workspace* and its patches, allow patches the scratch dependency does
    not use, install, mark node_modules stale and reinstall with no TTY; the failure,
    or None once pnpm recreated the folder."""
    text = (ROOT / workspace).read_text()
    if "patchedDependencies:" in text:
        text += "\nallowUnusedPatches: true\n"
    (project / "pnpm-workspace.yaml").write_text(text)
    patches = ROOT / workspace.parent / "patches"
    if patches.is_dir():
        shutil.copytree(patches, project / "patches")
    # Review (pre-push), shown invalid: only the store is test temp; the pinned pnpm
    # lives in pnpm's own tool cache, which every real install of these roots fills.
    store = ["--store-dir", str(project.parent / "store")]
    first = _pnpm(project, "install", *store)
    if first.returncode:
        return f"first install exit {first.returncode}: {first.stdout}{first.stderr}"
    modules = project / "node_modules" / ".modules.yaml"
    layout = LAYOUT.search(modules.read_text())
    if layout is None:
        return f"no layoutVersion in {modules.read_text()}"
    modules.write_text(LAYOUT.sub(rf"\g<1>{int(layout[2]) - 1}", modules.read_text()))
    done = _pnpm(project, "install", "--frozen-lockfile", *store)
    if done.returncode:
        return f"reinstall exit {done.returncode}: {done.stdout}{done.stderr}"
    rebuilt = LAYOUT.search(modules.read_text()) if modules.exists() else None
    if rebuilt is None or rebuilt[2] != layout[2]:
        wrote = rebuilt[2] if rebuilt else "none"
        return f"reinstall wrote layout {wrote}, not {layout[2]}"
    if not (project / "node_modules" / "local-a" / "package.json").exists():
        return "reinstall left local-a out"
    return None


def test_a_stale_node_modules_is_recreated_without_a_tty(tmp_path: Path) -> None:
    """A node_modules whose recorded settings no longer match, which pnpm asks before
    purging, is recreated by each root's pinned pnpm when the install has no TTY."""
    if shutil.which("pnpm") is None:
        pytest.skip("pnpm is not installed")
    workspaces = _workspaces()
    assert workspaces, "git lists no pnpm-workspace.yaml"

    failures: dict[str, str] = {}
    unchecked: dict[str, str] = {}
    for index, workspace in enumerate(workspaces):
        project, pinned = _scratch_project(tmp_path / str(index), workspace)
        version = _pnpm(project, "--version")
        expected_version = pinned.removeprefix("pnpm@").partition("+")[0]
        if version.returncode or version.stdout.strip() != expected_version:
            unchecked[str(workspace.parent)] = (
                f"{pinned}: {version.stdout}{version.stderr}"
            )
        elif failure := _reinstall_stale(project, workspace):
            failures[str(workspace.parent)] = failure

    assert failures == {}
    if unchecked:
        pytest.skip(f"the pinned pnpm cannot run here: {unchecked}")


def test_root_discovery_ignores_inherited_repository_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A GIT_DIR naming no repository and a GIT_INDEX_FILE naming an empty index, as a
    hook can export, still leave discovery listing every root this checkout tracks."""
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "no-repository"))
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    listed = subprocess.run(
        ["git", "ls-files", "-z", "*pnpm-workspace.yaml"],
        cwd=ROOT,
        env=clean,
        check=True,
        capture_output=True,
    ).stdout.split(b"\0")
    index = tmp_path / "index"
    subprocess.run(
        ["git", "read-tree", "--empty"],
        cwd=ROOT,
        env=clean | {"GIT_INDEX_FILE": str(index)},
        check=True,
    )
    monkeypatch.setenv("GIT_INDEX_FILE", str(index))

    paths = (Path(os.fsdecode(p)) for p in listed)
    tracked = sorted(p for p in paths if p.name == "pnpm-workspace.yaml")
    assert tracked
    assert _workspaces() == tracked


def test_root_discovery_keeps_each_path_whole(tmp_path: Path) -> None:
    """A tracked root whose directory name holds a space or a carriage return is listed
    byte for byte, not cut or rewritten into a path that names no root."""
    clean = {k: v for k, v in os.environ.items() if k not in _REPOSITORY_ENV}
    subprocess.run(["git", "init", "-q", str(tmp_path)], env=clean, check=True)
    for root in ("a b", "a\rb", "web"):
        (tmp_path / root).mkdir()
        (tmp_path / root / "pnpm-workspace.yaml").write_text("packages: []\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, env=clean, check=True)

    assert _workspaces(tmp_path) == [
        Path("a\rb/pnpm-workspace.yaml"),
        Path("a b/pnpm-workspace.yaml"),
        Path("web/pnpm-workspace.yaml"),
    ]
