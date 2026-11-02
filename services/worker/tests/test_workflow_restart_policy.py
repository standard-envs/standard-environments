"""A worker restart never fails a step: every capped activity is a named exemption."""

from __future__ import annotations

import ast
from pathlib import Path

from ge_worker.workflows import retry
from ge_worker.workflows.retry import RESTART_EXEMPT

WORKFLOWS = Path(retry.__file__).parent


def _caps(node: ast.AST) -> bool:
    """A `RetryPolicy(...)` call that sets `maximum_attempts`."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
    return name == "RetryPolicy" and any(
        keyword.arg == "maximum_attempts" for keyword in node.keywords
    )


def _capped_policies() -> set[str]:
    """The module-level policies in `retry.py` that cap attempts."""
    tree = ast.parse(Path(retry.__file__).read_text())
    return {
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign) and _caps(node.value)
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def test_every_workflow_activity_is_restart_safe_or_exempt_with_a_reason() -> None:
    """Caps live in `retry.py` only, and each activity on one has a stated reason."""
    capped = _capped_policies()
    inline: list[str] = []
    unnamed: list[str] = []
    used: set[str] = set()
    for path in sorted(WORKFLOWS.glob("*.py")):
        if path.name == "retry.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if _caps(node):
                inline.append(f"{path.name}:{node.lineno}")
            if not isinstance(node, ast.Call):
                continue
            policy = next(
                (k.value for k in node.keywords if k.arg in ("retry_policy", "retry")),
                None,
            )
            name = (
                policy.id
                if isinstance(policy, ast.Name)
                else getattr(policy, "attr", None)
            )
            if name not in capped:
                continue
            activity = next(
                (
                    arg.value
                    for arg in node.args
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                ),
                None,
            )
            if activity in RESTART_EXEMPT:
                used.add(activity)
            else:
                unnamed.append(f"{path.name}:{node.lineno} {activity}")
    assert inline == [], "a capped RetryPolicy belongs in retry.py"
    assert unnamed == [], "a capped activity needs a RESTART_EXEMPT reason"
    assert set(RESTART_EXEMPT) == used, "an exemption no activity uses"
    assert all(reason.strip() for reason in RESTART_EXEMPT.values())
