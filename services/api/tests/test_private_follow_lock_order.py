"""A task push and its old version's grade use the same transaction lock order."""

import ast
from pathlib import Path

import ge_api


def _callers(name: str) -> set[tuple[str, str]]:
    """Every (file under ge_api, function) whose body calls *name*."""
    root = Path(ge_api.__file__).parent
    found = set()
    for path in root.rglob("*.py"):
        for func in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for call in ast.walk(func):
                if isinstance(call, ast.Call) and name in (
                    getattr(call.func, "id", None),
                    getattr(call.func, "attr", None),
                ):
                    found.add((str(path.relative_to(root)), func.name))
    return found


def test_every_path_that_repoints_members_enters_a_sealed_boundary():
    """A new caller of the follow path must be given the boundary before it ships."""
    assert _callers("repoint_members") == {
        ("services/private_versions.py", "_follow"),
        ("services/fork_updates.py", "apply_prepared_update"),
    }
    assert _callers("_follow") == {
        ("services/private_versions.py", "follow_pushed_version"),
        ("services/private_versions.py", "save_private_version"),
    }
    assert {path for path, _ in _callers("follow_pushed_version")} == {
        "routers/bundles.py",
        "services/upload_sessions.py",
        "services/repo_imports.py",
    }
