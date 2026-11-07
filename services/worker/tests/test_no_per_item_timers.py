"""Every timer in the worker is listed here with why it is not a per-item wait
(`CLAUDE.md` Code rule 10); a new one fails until it is listed or removed."""

from __future__ import annotations

import ast
from pathlib import Path

import ge_worker

ROOT = Path(ge_worker.__file__).parent

#: `<path>:<enclosing function>` of each sleep or timed wait, with its reason.
ALLOWED = {
    "workflows/dispatcher.py:JobDispatcherWorkflow.run": (
        "the batched pass over every row, before `due-look-pass`"
    ),
    "workflows/dispatcher.py:JobDispatcherWorkflow._until_next_pass": (
        "the batched pass sleeping to the earliest due row across all of them"
    ),
    "workflows/dispatcher.py:JobDispatcherWorkflow._until_next_look": (
        "waits for a wake or the earliest stored `look_at`/`due_at` across all rows"
    ),
    "workflows/job_workflow.py:JobWorkflow._legacy_pause": (
        "replay only: histories started before `TIMERLESS_WAITS`"
    ),
    "workflows/preparation_awaiter.py:PreparationAwaiterWorkflow.run": (
        "one shared build's restart backoff after a failed attempt, not a job's"
    ),
    "activities.py:JobActivities.prepare": (
        "replay only: the `job_prepare` loop of pre-timerless histories"
    ),
    "activities.py:JobActivities.poll": (
        "replay only: the `job_poll` loop of pre-timerless histories"
    ),
    "service.py:JobService._sweep_bundle_cache_later": (
        "one deferred cache sweep per worker after a throttled burst"
    ),
    "workflows/plugin_run.py:PluginRunWorkflow._legacy_pause": (
        "replay only: histories started before `TIMERLESS_WAITS`"
    ),
    "workflows/task_qa.py:TaskQaWorkflow._legacy_pause": (
        "replay only: histories started before `TIMERLESS_WAITS`"
    ),
    "watchdog.py:LoopWatchdog._stamp_forever": "the worker process's own liveness tick",
    "activity_heartbeat.py:heartbeating.beat": (
        "Temporal's heartbeat while one activity runs, not a wait for a change"
    ),
    "control_lease.py:_watch": "the control worker's single lease heartbeat",
    "cli_model_listing.py:_publish": "a failed publish's retry backoff",
    "main.py:_restart_after_fault": "the worker's restart backoff after a fault",
}


def _timers(path: Path) -> list[str]:
    """`<function>` for each sleep call or `wait_condition(..., timeout=...)`."""
    found: list[str] = []
    scope: list[str] = []

    class Visitor(ast.NodeVisitor):
        """Collect each sleep and timed `wait_condition` with its scope."""

        def _enter(self, node: ast.AST, name: str) -> None:
            """Visit *node* with *name* on the scope."""
            scope.append(name)
            self.generic_visit(node)
            scope.pop()

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            """Scope the class body to its name."""
            self._enter(node, node.name)

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            """Scope the function body to its name."""
            self._enter(node, node.name)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            """Scope the coroutine body to its name."""
            self._enter(node, node.name)

        def visit_Call(self, node: ast.Call) -> None:
            """Record a sleep or timed `wait_condition` under the scope."""
            name = (
                node.func.attr
                if isinstance(node.func, ast.Attribute)
                else getattr(node.func, "id", "")
            )
            timed = name == "wait_condition" and any(
                k.arg == "timeout" for k in node.keywords
            )
            if name == "sleep" or timed:
                found.append(".".join(scope) or "<module>")
            self.generic_visit(node)

    Visitor().visit(ast.parse(path.read_text(encoding="utf-8")))
    return found


def test_every_worker_timer_is_listed_with_its_reason() -> None:
    """Every worker timer is listed with a reason, and no listed timer is gone."""
    sites = {
        f"{path.relative_to(ROOT).as_posix()}:{function}"
        for path in sorted(ROOT.rglob("*.py"))
        for function in _timers(path)
    }
    assert sorted(sites - ALLOWED.keys()) == [], "a new timer: wait for an event"
    assert sorted(ALLOWED.keys() - sites) == [], "a listed timer is gone: drop it"
