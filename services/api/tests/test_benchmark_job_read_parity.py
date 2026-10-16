"""Job polls and retained logs share one authorization policy."""

from unittest.mock import AsyncMock

import pytest
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _benchmark, _group, _trial

from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.routers import jobs
from ge_api.services.job_logs import LogReadAdmission
from ge_api.testing import as_user


@pytest.mark.parametrize("can_edit", [False, True])
async def test_poll_and_logs_share_recipient_and_evidence_policy(
    client, session, users, monkeypatch, can_edit
):
    """View/Edit permits evidence; outsiders, revocations and private jobs deny it."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    job, _ = await _trial(session, group, tasks[0])
    await session.refresh(job, ["env"])
    grant = CustomBenchmarkShare(
        benchmark_id=benchmark.benchmark_id,
        user_id=STRANGER,
        can_edit=can_edit,
        granted_by=OWNER,
    )
    session.add(grant)
    await session.flush()
    scrubber = AsyncMock(return_value=(lambda text: text, "fingerprint"))
    read_logs = AsyncMock(return_value=[])
    monkeypatch.setattr(jobs, "credential_scrubber", scrubber)
    monkeypatch.setattr(jobs, "read_job_logs", read_logs)

    async def assert_reads(user_id, status):
        """Check both endpoints and prove denied reads never load log material."""
        monkeypatch.setattr(jobs, "LOG_READS", LogReadAdmission())
        before = read_logs.await_count
        for suffix in ("", "/logs"):
            response = await client.get(
                f"/jobs/{job.job_id}{suffix}", headers=as_user(user_id)
            )
            assert response.status_code == status, (suffix, response.text)
        assert read_logs.await_count == before + int(status == 200)

    for user in (OWNER, "dev-admin", STRANGER):
        await assert_reads(user, 200)
    await assert_reads("dev-lab", 404)
    job.harbor_job_config = {"owner_only": True}
    await session.flush()
    await assert_reads(OWNER, 200)
    await assert_reads(STRANGER, 404)
    await assert_reads("dev-admin", 404)
    job.harbor_job_config = {}
    await session.delete(grant)
    await session.flush()
    await assert_reads(STRANGER, 404)
    await assert_reads(OWNER, 200)
    await assert_reads("dev-admin", 200)
