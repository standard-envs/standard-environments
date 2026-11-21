"""Each pnpm root recreates a stale node_modules with no TTY, not aborting (#2498)."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
#: Every pnpm root git tracks, so a new root is held to the same install.
WORKSPACES = sorted(
    Path(path)
    for path in subprocess.run(
        ["git", "ls-files", "*pnpm-workspace.yaml"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    if Path(path).name == "pnpm-workspace.yaml"
)
STALE_LAYOUT = re.compile(r'("?layoutVersion"?:\s*)\d+')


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
    store = ["--store-dir", str(tmp_path / "store")]
    first = _pnpm(project, "install", *store)
    assert first.returncode == 0, first.stdout + first.stderr
    modules = project / "node_modules" / ".modules.yaml"
    assert f'"packageManager": "{pinned}"' in modules.read_text()
    stale, count = STALE_LAYOUT.subn(r"\g<1>4", modules.read_text())
    assert count == 1
    modules.write_text(stale)

    done = _pnpm(project, "install", "--frozen-lockfile", *store)

    assert done.returncode == 0, done.stdout + done.stderr
    layout = STALE_LAYOUT.search(modules.read_text())
    assert layout is not None and layout[0].endswith("5")
    assert (project / "node_modules" / "local-a" / "package.json").exists()
