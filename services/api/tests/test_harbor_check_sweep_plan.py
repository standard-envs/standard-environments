"""Query-plan regression for sweep latest-run scans over growing history."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import sqlalchemy as sa
from harbor_check_sweep_test_support import _attach_members
from run_groups_api_support import _digest
from test_harbor_checks_api import _claude

from ge_api.db.tables import (
    CustomBenchmark,
    HarborCheckRun,
    HarborCheckSweep,
    JobSubmission,
    Task,
    ValidityGateRun,
)
from ge_api.services.gate import GATE_KIND
from ge_api.services.harbor_check_sweeps import _scan_remaining_tasks
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


def _plan_nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield every execution node in *plan*, including nested subplans."""
    yield plan
    for child in plan.get("Plans", []):
        yield from _plan_nodes(child)


def _scan_work(plan: dict[str, Any], table_or_alias: str) -> float:
    """Total tuples read across executions on *table_or_alias*."""
    scans = [
        node
        for node in _plan_nodes(plan)
        if node.get("Alias") == table_or_alias
        or node.get("Relation Name") == table_or_alias
    ]
    assert scans, (table_or_alias, plan)
    return sum(
        node["Actual Loops"]
        * max(
            1,
            node["Actual Rows"]
            + node.get("Rows Removed by Filter", 0)
            + node.get("Rows Removed by Index Recheck", 0),
        )
        for node in scans
    )


async def _add_runs(
    session, tasks: list[Task], *, owner_id: str, start: int, per_task: int
) -> None:
    """Insert *per_task* historical recorded Harbor check runs for each task."""
    base = datetime(2026, 1, 1, tzinfo=UTC)
    jobs: list[JobSubmission] = []
    gates: list[ValidityGateRun] = []
    checks: list[HarborCheckRun] = []
    for step in range(per_task):
        offset = start + step
        for idx, task in enumerate(tasks):
            jid = uuid4()
            ts = base + timedelta(seconds=offset * len(tasks) + idx)
            jobs.append(
                JobSubmission(
                    job_id=jid,
                    kind=GATE_KIND,
                    submitted_by=owner_id,
                    status=RunStatus.SUCCEEDED,
                    environment="gcpbatch",
                    harbor_job_config={},
                )
            )
            gates.append(
                ValidityGateRun(
                    job_id=jid,
                    task_id=task.task_id,
                    digest=task.digest,
                    rung=None,
                    oracle_authorized=True,
                )
            )
            checks.append(
                HarborCheckRun(
                    job_id=jid,
                    task_id=task.task_id,
                    draft_revision_id=None,
                    active=False,
                    agent="claude-code",
                    model="anthropic/claude-sonnet-5-5",
                    harbor_version="1",
                    passed=False,
                    recorded_at=ts,
                    created_at=ts,
                )
            )
    session.add_all(jobs)
    await session.flush()
    session.add_all(gates)
    await session.flush()
    session.add_all(checks)
    await session.flush()


async def test_sweep_scan_tuples_read_stay_flat_as_check_history_grows(
    session, users
) -> None:
    """Latest-run lookup per sweep task must stay flat as historical runs grow."""
    owner = users["contributor"]
    cred = await _claude(session, owner)
    tasks = []
    for index in range(4):
        task = Task(
            task_id=uuid4(),
            org="plan-sweep",
            name=f"task-{index}",
            version=1,
            digest=_digest(f"plan-sweep-{index}"),
            archive_digest=_digest(f"plan-sweep-bundle-{index}"),
            contributor_id=owner,
            title=f"Plan Task {index}",
            domain="testing",
            visibility="private",
            provenance=TaskProvenance.CONTRIBUTED,
            difficulty="medium",
            category="coding",
        )
        session.add(task)
        tasks.append(task)
    bm = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id=owner,
        name="plan-sweep-bm",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(bm)
    await _attach_members(session, bm.benchmark_id, tasks)
    sweep = HarborCheckSweep(
        source_kind="custom",
        source_id=bm.benchmark_id,
        pressed_by=owner,
        submitted_by=owner,
        agent="claude-code",
        model="anthropic/claude-sonnet-5-5",
        picked_model="claude-sonnet-5-5",
        agent_options={},
        credential_id=cred.credential_id,
        environment="gcpbatch",
        estimated_usd=0.5,
        publish_images=False,
        task_ids=[t.task_id for t in tasks],
        job_ids=[],
    )
    session.add(sweep)
    await session.flush()

    presser = Principal(user_id=owner, role=Role.CONTRIBUTOR)
    connection = await session.connection()

    async def measure_work() -> tuple[float, dict[str, Any]]:
        """Capture `_scan_remaining_tasks` SQL and return `(tuples_read, plan)`."""
        await session.execute(
            sa.text(
                "ANALYZE harbor_check_runs, validity_gate_runs, job_submissions, "
                "harbor_check_sweeps, tasks"
            )
        )
        captured: list[tuple[str, Any]] = []

        def capture(_conn, _cursor, statement, parameters, _ctx, _many) -> None:
            """Capture the set-based scan query."""
            if "harbor_check_runs" in statement:
                captured.append((statement, parameters))

        sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
        try:
            await _scan_remaining_tasks(session, sweep, presser, start_index=0)
        finally:
            sa.event.remove(
                connection.sync_connection, "before_cursor_execute", capture
            )
        sql, params = captured[-1]
        root = (
            await connection.exec_driver_sql(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params
            )
        ).scalar_one()[0]
        return _scan_work(root["Plan"], "harbor_check_runs"), root["Plan"]

    await _add_runs(session, tasks, owner_id=owner, start=0, per_task=5)
    small_work, small_plan = await measure_work()

    await _add_runs(session, tasks, owner_id=owner, start=5, per_task=95)
    large_work, large_plan = await measure_work()

    assert small_work <= len(tasks) * 2, (small_work, small_plan)
    assert large_work <= small_work, (small_work, large_work, large_plan)
