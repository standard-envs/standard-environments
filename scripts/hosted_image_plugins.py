"""The `packages/plugins` paths the hosted control-plane image ships, read from HEAD,
or from the working tree when `live`."""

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


def _manifests(live: bool) -> dict[PurePosixPath, dict]:
    """Each plugin manifest under `packages/plugins` (one folder deep), read at HEAD
    or, when *live*, from the working tree, keyed by its repository path."""
    if live:
        root = REPO_ROOT / "packages/plugins"
        # Sorted by path text, as `git ls-tree` lists them (`a-b` before `a/`).
        found = sorted(root.glob(f"*/{MANIFEST_NAME}"), key=str)
        return {
            PurePosixPath(path.relative_to(REPO_ROOT).as_posix()): tomllib.loads(
                path.read_text(encoding="utf-8")
            )
            for path in found
        }
    listed = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-tree", "-r", "--name-only", "HEAD"]
        + ["packages/plugins"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    return {
        item: _manifest_at_head(item)
        for item in map(PurePosixPath, listed)
        if item.name == MANIFEST_NAME and len(item.parts) == 4
    }


def plugin_paths(live: bool = False) -> list[str]:
    """Each plugin's manifest, plus the `src/` and `[skill] shared` components of each
    plugin the app runs (an external one is a card), at HEAD or, if *live*, on disk."""
    # Review note: no caller here passes `live`; a build that stages the working tree
    # takes its paths from this rule, and `_stage_app` archives HEAD, so it keeps the
    # default.
    read = _manifests(live)
    manifests = list(read)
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
