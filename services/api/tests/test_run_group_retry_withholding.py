"""The operator retry-state endpoint gates its trial-derived counts."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER, _request
from run_groups_api_support import _benchmark as _dataset_benchmark
from test_campaign_newer_versions_stored import _failed_with_a_fix
from test_custom_benchmark_rounds_api import (
    ADMIN,
    OWNER,
    READ_SHARE,
    STRANGER,
    _benchmark,
    _group,
)
from test_group_void_rerun import _shared_job
from test_run_group_visibility import _add_local_regrade

from ge_api.db.tables import (
    CustomBenchmark,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import owned_run_deletion
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus


@pytest.mark.parametrize("purged", [False, True], ids=["retained", "purged"])
async def test_retry_state_requires_access_to_every_contributing_trial(
    client, session, users, purged
) -> None:
    """A controller gets the group and no retry counts from a hidden trial."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    job, (trial,), _, _ = await _shared_job(
        session, group, tasks[0], rewards=(0.75,), voids=0
    )
    trial.owner_only = True
    if purged:
        job.purged_at = datetime.now(UTC)
    await session.flush()

    detail = f"/run-groups/{group.group_id}"
    path = f"{detail}/retry-state"
    readable = await client.get(path, headers=as_user(OWNER))
    assert readable.status_code == 200, readable.text
    assert readable.json()["void_rerun_count"] == 0

    trial.submitted_by = READ_SHARE
    await session.flush()
    for viewer in (OWNER, ADMIN):
        group_read = await client.get(detail, headers=as_user(viewer))
        assert group_read.status_code == 200, group_read.text
        assert group_read.json()["trial_data_visible"] is False
        retry_state = await client.get(path, headers=as_user(viewer))
        assert retry_state.status_code == 404, retry_state.text
        assert "void_rerun_count" not in retry_state.json()


async def test_non_owner_gets_only_generic_retry_refusal_for_purged_execution(
    client, session, users
) -> None:
    """Purge cannot open another user's group or expose its retry-state details."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    group.owner_only = True
    job, (trial,), _, _ = await _shared_job(
        session, group, tasks[0], rewards=(0.75,), voids=0
    )
    trial.owner_only = True
    job.purged_at = datetime.now(UTC)
    await session.flush()

    refusal = await client.get(
        f"/run-groups/{group.group_id}/retry-state", headers=as_user(STRANGER)
    )

    assert refusal.status_code == 404, refusal.text
    assert refusal.json() == {"detail": f"no run group {group.group_id}"}


async def _purge_failed_group_job(session, group_id: UUID, monkeypatch, tmp_path):
    """Purge *group_id*'s failed job via `owned_run_deletion` while stubbing IO."""
    job_id = await session.scalar(
        sa.select(RunGroupAttemptExecution.job_id).where(
            RunGroupAttemptExecution.group_id == group_id
        )
    )
    assert job_id is not None

    async def no_outputs(*_args, **_kwargs) -> int:
        """Keep object/relay deletion hermetic during DB purge."""
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", no_outputs)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", no_outputs)
    preview = await owned_run_deletion.preview_owned_deletion(session, USER, [job_id])
    deleted = await owned_run_deletion.delete_owned_runs(
        session,
        USER,
        preview["preview_token"],
        live_relay_store=no_outputs,
        data_root=tmp_path,
    )
    assert deleted["deleted_job_ids"] == [job_id]
    assert not deleted["failed_job_ids"]


async def test_submitter_keeps_retry_state_and_lineage_after_own_job_purge(
    client, session, users, fake_catalogs, tmp_path, monkeypatch
) -> None:
    """Purging the submitter's failed job leaves retry-state and lineage intact."""
    started, group_id, *_rest, pushed = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )
    retry_path = f"/run-groups/{started['group_id']}/retry-state"
    lineage_path = f"/run-groups/{started['group_id']}/lineage"
    before_retry = await client.get(retry_path, headers=as_user(USER))
    before_lineage = await client.get(lineage_path, headers=as_user(USER))
    assert before_retry.status_code == 200, before_retry.text
    assert before_retry.json()["newer_version_task_ids"] == [str(pushed)]
    assert before_lineage.status_code == 200, before_lineage.text
    assert before_lineage.json()["trial_data_visible"] is True
    assert before_lineage.json()["total"] >= 1
    assert len(before_lineage.json()["items"]) == before_lineage.json()["total"]

    await _purge_failed_group_job(session, group_id, monkeypatch, tmp_path)

    after_retry = await client.get(retry_path, headers=as_user(USER))
    after_lineage = await client.get(lineage_path, headers=as_user(USER))
    assert after_retry.status_code == 200, after_retry.text
    assert after_retry.json() == before_retry.json()
    assert after_lineage.status_code == 200, after_lineage.text
    assert after_lineage.json() == before_lineage.json()


async def test_submitter_loses_retry_state_and_lineage_with_foreign_private_regrade(
    client, session, users
) -> None:
    """Another user's owner-only replacement regrade still hides retry state and
    lineage."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    _, (source_trial,), _, _ = await _shared_job(
        session, group, tasks[0], rewards=(0.75,), voids=0
    )
    _, foreign_trial = await _add_local_regrade(
        session, tasks[0], source_trial, owner_only=True
    )
    foreign_trial.submitted_by = READ_SHARE
    await session.flush()

    retry_res = await client.get(
        f"/run-groups/{group.group_id}/retry-state", headers=as_user(OWNER)
    )
    lineage_res = await client.get(
        f"/run-groups/{group.group_id}/lineage", headers=as_user(OWNER)
    )
    assert retry_res.status_code == 404, retry_res.text
    assert lineage_res.status_code == 200, lineage_res.text
    assert lineage_res.json()["trial_data_visible"] is False
    assert lineage_res.json()["items"] == []
    assert lineage_res.json()["total"] == 0


async def test_benchmark_recipient_gets_empty_lineage_after_purge(
    client, session, users, fake_catalogs, tmp_path, monkeypatch
) -> None:
    """A benchmark read-share recipient gets withheld empty lineage after a purge."""
    started, group_id, *_rest = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )
    group = await session.get(RunGroup, group_id)
    assert group is not None and group.custom_benchmark_id is not None
    benchmark = await session.get(CustomBenchmark, group.custom_benchmark_id)
    assert benchmark is not None
    benchmark.visibility = "private"
    benchmark.published_at = None
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=READ_SHARE,
            can_edit=False,
            granted_by=USER,
        )
    )
    await session.flush()

    lineage_path = f"/run-groups/{started['group_id']}/lineage"
    before = await client.get(lineage_path, headers=as_user(READ_SHARE))
    assert before.status_code == 200, before.text
    assert before.json()["trial_data_visible"] is True
    assert before.json()["total"] >= 1

    await _purge_failed_group_job(session, group_id, monkeypatch, tmp_path)

    after = await client.get(lineage_path, headers=as_user(READ_SHARE))
    assert after.status_code == 200, after.text
    assert after.json()["trial_data_visible"] is False
    assert after.json()["items"] == []
    assert after.json()["total"] == 0


async def test_trialless_private_job_withholds_retry_state(
    client, session, users
) -> None:
    """A launched group whose trialless job carries owner-only skill evidence
    still reveals retry state to its submitter and withholds it from operators."""
    dataset_id, tasks = await _dataset_benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="trialless-retry-state"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    body = created.json()
    group_id = UUID(body["group_id"])
    job_id = UUID(body["children"][0]["job_id"])
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    job.harbor_job_config = {
        **job.harbor_job_config,
        "skill_overlay": {"owner_only": True},
    }
    await session.flush()

    path = f"/run-groups/{group_id}/retry-state"
    owner_res = await client.get(path, headers=as_user(USER))
    assert owner_res.status_code == 200, owner_res.text

    operator_res = await client.get(path, headers=as_user(ADMIN))
    assert operator_res.status_code == 404, operator_res.text
    assert operator_res.json() == {"detail": f"no run group {group_id}"}

    # Replace the current slot execution with a foreign owner-only trialless job.
    foreign_job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=READ_SHARE,
        task_id=tasks[0].task_id,
        status=RunStatus.RUNNING,
        harbor_job_config={"owner_only": True},
        estimated_usd=None,
    )
    session.add(foreign_job)
    await session.flush()
    slot_id = await session.scalar(
        sa.select(RunGroupAttemptSlot.slot_id).where(
            RunGroupAttemptSlot.group_id == group_id
        )
    )
    assert slot_id is not None
    current = await session.get(RunGroupAttemptCurrentExecution, slot_id)
    assert current is not None
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot_id,
            attempt_number=1,
            group_id=group_id,
            task_id=tasks[0].task_id,
            job_id=foreign_job.job_id,
            predecessor_attempt_number=0,
            predecessor_job_id=job_id,
            reason_code=None,
            next_attempt_at=None,
        )
    )
    await session.flush()
    current.attempt_number = 1
    current.job_id = foreign_job.job_id
    await session.flush()

    withheld_owner = await client.get(path, headers=as_user(USER))
    assert withheld_owner.status_code == 404, withheld_owner.text
    assert withheld_owner.json() == {"detail": f"no run group {group_id}"}
