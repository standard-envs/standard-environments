"""Keep the version-follow helper's approved caller topology."""

import ast
import re
from pathlib import Path

from scripts.repo_scans import scanned_files

REPO = Path(__file__).resolve().parents[3]
SOURCE = REPO / "services/api/src/ge_api"
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("services/api/src/ge_api/**/*.py",)
_FOLLOW_CALLS = ("repoint_members", "_follow", "follow_pushed_version")
_FOLLOW_CALL_PATTERN = re.compile(
    r"\b(?:repoint_members|_follow|follow_pushed_version)\b"
)


def _follow_callers() -> dict[str, set[tuple[str, str]]]:
    """Collect callers of each version-follow helper in one source pass."""
    callers: dict[str, set[tuple[str, str]]] = {name: set() for name in _FOLLOW_CALLS}

    for source in scanned_files(REPO, SCANS, untracked=True):
        source_text = source.read_text(encoding="utf-8")
        if not _FOLLOW_CALL_PATTERN.search(source_text):
            continue
        relative = str(source.relative_to(SOURCE))
        for function in ast.walk(ast.parse(source_text)):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for call in ast.walk(function):
                if not isinstance(call, ast.Call):
                    continue
                name = getattr(call.func, "id", None) or getattr(
                    call.func, "attr", None
                )
                if name in callers:
                    callers[name].add((relative, function.name))
    return callers


def test_follow_helpers_keep_the_approved_caller_roster() -> None:
    """New follow-helper callers must preserve the sealed transaction path."""
    callers = _follow_callers()
    assert callers["repoint_members"] == {
        ("services/private_versions.py", "_follow"),
        ("services/fork_updates.py", "apply_prepared_update"),
    }
    assert callers["_follow"] == {
        ("services/private_versions.py", "follow_pushed_version"),
        ("services/private_versions.py", "save_private_version"),
    }
    assert callers["follow_pushed_version"] == {
        ("routers/bundles.py", "ingest"),
        ("services/upload_sessions.py", "_finalize"),
        ("services/repo_imports.py", "index_folder"),
    }
