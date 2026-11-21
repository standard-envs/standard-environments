"""Each pnpm root recreates a stale node_modules with no TTY, not aborting (#2498)."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
#: Every pnpm root git tracks, so a new root is held to the same install; with no git
#: checkout the list is empty and pytest skips the test instead of failing collection.
WORKSPACES = sorted(
    Path(path)
    for path in subprocess.run(
        ["git", "ls-files", "*pnpm-workspace.yaml"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    ).stdout.split()
    if Path(path).name == "pnpm-workspace.yaml"
)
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


@pytest.mark.parametrize("workspace", WORKSPACES, ids=lambda path: str(path.parent))
def test_a_stale_node_modules_is_recreated_without_a_tty(
    tmp_path: Path, workspace: Path
) -> None:
    """A node_modules whose recorded settings no longer match, which pnpm asks before
    purging, is recreated by the root's pinned pnpm when the install has no TTY."""
    if shutil.which("pnpm") is None:
        pytest.skip("pnpm is not installed")
    pinned = json.loads((ROOT / workspace.parent / "package.json").read_text())[
        "packageManager"
    ]
    (tmp_path / "local-a").mkdir()
    (tmp_path / "local-a" / "package.json").write_text(
        json.dumps({"name": "local-a", "version": "1.0.0"})
    )
    project = tmp_path / "project"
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
    store = ["--store-dir", str(tmp_path / "store")]
    first = _pnpm(project, "install", *store)
    assert first.returncode == 0, first.stdout + first.stderr
    modules = project / "node_modules" / ".modules.yaml"
    layout = LAYOUT.search(modules.read_text())
    assert layout is not None
    modules.write_text(LAYOUT.sub(rf"\g<1>{int(layout[2]) - 1}", modules.read_text()))

    done = _pnpm(project, "install", "--frozen-lockfile", *store)

    assert done.returncode == 0, done.stdout + done.stderr
    rebuilt = LAYOUT.search(modules.read_text())
    assert rebuilt is not None and rebuilt[2] == layout[2]
    assert (project / "node_modules" / "local-a" / "package.json").exists()
