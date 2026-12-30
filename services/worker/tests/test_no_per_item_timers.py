"""Every timer in the worker is listed here with why it is not a per-item wait
(`CLAUDE.md` Code rule 10); a new one fails until it is listed or removed."""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import ge_api.activity_heartbeat
from scripts.repo_scans import scanned_files

REPO = Path(__file__).resolve().parents[3]
ROOT = REPO / "services/worker/src/ge_worker"
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("services/worker/src/ge_worker/**/*.py",)
#: Helpers outside the worker package whose timers run inside worker activities.
SHARED = (Path(ge_api.activity_heartbeat.__file__),)

#: `<path>:<enclosing function>` of each sleep or timed wait, with its reason.
ALLOWED = {
    "workflows/dispatcher.py:JobDispatcherWorkflow._until_next_pass": (
        "the batched pass sleeping to the earliest due row across all of them"
    ),
    "workflows/dispatcher.py:JobDispatcherWorkflow._until_next_look": (
        "waits for a wake or the earliest stored `look_at`/`due_at` across all rows"
    ),
    "workflows/reconcile.py:ReconcileWorkflow.run": (
        "the one reconcile timer per deployment, shared by every registry row"
    ),
    "workflows/task_qa.py:TaskQaWorkflow.run": (
        "one deadline at the credential expiry a poll reports, never re-armed for the "
        "same expiry (Code rule 11); otherwise it waits for the wake signal"
    ),
    "workflows/preparation_awaiter.py:PreparationAwaiterWorkflow.run": (
        "one shared build's restart backoff after a failed attempt, not a job's"
    ),
    "workflows/gateway_cleanup.py:GatewayCleanupWorkflow._run_versioned": (
        "the nearest refused version's failure-only retry deadline, or an ask"
    ),
    "workflows/analyze_rebuild.py:AnalyzeBoardRebuildWorkflow._wait_out_the_gap": (
        "one owner's rebuild gap after a pass, so job ends in it share the next pass"
    ),
    # Review (PR 04b, the date and PR are stale history) does not hold: the lane asked
    # for the reason's incident and date, as Code rule 12 dates its constants, and a
    # dated fact does not go stale.
    "workflows/retry.py:wait_after_failure": (
        "one rebuild owner's, the score drain's, the round registry's, the gateway "
        "cleanup's or the catalog builder's failure-only backoff after a failed pass, "
        "doubling, ended by an ask (Code rule 11); since 2026-11-16 (#2109) no "
        "read asks for the rerun, and since 2026-11-17 (#2145) no clock asks for the "
        "drain: each process's start pass starts one a dead process lost"
    ),
    "workflows/catalog_search.py:CatalogSearchIndexWorkflow.run": (
        "one builder's gap after a catalog change, so a burst shares one snapshot, or "
        "after a failed build, so asks cannot rerun it within 2 min"
    ),
    "workflows/search_v2.py:SearchV2IndexWorkflow._dispatch": (
        "one deadline after losing a launch result, before another paid attempt"
    ),
    "workflows/search_v2.py:SearchV2IndexWorkflow.run": (
        "one Search v2 builder's gap after a catalog change, so a burst shares one "
        "snapshot, or after a failed build, so asks cannot rerun it within 2 min"
    ),
    "workflows/round_registry.py:RoundRegistryWorkflow.run": (
        "one registrar's gap after a marking commit, so a burst of marks shares a pass"
    ),
    "service.py:JobService._sweep_bundle_cache_later": (
        "one deferred cache sweep per worker after a throttled burst"
    ),
    "watchdog.py:LoopWatchdog._stamp_forever": "the worker process's own liveness tick",
    "ge_api/activity_heartbeat.py:heartbeating.beat": (
        "Temporal's heartbeat while one activity runs, not a wait for a change"
    ),
    "control_lease.py:_watch": "the control worker's single lease heartbeat",
    "cli_model_listing.py:_publish": "a failed publish's retry backoff",
    "main.py:_restart_after_fault": "the worker's restart backoff after a fault",
    "main.py:_ask_unsourced_listings": "a failed start-up listing ask's retry backoff",
    "main.py:_rekey_recent_trials_at_start": (
        "a failed start-up recent trial re-key's retry backoff"
    ),
    "main.py:_reconcile_campaigns_at_start": (
        "a failed start-up campaign reconcile pass's retry backoff"
    ),
    "main.py:_sync_platform_catalogs_at_start": (
        "a failed start-up public list fetch's retry backoff"
    ),
    "main.py:_sync_harness_releases_at_start": (
        "a failed start-up harness release fetch's retry backoff"
    ),
    "main.py:_drain_automatic_retries": (
        "a failed start-up retry-drain batch's retry backoff"
    ),
    "main.py:_supervise_automatic_retry_drain": (
        "a failed start-up retry-drain task's restart backoff"
    ),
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


def _site_counts(root: Path, paths: list[Path]) -> Counter[str]:
    """`<path>:<function>` of *paths* under *root* with how many timers each holds."""
    return Counter(
        f"{path.relative_to(root).as_posix()}:{function}"
        for path in paths
        for function in _timers(path)
    )


def _worker_site_counts() -> Counter[str]:
    """Timer sites in the worker package and in the shared helpers it runs."""
    counts = _site_counts(ROOT, scanned_files(REPO, SCANS, untracked=True))
    for path in SHARED:
        counts.update(f"ge_api/{path.name}:{function}" for function in _timers(path))
    return counts


def test_every_worker_timer_is_listed_with_its_reason() -> None:
    """Every worker timer is listed with a reason, and no listed timer is gone."""
    sites = set(_worker_site_counts())
    assert sorted(sites - ALLOWED.keys()) == [], "a new timer: wait for an event"
    assert sorted(ALLOWED.keys() - sites) == [], "a listed timer is gone: drop it"


def test_a_listed_function_holds_one_timer() -> None:
    """A listed entry covers one timer, so a second in that function fails."""
    crowded = sorted(s for s, n in _worker_site_counts().items() if n > 1)
    assert crowded == [], "a second timer in one function: wait for an event"


def test_site_counts_keep_a_second_timer_in_one_function(tmp_path: Path) -> None:
    """Two sleeps in one function count as two, not as one listed site."""
    (tmp_path / "m.py").write_text(
        "async def run():\n    await sleep(1)\n    await sleep(2)\n", encoding="utf-8"
    )
    assert _site_counts(tmp_path, [tmp_path / "m.py"]) == {"m.py:run": 2}
