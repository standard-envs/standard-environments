"""Path rules that keep an agent's output from borrowing the verifier's files.

Judge evidence and programmatic criteria share them, so a rule changes once.
"""

from __future__ import annotations

import stat
from pathlib import Path


def is_reference_path(path: Path) -> bool:
    """Whether a resolved path is inside the verifier's benchmark reference."""
    parts = path.parts
    return any(
        parts[index : index + 2] == ("tests", "reference")
        for index in range(len(parts) - 1)
    )


def allowed_root(path: Path, workspace: Path) -> Path:
    """Judge evidence's root: the workspace, else the path's own folder."""
    workspace = workspace.absolute()
    lexical = path.absolute()
    if lexical.is_relative_to(workspace):
        return workspace.resolve(strict=False)
    return lexical.parent.resolve(strict=False)


def refusal(path: Path, root: Path) -> str | None:
    """Why *path* is not agent evidence under *root*, or ``None``."""
    try:
        # Only the leaf is tested: a linked folder that stays in the root is harmless,
        # and one that leaves it or reaches tests/reference fails below.
        if path.is_symlink():
            return "symbolic links are not allowed"
        resolved = path.resolve(strict=False)
    except OSError as exc:
        return type(exc).__name__
    if not resolved.is_relative_to(root):
        return "path escapes its allowed artifact root"
    # The whole resolved path is tested on purpose: output under tests/reference is
    # the answer key even when the workspace itself sits there, as for judge evidence.
    if is_reference_path(resolved):
        return "benchmark reference paths are not evidence"
    return None


def artifact_refusal(path: Path, workspace: Path) -> str | None:
    """Why *path* is not a usable agent artifact in *workspace*, or ``None``."""
    # Unlike judge evidence, an artifact never gets its own folder as the root.
    reason = refusal(path, workspace.resolve(strict=False))
    if reason is not None:
        return reason
    # Hard links are not refused, as for judge evidence: a link count above one does
    # not show the file is borrowed.
    try:
        # Checked by path, not descriptor: readers are libraries that open by path,
        # and grading runs after the agent finishes, so a swap before the open needs
        # a process the agent left running. Judge evidence opens with O_NOFOLLOW.
        if not stat.S_ISREG(path.lstat().st_mode):
            return "path is not a regular file"
    except OSError as exc:
        return type(exc).__name__
    return None
