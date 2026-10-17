"""Benchmark View grants expose retained retry lineage without exposing private runs."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
import sqlalchemy as sa
from run_groups_api_support import (
    _retry_policy,
    create_run_group_attempt_replacement,
)
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _benchmark

from ge_api.db.tables import JobSubmission, RunGroup, RunGroupAttemptSlot
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.run_group_retries import (
    list_run_group_attempt_execution_history,
    read_run_group_attempt_execution_history,
)
from ge_api.services.run_groups import RunGroupNotFound
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


@pytest.mark.parametrize("surface", ["slot", "group"])
async def test_view_grant_reads_retry_lineage_until_revoked(
    client, session, users, surface
) -> None:
    """View reads retry ancestry; private evidence, outsiders and revocation deny it."""
    benchmark, tasks = await _benchmark(session, 1)
    response = await client.post(
        "/run-groups",
        headers=as_user(OWNER),
        json={
            "custom_benchmark_id": str(benchmark.benchmark_id),
            "selection": {"mode": "all"},
            "idempotency_key": "shared-retry-history",
            "run": {
                "agents": ["nop"],
                "n_attempts": 1,
                "sandbox": {"provider": "docker"},
                "automatic_retry": {"max_retries": 2, "spend_ceiling_usd": "1.25"},
            },
        },
    )
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot).where(RunGroupAttemptSlot.group_id == group_id)
    )
    assert slot is not None
    source = await session.get(
        JobSubmission, UUID(response.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "bundle_unavailable"
    source.failure_retryable = True
    replacement = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        idempotency_key="shared-history-retry",
        policy=_retry_policy(2, "1.25"),
        now=datetime.now(UTC),
    )
    grant = CustomBenchmarkShare(
        benchmark_id=benchmark.benchmark_id,
        user_id=STRANGER,
        can_edit=False,
        granted_by=OWNER,
    )
    session.add(grant)
    await session.flush()

    async def history(user_id):
        """Read the same retained lineage through either authorization boundary."""
        principal = Principal(user_id=user_id, role=Role.CONTRIBUTOR)
        if surface == "slot":
            return await read_run_group_attempt_execution_history(
                session, slot.slot_id, principal
            )
        rows, total, cursor = await list_run_group_attempt_execution_history(
            session, group_id, principal, limit=50, cursor=None
        )
        assert total == 2 and cursor is None
        return rows

    rows = await history(STRANGER)
    assert [(row.attempt_number, row.job_id, row.is_current) for row in rows] == [
        (0, source.job_id, False),
        (1, replacement.execution.job_id, True),
    ]
    assert rows[0].predecessor_job_id is None
    assert rows[1].predecessor_job_id == source.job_id
    with pytest.raises(RunGroupNotFound):
        await history("dev-lab")
    group = await session.get(RunGroup, group_id)
    assert group is not None
    group.owner_only = True
    await session.flush()
    with pytest.raises(RunGroupNotFound):
        await history(STRANGER)
    group.owner_only = False
    await session.delete(grant)
    await session.flush()
    with pytest.raises(RunGroupNotFound):
        await history(STRANGER)
