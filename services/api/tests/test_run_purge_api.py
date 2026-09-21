"""455: an admin permanently deletes failed/cancelled runs, preview first.

Fixtures write the shapes production actually uses: `LocalNamedObjectStore`
(`ge_core.gcp_batch.objects`) is the local-lane implementation of the same
`NamedObjectStore` protocol GCS and S3 implement (its module docstring: "GCS
in production, a directory in tests"), wired in exactly the way
`job_logs.live_relay_store_for` hands one to a route -- through
`app.state.live_relay_store`, the same seam `deps.get_live_relay_store` reads.
Job, job-result and trial rows use the same tables and columns
`services.jobs` and `services.run_outputs` write.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    Job,
    JobProviderPhase,
    JobSubmission,
    RunPurge,
    Trial,
    TrialCriterionResult,
    TrialReward,
)
from ge_api.services import run_purge as run_purge_module
from ge_api.services.run_outputs import LaneOutputUnavailable
from ge_api.testing import as_user
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import RunStatus

ADMIN = "dev-admin"
RUNNER = "dev-contributor"

_OLD = timedelta(hours=48)
_YOUNG = timedelta(hours=1)


def _now() -> datetime:
    return datetime.now(UTC)


def _point_data_root(api_app, data_root: Path) -> Path:
    """455: `runner_work_dir` is `data_dir/runs`; point it at a temp tree so
    the containment check in `_local_target` has something real to check."""
    services = api_app.state.services
    new_settings = services.settings.model_copy(update={"data_dir": data_root})
    api_app.state.services = replace(services, settings=new_settings)
    return data_root / "runs"


async def _job(
    session: AsyncSession,
    runs_root: Path,
    *,
    status: RunStatus = RunStatus.FAILED,
    environment: str = "docker",
    finished_age: timedelta = _OLD,
    with_reward: bool = False,
    with_criterion: bool = False,
    with_phase: bool = False,
) -> JobSubmission:
    job_id = uuid4()
    if environment == "docker":
        # `LocalHarborRunner.job_dir`: `<work_dir>/<job_id>/jobs/<job_id>`.
        job_dir = runs_root / str(job_id)
        output_dir = job_dir / "jobs" / str(job_id)
    else:
        # `batch_job_dir`: `<work_dir>/<lane>/<job_id>/grader/jobs/<job_id>`, a handle.
        job_dir = runs_root / environment / str(job_id)
        output_dir = job_dir / "grader" / "jobs" / str(job_id)
    output_dir.mkdir(parents=True)
    (job_dir / "handle.json").write_text("{}")
    (job_dir / "harbor.log").write_text("harbor: done\n")
    job = JobSubmission(
        job_id=job_id,
        env=[],
        credentials=[],
        submitted_by=RUNNER,
        status=status,
        environment=environment,
        harbor_job_config={},
        output_dir=str(output_dir),
        finished_at=None if finished_age is None else _now() - finished_age,
    )
    session.add(job)
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=1))
    await session.flush()
    if with_phase:
        session.add(
            JobProviderPhase(
                job_id=job_id,
                phase="agent",
                provider=environment,
                external_job_name="ge-agent",
            )
        )
        await session.flush()
    if with_reward or with_criterion:
        trial = Trial(
            trial_id=uuid4(),
            job_id=job_id,
            trial_name="t1",
            task_name="acme/unindexed",
            agent_name="antigravity-cli",
            submitted_by=RUNNER,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
        )
        session.add(trial)
        await session.flush()
        if with_reward:
            session.add(
                TrialReward(
                    trial_id=trial.trial_id,
                    dimension="reward",
                    value=0.0,
                    status="scored",
                )
            )
        if with_criterion:
            session.add(
                TrialCriterionResult(
                    trial_id=trial.trial_id,
                    dimension="reward",
                    criterion_id="c1",
                    status="scored",
                    score=1.0,
                    passed=True,
                )
            )
        await session.flush()
    return job


async def _preview(
    client, *, statuses=("failed", "cancelled"), lanes=None, older_than_days=0
):
    body = {"statuses": list(statuses), "older_than_days": older_than_days}
    if lanes is not None:
        body["lanes"] = lanes
    response = await client.post(
        "/admin/runs/purge/preview", json=body, headers=as_user(ADMIN)
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_succeeded_never_eligible(
    session, users, api_app, client, tmp_path
) -> None:
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root, status=RunStatus.SUCCEEDED)
    preview = await _preview(client)
    assert str(job.job_id) not in preview["job_ids"]
    assert preview["total"] == 0


async def test_pending_and_running_never_eligible(session, users, tmp_path) -> None:
    """Enforced in the query itself (`eligible_jobs_query` intersects the
    caller's statuses with `PURGEABLE_STATUSES`), not by the request schema
    that only accepts 'failed'/'cancelled' in the first place."""
    runs_root = tmp_path / "ge-data" / "runs"
    pending = await _job(
        session, runs_root, status=RunStatus.PENDING, finished_age=None
    )
    running = await _job(
        session, runs_root, status=RunStatus.RUNNING, finished_age=_OLD
    )
    succeeded = await _job(session, runs_root, status=RunStatus.SUCCEEDED)
    filters = run_purge_module.RunPurgeFilterValues(
        statuses=frozenset(RunStatus),  # a hypothetical caller asking for everything
        lanes=None,
        older_than_days=0,
    )
    ids = await run_purge_module.eligible_job_ids(session, filters)
    assert pending.job_id not in ids
    assert running.job_id not in ids
    assert succeeded.job_id not in ids


async def test_failed_job_with_a_reward_never_eligible(
    session, users, api_app, client, tmp_path
) -> None:
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root, with_reward=True)
    preview = await _preview(client)
    assert str(job.job_id) not in preview["job_ids"]


async def test_failed_job_with_a_criterion_row_never_eligible(
    session, users, api_app, client, tmp_path
) -> None:
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root, with_criterion=True)
    preview = await _preview(client)
    assert str(job.job_id) not in preview["job_ids"]


async def test_younger_than_24h_never_eligible(
    session, users, api_app, client, tmp_path
) -> None:
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root, finished_age=_YOUNG)
    preview = await _preview(client, older_than_days=0)
    assert str(job.job_id) not in preview["job_ids"]


async def test_cancelled_eligible_only_when_asked(
    session, users, api_app, client, tmp_path
) -> None:
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    failed = await _job(session, runs_root, status=RunStatus.FAILED)
    cancelled = await _job(session, runs_root, status=RunStatus.CANCELLED)

    only_failed = await _preview(client, statuses=("failed",))
    assert str(failed.job_id) in only_failed["job_ids"]
    assert str(cancelled.job_id) not in only_failed["job_ids"]

    only_cancelled = await _preview(client, statuses=("cancelled",))
    assert str(cancelled.job_id) in only_cancelled["job_ids"]
    assert str(failed.job_id) not in only_cancelled["job_ids"]


async def test_lane_filter(session, users, api_app, client, tmp_path) -> None:
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    docker_job = await _job(session, runs_root, environment="docker")
    gcp_job = await _job(session, runs_root, environment="gcpbatch")

    preview = await _preview(client, lanes=["docker"])
    assert str(docker_job.job_id) in preview["job_ids"]
    assert str(gcp_job.job_id) not in preview["job_ids"]


async def test_non_admin_refused(session, users, api_app, client, tmp_path) -> None:
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    await _job(session, runs_root)
    preview_response = await client.post(
        "/admin/runs/purge/preview",
        json={"statuses": ["failed"], "older_than_days": 0},
        headers=as_user(RUNNER),
    )
    assert preview_response.status_code == 403

    purge_response = await client.post(
        "/admin/runs/purge",
        json={"preview_token": "whatever"},
        headers=as_user(RUNNER),
    )
    assert purge_response.status_code == 403


async def test_purge_without_a_matching_preview_refused(client) -> None:
    response = await client.post(
        "/admin/runs/purge",
        json={"preview_token": "not-a-real-token"},
        headers=as_user(ADMIN),
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "purge_preview_expired"


async def test_stop_on_first_failure_leaves_database_rows_intact_when_bucket_fails(
    session, users, api_app, client, tmp_path
) -> None:
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root, environment="gcpbatch", with_phase=True)
    assert Path(job.output_dir).is_dir()

    async def _failing_relay(job, phase):
        raise LaneOutputUnavailable("bucket outage")

    api_app.state.live_relay_store = _failing_relay
    try:
        preview = await _preview(client, lanes=["gcpbatch"])
        assert str(job.job_id) in preview["job_ids"]
        purge = await client.post(
            "/admin/runs/purge",
            json={"preview_token": preview["preview_token"]},
            headers=as_user(ADMIN),
        )
    finally:
        del api_app.state.live_relay_store
    assert purge.status_code == 200, purge.text
    outcome = purge.json()["outcomes"][0]
    assert outcome["purged"] is False
    assert outcome["failed_step"] == "bucket"

    # local: untouched.
    assert Path(job.output_dir).is_dir()
    # database: untouched.
    still_there = await session.get(JobSubmission, job.job_id)
    assert still_there is not None
    assert still_there.purged_at is None


async def test_local_failure_stops_before_the_database_step(
    session, users, api_app, client, tmp_path, monkeypatch
) -> None:
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root, environment="gcpbatch", with_phase=True)
    bucket_root = tmp_path / "lane-bucket"

    async def _relay(job, phase):
        return LocalNamedObjectStore(bucket_root)

    def _boom(target):
        raise OSError("disk full")

    api_app.state.live_relay_store = _relay
    monkeypatch.setattr(run_purge_module, "_purge_local_sync", _boom)
    try:
        preview = await _preview(client, lanes=["gcpbatch"])
        purge = await client.post(
            "/admin/runs/purge",
            json={"preview_token": preview["preview_token"]},
            headers=as_user(ADMIN),
        )
    finally:
        del api_app.state.live_relay_store
    assert purge.status_code == 200, purge.text
    outcome = purge.json()["outcomes"][0]
    assert outcome["purged"] is False
    assert outcome["failed_step"] == "local"

    still_there = await session.get(JobSubmission, job.job_id)
    assert still_there is not None
    assert still_there.purged_at is None


async def test_the_full_order_bucket_then_local_then_the_stamp(
    session, users, api_app, client, tmp_path
) -> None:
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root, environment="gcpbatch", with_phase=True)
    bucket_root = tmp_path / "lane-bucket"
    store = LocalNamedObjectStore(bucket_root)
    await store.write(f"jobs/{job.job_id}/agent/live/meta.json", b"{}")

    async def _relay(job, phase):
        return LocalNamedObjectStore(bucket_root)

    api_app.state.live_relay_store = _relay
    try:
        preview = await _preview(client, lanes=["gcpbatch"])
        purge = await client.post(
            "/admin/runs/purge",
            json={"preview_token": preview["preview_token"]},
            headers=as_user(ADMIN),
        )
    finally:
        del api_app.state.live_relay_store
    assert purge.status_code == 200, purge.text
    outcome = purge.json()["outcomes"][0]
    assert outcome["purged"] is True
    assert outcome["bucket_objects_deleted"] == 1
    assert outcome["local_bytes_freed"] > 0

    assert not await store.exists(f"jobs/{job.job_id}/agent/live/meta.json")
    assert not Path(job.output_dir).exists()
    # O1 (principal, 2026-09-21): the files go and the row stays, stamped.
    await session.refresh(job)
    assert job.purged_at is not None


async def test_a_blob_shared_with_another_job_survives(
    session, users, api_app, client, tmp_path
) -> None:
    """No delete method exists on `ObjectStorage` (the content-addressed
    store), so a phase tree's manifest and file blobs are never removed by a
    purge -- shared with another job or not. Only the named `jobs/<id>/...`
    objects (this job's live-relay batches) are ever deleted."""
    from ge_core.adapters.local_storage import LocalFileStorage

    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root, environment="gcpbatch", with_phase=True)

    cas = LocalFileStorage(tmp_path / "cas")
    stored = await cas.put_bytes(b"a phase tree manifest another job also names")

    async def _relay(job, phase):
        return LocalNamedObjectStore(tmp_path / "lane-bucket")

    api_app.state.live_relay_store = _relay
    try:
        preview = await _preview(client, lanes=["gcpbatch"])
        purge = await client.post(
            "/admin/runs/purge",
            json={"preview_token": preview["preview_token"]},
            headers=as_user(ADMIN),
        )
    finally:
        del api_app.state.live_relay_store
    assert purge.status_code == 200, purge.text
    outcome = purge.json()["outcomes"][0]
    assert outcome["job_id"] == str(job.job_id)
    assert outcome["purged"] is True
    assert await cas.exists(stored.digest)


async def test_the_audit_record_is_written(
    session, users, api_app, client, tmp_path
) -> None:
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root, environment="docker")

    preview = await _preview(client)
    purge = await client.post(
        "/admin/runs/purge",
        json={"preview_token": preview["preview_token"]},
        headers=as_user(ADMIN),
    )
    assert purge.status_code == 200, purge.text
    purge_id = purge.json()["purge_id"]

    row = await session.get(RunPurge, purge_id)
    assert row is not None
    assert row.requested_by == ADMIN
    assert job.job_id in row.job_ids
    assert {o.job_id for o in row.outcomes} == {job.job_id}
    assert row.outcomes[0].purged is True


async def test_dry_run_preview_changes_nothing(
    session, users, api_app, client, tmp_path
) -> None:
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root)

    before = await _preview(client)
    assert str(job.job_id) in before["job_ids"]

    still_there = await session.get(JobSubmission, job.job_id)
    assert still_there is not None
    assert still_there.purged_at is None
    assert Path(job.output_dir).is_dir()
    no_audit = (await session.scalars(sa.select(RunPurge))).all()
    assert no_audit == []

    after = await _preview(client)
    assert after["total"] == before["total"]


async def test_a_purged_run_group_job_keeps_its_rows_its_spend_and_its_lineage(
    session, users, api_app, client, tmp_path
) -> None:
    """455, measured 2026-09-21: 180 of 195 eligible jobs carry a RESTRICT
    `run_group_attempt_executions` row and 10 carry spend, so the rows stay."""
    from test_run_groups_api import USER, _benchmark, _request

    from ge_api.db.tables import CostAttribution, RunGroupAttemptExecution

    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="purge-run-group-job"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    job_id = UUID(created.json()["children"][0]["job_id"])
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    # `LocalHarborRunner.job_dir` writes `<work_dir>/<job_id>/jobs/<job_id>`.
    job_dir = runs_root / str(job_id)
    output_dir = job_dir / "jobs" / str(job_id)
    output_dir.mkdir(parents=True)
    (job_dir / "harbor.log").write_text("harbor: image publish failed\n")
    job.output_dir = str(output_dir)
    job.status = RunStatus.FAILED
    job.failure_reason = "image_publish_failed"
    job.finished_at = _now() - _OLD
    session.add(Job(job_id=job_id, n_total_trials=1))
    await session.flush()
    trial = Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name="t1",
        task_name="acme/unindexed",
        agent_name="nop",
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()
    session.add(CostAttribution(trial_id=trial.trial_id, job_id=job_id, user_id=USER))
    await session.flush()

    preview = await _preview(client, lanes=["docker"])
    assert str(job_id) in preview["job_ids"]
    purge = await client.post(
        "/admin/runs/purge",
        json={"preview_token": preview["preview_token"]},
        headers=as_user(ADMIN),
    )

    assert purge.status_code == 200, purge.text
    outcome = next(o for o in purge.json()["outcomes"] if o["job_id"] == str(job_id))
    assert outcome["purged"] is True, outcome
    assert not job_dir.exists()
    await session.refresh(job)
    assert job.purged_at is not None
    assert await session.get(CostAttribution, trial.trial_id) is not None
    executions = await session.scalars(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.job_id == job_id
        )
    )
    assert len(list(executions)) == 4
    again = await _preview(client, lanes=["docker"])
    assert str(job_id) not in again["job_ids"]

    listed = await client.get("/runs", headers=as_user(USER))
    assert str(job_id) not in {row["job_id"] for row in listed.json()["items"]}
    shown = await client.get(
        "/runs", params={"include_purged": "true"}, headers=as_user(USER)
    )
    assert str(job_id) in {row["job_id"] for row in shown.json()["items"]}
