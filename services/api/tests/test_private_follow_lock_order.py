"""A task push and its old version's grade use the same transaction lock order."""

import ast
import re
from pathlib import Path

import ge_api

#: The follow path: each of these can repoint benchmark members in its caller's
#: transaction, which then holds the locks the repoint takes.
FOLLOW = {"repoint_members", "_follow", "follow_pushed_version"}


def _callers() -> dict[str, set[tuple[str, str]]]:
    """Each of `FOLLOW` to the (file, function) pairs under ge_api that call it. Only
    a file whose text names one is parsed, which keeps this under a second."""
    root = Path(ge_api.__file__).parent
    named = re.compile(rf"\b({'|'.join(sorted(FOLLOW))})\b".encode())
    found: dict[str, set[tuple[str, str]]] = {name: set() for name in FOLLOW}
    for path in root.rglob("*.py"):
        source = path.read_bytes()
        if not named.search(source):
            continue
        for func in ast.walk(ast.parse(source)):
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for call in ast.walk(func):
                if isinstance(call, ast.Call):
                    called = getattr(call.func, "id", getattr(call.func, "attr", None))
                    if called in FOLLOW:
                        found[called].add((str(path.relative_to(root)), func.name))
    return found


def test_every_path_that_repoints_members_enters_a_sealed_boundary():
    """A new caller of the follow path must be given the boundary before it ships."""
    callers = _callers()

    assert callers["repoint_members"] == {
        ("services/private_versions.py", "_follow"),
        ("services/fork_updates.py", "apply_prepared_update"),
    }
    assert callers["_follow"] == {
        ("services/private_versions.py", "follow_pushed_version"),
        ("services/private_versions.py", "save_private_version"),
    }
    assert {path for path, _ in callers["follow_pushed_version"]} == {
        "routers/bundles.py",
        "services/upload_sessions.py",
        "services/repo_imports.py",
    }
