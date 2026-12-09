"""Callers holding several task identities lock them through one helper."""

from __future__ import annotations

import ast
from pathlib import Path

from scripts.repo_scans import scanned_files

REPO = Path(__file__).resolve().parents[3]
SOURCE = REPO / "services/api/src/ge_api"
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("services/api/src/ge_api/**/*.py",)
# Review finding shown invalid in part: aliases, asyncio.gather, straight-line pairs
# and locks taken inside a called function go undetected, since telling them from
# exclusive branches (review.py) needs flow analysis and an allowlist states each
# caller twice; legacy ingest batches lock that way, in manifest order (ingest.py).
LOOPS = (
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
)


def _looped_identity_locks(path: Path) -> list[str]:
    """Each `lock_task_identity` call inside a loop or comprehension in *path*; a file
    without the name is not parsed, as every call matched spells it (Tests rule 9)."""
    if "lock_task_identity" not in (text := path.read_text()):
        return []
    found = []
    for loop in ast.walk(ast.parse(text, filename=str(path))):
        if not isinstance(loop, LOOPS):
            continue
        for node in ast.walk(loop):
            if isinstance(node, ast.Call) and (
                getattr(node.func, "id", None) == "lock_task_identity"
                or getattr(node.func, "attr", None) == "lock_task_identity"
            ):
                found.append(f"{path.relative_to(SOURCE)}:{node.lineno}")
    return found


def test_only_bundles_orders_several_task_identity_locks():
    """A caller sorting its own identities could drift from the others' order and
    deadlock against them, so all of them go through `lock_task_identities`."""
    looped = [
        site
        for path in scanned_files(REPO, SCANS, untracked=True)
        if path != SOURCE / "services" / "bundles.py"
        for site in _looped_identity_locks(path)
    ]
    assert looped == []
