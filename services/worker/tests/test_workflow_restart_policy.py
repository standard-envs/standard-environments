"""A worker restart never fails a step: every capped activity is a named exemption."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

from ge_worker.workflows import retry
from ge_worker.workflows.retry import RESTART_EXEMPT
from scripts.repo_scans import scanned_files

REPO = Path(__file__).resolve().parents[3]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = (
    "services/worker/src/ge_worker/workflows/*.py",
    "!services/worker/src/ge_worker/workflows/retry.py",
)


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
    for path in scanned_files(REPO, SCANS, untracked=True):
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


async def test_a_stop_drains_every_worker_at_once() -> None:
    """The main worker serves three queues; their drains overlap, so each fits the one
    stop grace compose gives the container instead of waiting on the one before."""
    from ge_worker.main import drain

    entered = 0
    every = asyncio.Event()

    class Draining:
        """A Worker whose drain ends only once every drain has begun."""

        async def shutdown(self) -> None:
            """Count this drain in, then wait for the other two to begin."""
            nonlocal entered
            entered += 1
            if entered == 3:
                every.set()
            await every.wait()

    # One after another, the first drain would wait for the others forever.
    await asyncio.wait_for(drain([Draining(), Draining(), Draining()]), timeout=5)


async def test_a_stop_drains_while_a_preparation_still_runs() -> None:
    """A display preparation still running at stop does not hold the drain back: the
    Workers drain while it finishes, inside the one stop grace."""
    from ge_worker.main import wind_down

    draining = asyncio.Event()

    class Draining:
        """A Worker whose drain marks that draining has begun."""

        async def shutdown(self) -> None:
            """Mark the drain begun."""
            draining.set()

    async def preparing() -> str:
        """A preparation that finishes only once the drain has begun."""
        await draining.wait()
        return "prepared"

    # Waiting out the preparation before draining would wait forever.
    outcomes = await asyncio.wait_for(
        wind_down([asyncio.create_task(preparing())], [Draining()]), timeout=5
    )
    assert outcomes == ["prepared"]
