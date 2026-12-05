"""The `packages/plugins` paths the hosted control-plane image ships, read from HEAD."""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path, PurePosixPath

from ge_core.run_plugins import MANIFEST_NAME, SHARED_FOLDER

REPO_ROOT = Path(__file__).resolve().parents[1]


def _manifest_at_head(manifest: PurePosixPath) -> dict:
    """The plugin manifest *manifest* as committed at HEAD."""
    text = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "show", f"HEAD:{manifest}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return tomllib.loads(text)


def plugin_paths() -> list[str]:
    """Each plugin's manifest at HEAD, plus the `src/` and `[skill] shared` components
    of each plugin the app runs (an external one is just a card), and nothing else."""
    listed = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-tree", "-r", "--name-only", "HEAD"]
        + ["packages/plugins"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    manifests = [
        PurePosixPath(path)
        for path in listed
        if PurePosixPath(path).name == MANIFEST_NAME
        and len(PurePosixPath(path).parts) == 4
    ]
    read = {item: _manifest_at_head(item) for item in manifests}
    running = [item for item in manifests if not read[item].get("external")]
    baked = sorted(
        {
            name
            for item in running
            for name in read[item].get("skill", {}).get("shared", [])
        }
    )
    shared = PurePosixPath("packages/plugins", SHARED_FOLDER)
    return (
        [str(item) for item in manifests if item not in running]
        + [str(path) for item in running for path in (item, item.parent / "src")]
        + [str(shared / name) for name in baked]
    )
