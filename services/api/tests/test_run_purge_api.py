"""455: an admin purges failed and cancelled runs, preview first. The bucket here is
`LocalNamedObjectStore`, wired through `app.state.live_relay_store` as `deps` does."""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    Job,
    JobProviderPhase,
    JobSubmission,
    RunPurge,
    RunPurgePreviewToken,
    Trial,
    TrialCriterionResult,
    TrialMetricProjection,
    TrialRecord,
    TrialReward,
)
from ge_api.services import run_group_lanes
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
    phase: str = "agent",
    output_digest: str | None = None,
    kind: str = "harbor_run",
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
        kind=kind,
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
                phase=phase,
                provider=environment,
                external_job_name="ge-agent",
                output_digest=output_digest,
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
    """The query enforces it: `eligible_jobs_query` intersects the caller's statuses
    with `PURGEABLE_STATUSES`, whatever a request schema lets through."""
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
    """A local lane's run folder is the step that can fail here; a remote lane
    keeps no folder on any host (SN-U11)."""
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(
        session, runs_root, environment="docker", with_phase=True, phase="grader"
    )
    bucket_root = tmp_path / "lane-bucket"

    async def _relay(job, phase):
        return LocalNamedObjectStore(bucket_root)

    def _boom(target):
        raise OSError("disk full")

    api_app.state.live_relay_store = _relay
    monkeypatch.setattr(run_purge_module, "_purge_local_sync", _boom)
    try:
        preview = await _preview(client, lanes=["docker"])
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


@pytest.mark.parametrize(
    ("lane", "phase"), [("docker", "grader"), ("gcpbatch", "agent")]
)
async def test_a_purge_frees_each_lanes_own_record_then_stamps(
    session, users, api_app, client, tmp_path, lane, phase
) -> None:
    """A batch run's record is its bucket objects and it keeps no folder (SN-U11),
    so an older worker's leftover is not this purge's; a docker run's is its folder."""
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root, environment=lane, with_phase=True, phase=phase)
    trial_id = uuid4()
    session.add(
        Trial(
            trial_id=trial_id,
            job_id=job.job_id,
            trial_name="metrics",
            task_name="acme/unindexed",
            agent_name="codex",
            submitted_by=RUNNER,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
        )
    )
    await session.flush()
    session.add(
        TrialMetricProjection(
            trial_id=trial_id,
            source_revision="source",
            extractor_version=1,
            document={"tools": {"exec": 1}},
        )
    )
    session.add(
        TrialRecord(
            trial_id=trial_id,
            source_revision="source",
            extractor_version=1,
            scrub_version=1,
            complete=True,
        )
    )
    await session.flush()
    bucket_root = tmp_path / "lane-bucket"
    store = LocalNamedObjectStore(bucket_root)
    await store.write(f"jobs/{job.job_id}/{phase}/live/meta.json", b"{}")

    async def _relay(job, phase):
        return LocalNamedObjectStore(bucket_root)

    api_app.state.live_relay_store = _relay
    try:
        preview = await _preview(client, lanes=[lane])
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
    if lane == "docker":
        assert outcome["bucket_objects_deleted"] == 0
        assert outcome["local_bytes_freed"] > 0
        assert not Path(job.output_dir).exists()
    else:
        assert outcome["bucket_objects_deleted"] == 1
        assert not await store.exists(f"jobs/{job.job_id}/{phase}/live/meta.json")
        assert outcome["local_bytes_freed"] == 0
        assert Path(job.output_dir).is_dir()
    # O1 (principal, 2026-09-21): the files go and the row stays, stamped.
    await session.refresh(job)
    assert job.purged_at is not None
    assert await session.get(TrialMetricProjection, trial_id) is None
    # A purge takes the rows copied from the files it removed.
    assert (
        await session.scalar(
            sa.select(TrialRecord.record_id).where(TrialRecord.trial_id == trial_id)
        )
        is None
    )


async def test_a_blob_shared_with_another_job_survives(
    session, users, api_app, client, tmp_path
) -> None:
    """A purge deletes only the named `jobs/<id>/...` objects. A phase tree's manifest
    and blobs stay, shared with another job or not."""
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


async def test_purge_keeps_the_root_manifest_for_the_sweep(
    session, users, api_app, client, tmp_path, bundle_storage
) -> None:
    """459: the tree's root manifest is the only trace from a purged run to
    its file blobs, so the purge leaves it and `content-store-sweep` reclaims
    both; the purge itself deletes only the named `jobs/<id>/...` objects."""
    tree = tmp_path / "docker-tree"
    (tree / "jobs" / "j").mkdir(parents=True)
    (tree / "jobs" / "j" / "result.json").write_text("{}")
    stored = await bundle_storage.put_dir_layered(tree)

    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    await _job(
        session,
        runs_root,
        environment="docker",
        with_phase=True,
        phase="grader",
        output_digest=stored.digest,
    )

    preview = await _preview(client, lanes=["docker"])
    purge = await client.post(
        "/admin/runs/purge",
        json={"preview_token": preview["preview_token"]},
        headers=as_user(ADMIN),
    )
    assert purge.status_code == 200, purge.text
    outcome = purge.json()["outcomes"][0]
    assert outcome["purged"] is True
    assert outcome["bucket_objects_deleted"] == 0
    assert await bundle_storage.exists(stored.digest)

    from ge_api.services.content_store_sweep import sweep_content_store

    report = await sweep_content_store(
        session, bundle_storage, delete=True, writers_stopped=True
    )
    assert stored.digest in report.deleted
    assert not await bundle_storage.exists(stored.digest)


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
    rows = {row["job_id"]: row for row in shown.json()["items"]}
    assert rows[str(job_id)]["purged_at"] is not None


async def test_a_failure_midway_keeps_the_stamps_of_the_jobs_already_purged(
    session, users, api_app, client, tmp_path, monkeypatch
) -> None:
    """Review P0: one commit after the whole set rolled every stamp back when a later
    job raised, for jobs whose files were already gone."""
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    first = await _job(session, runs_root, finished_age=timedelta(hours=72))
    second = await _job(session, runs_root, finished_age=timedelta(hours=60))
    await session.commit()
    preview = await _preview(client, lanes=["docker"])
    assert preview["job_ids"] == [str(first.job_id), str(second.job_id)]
    real = run_purge_module._purge_one_job

    async def second_explodes(session, job_id, *args):
        if job_id == second.job_id:
            raise RuntimeError("connection reset")
        return await real(session, job_id, *args)

    monkeypatch.setattr(run_purge_module, "_purge_one_job", second_explodes)
    purge = await client.post(
        "/admin/runs/purge",
        json={"preview_token": preview["preview_token"]},
        headers=as_user(ADMIN),
    )

    assert purge.status_code == 200, purge.text
    by_job = {o["job_id"]: o for o in purge.json()["outcomes"]}
    assert by_job[str(first.job_id)]["purged"] is True
    assert by_job[str(second.job_id)]["purged"] is False
    assert "connection reset" in by_job[str(second.job_id)]["reason"]
    await session.refresh(first)
    await session.refresh(second)
    assert first.purged_at is not None
    assert second.purged_at is None


async def test_a_preview_token_is_good_for_one_purge(
    session, users, api_app, client, tmp_path
) -> None:
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    await _job(session, runs_root)
    preview = await _preview(client, lanes=["docker"])
    body = {"preview_token": preview["preview_token"]}

    once = await client.post("/admin/runs/purge", json=body, headers=as_user(ADMIN))
    twice = await client.post("/admin/runs/purge", json=body, headers=as_user(ADMIN))

    assert once.status_code == 200, once.text
    assert twice.status_code == 409
    assert twice.json()["detail"] == {"code": "purge_preview_expired"}


async def test_a_preview_confirmed_on_another_replica_purges(
    session, users, api_app, client, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The preview is a row named by its token's digest, so a confirm served by a
    process that never saw it still purges (red before: a 409)."""
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    await _job(session, runs_root)
    preview = await _preview(client, lanes=["docker"])
    monkeypatch.setattr(
        run_purge_module, "_PREVIEW_CACHE", OrderedDict(), raising=False
    )
    token = preview["preview_token"]
    stored = await session.scalars(sa.select(RunPurgePreviewToken.token_sha256))
    assert list(stored) == [hashlib.sha256(token.encode()).hexdigest()]

    purge = await client.post(
        "/admin/runs/purge", json={"preview_token": token}, headers=as_user(ADMIN)
    )

    assert purge.status_code == 200, purge.text
    left = sa.select(sa.func.count()).select_from(RunPurgePreviewToken)
    assert await session.scalar(left) == 0


async def test_an_expired_preview_is_refused(
    session, users, api_app, client, tmp_path
) -> None:
    """A token past its row's `expires_at` purges nothing, on any replica."""
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root)
    preview = await _preview(client, lanes=["docker"])
    await session.execute(
        sa.update(RunPurgePreviewToken).values(
            expires_at=sa.func.now() - timedelta(seconds=1)
        )
    )

    purge = await client.post(
        "/admin/runs/purge",
        json={"preview_token": preview["preview_token"]},
        headers=as_user(ADMIN),
    )

    assert purge.status_code == 409
    assert purge.json()["detail"] == {"code": "purge_preview_expired"}
    await session.refresh(job)
    assert job.purged_at is None


async def test_a_job_graded_after_the_preview_is_left_alone(
    session, users, api_app, client, tmp_path
) -> None:
    """The preview and the purge are two requests apart; a regrade can land between."""
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root)
    preview = await _preview(client, lanes=["docker"])
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name="t1",
        task_name="acme/unindexed",
        agent_name="nop",
        submitted_by=RUNNER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id, dimension="reward", value=1.0, status="scored"
        )
    )
    await session.flush()

    purge = await client.post(
        "/admin/runs/purge",
        json={"preview_token": preview["preview_token"]},
        headers=as_user(ADMIN),
    )

    outcome = purge.json()["outcomes"][0]
    assert (outcome["purged"], outcome["reason"]) == (False, "no longer eligible")
    assert Path(job.output_dir).is_dir()
    await session.refresh(job)
    assert job.purged_at is None


async def test_a_purge_acts_only_on_the_jobs_its_preview_showed(
    session, users, api_app, client, tmp_path, monkeypatch
) -> None:
    """Review: the preview showed 200 ids and the purge acted on every eligible job."""
    monkeypatch.setattr(run_purge_module, "_PREVIEW_JOB_IDS_SHOWN", 2)
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    jobs = [
        await _job(session, runs_root, finished_age=timedelta(hours=100 - n))
        for n in range(3)
    ]
    preview = await _preview(client, lanes=["docker"])
    assert (preview["total"], preview["job_ids_truncated"]) == (3, True)

    purge = await client.post(
        "/admin/runs/purge",
        json={"preview_token": preview["preview_token"]},
        headers=as_user(ADMIN),
    )

    assert {o["job_id"] for o in purge.json()["outcomes"]} == set(preview["job_ids"])
    assert len(purge.json()["outcomes"]) == 2
    await session.refresh(jobs[2])
    assert jobs[2].purged_at is None
    assert Path(jobs[2].output_dir).is_dir()


async def test_objects_deleted_before_a_bucket_failure_are_still_counted(
    session, users, api_app, client, tmp_path
) -> None:
    """Review: each phase opens its own store; when the second one failed, the audit
    row said 0 objects went, though the first phase's already had."""
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root, environment="gcpbatch", with_phase=True)
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase="grader",
            provider="gcpbatch",
            external_job_name="ge-grader",
        )
    )
    await session.flush()
    agent_bucket = LocalNamedObjectStore(tmp_path / "agent-bucket")
    await agent_bucket.write(f"jobs/{job.job_id}/agent/live/meta.json", b"{}")

    async def _relay(job, phase):
        if phase == "grader":
            raise LaneOutputUnavailable("grader bucket unreachable")
        return LocalNamedObjectStore(tmp_path / "agent-bucket")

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

    outcome = purge.json()["outcomes"][0]
    assert (outcome["purged"], outcome["failed_step"]) == (False, "bucket")
    assert outcome["bucket_objects_deleted"] == 1
    assert Path(job.output_dir).is_dir()


async def test_a_gate_or_analysis_job_is_never_a_run_to_purge(
    session, users, api_app, client, tmp_path
) -> None:
    """PR review: `job_submissions` also holds gate and trial-analysis jobs
    (`GATE_KIND`, `TRIAL_ANALYZE_KIND`); `list_runs` filters on kind, this did not."""
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    gate = await _job(session, runs_root, kind="validity_gate")
    analysis = await _job(session, runs_root, kind="trial_analyze")
    run = await _job(session, runs_root)

    preview = await _preview(client, lanes=["docker"])

    assert preview["job_ids"] == [str(run.job_id)]
    assert {str(gate.job_id), str(analysis.job_id)}.isdisjoint(preview["job_ids"])


async def test_a_source_feeding_an_active_regrade_is_left_alone(
    session, users, api_app, client, tmp_path
) -> None:
    """PR review: `prepare_grading_retry` symlinks the source's trial folder, so the
    source stays while a regrade (the row `jobs.py` writes for one) is active."""
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    source = await _job(session, runs_root)
    trial = Trial(
        trial_id=uuid4(),
        job_id=source.job_id,
        trial_name="t1",
        task_name="acme/unindexed",
        agent_name="nop",
        submitted_by=RUNNER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()
    regrade = JobSubmission(
        job_id=uuid4(),
        env=[],
        credentials=[],
        submitted_by=RUNNER,
        kind="harbor_run",
        retry_of_trial_id=trial.trial_id,
        source_evidence_digest="sha256:" + "a" * 64,
        status=RunStatus.PENDING,
        environment="docker",
        harbor_job_config={},
    )
    session.add(regrade)
    await session.flush()

    held = await _preview(client, lanes=["docker"])
    assert str(source.job_id) not in held["job_ids"]

    regrade.status = RunStatus.FAILED
    await session.flush()
    freed = await _preview(client, lanes=["docker"])
    assert str(source.job_id) in freed["job_ids"]


async def test_a_close_failure_keeps_the_count_of_objects_already_deleted(
    session, users, api_app, client, tmp_path
) -> None:
    """PR review: a `close()` that raised in `finally` skipped `_BucketStepFailed`, so
    the audit row said no objects went and named no failed step."""
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root, environment="gcpbatch", with_phase=True)
    bucket = LocalNamedObjectStore(tmp_path / "agent-bucket")
    await bucket.write(f"jobs/{job.job_id}/agent/live/meta.json", b"{}")

    class _ClosesBadly:
        async def delete_prefix(self, prefix: str) -> int:
            return await bucket.delete_prefix(prefix)

        async def close(self) -> None:
            raise RuntimeError("session already closed")

    async def _relay(job, phase):
        return _ClosesBadly()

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

    outcome = purge.json()["outcomes"][0]
    assert outcome["bucket_objects_deleted"] == 1
    assert (outcome["purged"], outcome["lane"]) == (True, "gcpbatch")


async def test_the_job_row_is_locked_before_its_files_go(
    session, users, api_app, client, tmp_path
) -> None:
    """PR review: `ingest_job_result` takes `FOR UPDATE` on the job row before it writes
    rewards; the purge read eligibility unlocked, so a grade could land mid-purge."""
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root, environment="gcpbatch", with_phase=True)
    events: list[str] = []

    def _record(conn, cursor, statement, parameters, context, executemany) -> None:
        # The job lock is `FOR NO KEY UPDATE`, so the projection's key checks pass.
        if "FOR NO KEY UPDATE" in statement and "job_submissions" in statement:
            events.append("lock")
        elif "trial_rewards" in statement:
            events.append("eligibility")

    class _Records:
        async def delete_prefix(self, prefix: str) -> int:
            events.append("delete")
            return 0

    async def _relay(job, phase):
        return _Records()

    connection = (await session.connection()).sync_connection
    api_app.state.live_relay_store = _relay
    try:
        preview = await _preview(client, lanes=["gcpbatch"])
        sa.event.listen(connection, "before_cursor_execute", _record)
        purge = await client.post(
            "/admin/runs/purge",
            json={"preview_token": preview["preview_token"]},
            headers=as_user(ADMIN),
        )
    finally:
        sa.event.remove(connection, "before_cursor_execute", _record)
        del api_app.state.live_relay_store

    assert purge.json()["outcomes"][0]["job_id"] == str(job.job_id)
    assert events == ["lock", "eligibility", "delete"]


async def test_a_commit_that_fails_after_the_files_went_is_recorded_and_the_rest_go_on(
    session, users, api_app, client, tmp_path, monkeypatch
) -> None:
    """PR review: the per-job commit sat outside the failure boundary, so one failed
    commit aborted the request with files gone and no outcome row for them."""
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    first = await _job(session, runs_root, finished_age=timedelta(hours=72))
    second = await _job(session, runs_root, finished_age=timedelta(hours=60))
    (Path(first.output_dir) / "result.json").write_text("x" * 64)
    first_id, second_id = (
        str(first.job_id),
        str(second.job_id),
    )  # a rollback expires them
    preview = await _preview(client, lanes=["docker"])
    real_commit = session.commit
    calls = {"n": 0}

    async def second_commit_fails() -> None:
        calls["n"] += 1
        if calls["n"] == 2:  # 1 is the purge header, 2 is the first job's stamp
            raise ConnectionError("server closed the connection")
        await real_commit()

    monkeypatch.setattr(session, "commit", second_commit_fails)
    purge = await client.post(
        "/admin/runs/purge",
        json={"preview_token": preview["preview_token"]},
        headers=as_user(ADMIN),
    )

    assert purge.status_code == 200, purge.text
    by_job = {o["job_id"]: o for o in purge.json()["outcomes"]}
    lost = by_job[first_id]
    assert (lost["purged"], lost["failed_step"]) == (False, "database")
    assert lost["local_bytes_freed"] >= 64
    assert "server closed the connection" in lost["reason"]
    assert by_job[second_id]["purged"] is True


async def test_bytes_removed_before_a_local_failure_are_still_counted(
    session, users, api_app, client, tmp_path, monkeypatch
) -> None:
    """PR review: `rmtree` that stopped part-way reported 0 bytes freed, though files
    had gone. The bucket step keeps its partial count; the local step did not."""
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root)
    job_dir = Path(job.output_dir).parent.parent
    (job_dir / "harbor.log").write_text("x" * 100)
    (Path(job.output_dir) / "kept.bin").write_text("y" * 40)

    def _stops_part_way(target: Path) -> None:
        (target / "harbor.log").unlink()
        raise PermissionError(13, "Permission denied", str(target / "jobs"))

    monkeypatch.setattr(run_purge_module.shutil, "rmtree", _stops_part_way)
    preview = await _preview(client, lanes=["docker"])
    purge = await client.post(
        "/admin/runs/purge",
        json={"preview_token": preview["preview_token"]},
        headers=as_user(ADMIN),
    )

    outcome = purge.json()["outcomes"][0]
    assert (outcome["purged"], outcome["failed_step"]) == (False, "local")
    assert outcome["local_bytes_freed"] == 100


async def test_an_age_too_large_for_a_date_is_a_validation_error(
    session, users, api_app, client
) -> None:
    """PR review: `older_than_days=1000000` overflowed `_cutoff` into a 500."""
    response = await client.post(
        "/admin/runs/purge/preview",
        json={"statuses": ["failed"], "older_than_days": 1_000_000},
        headers=as_user(ADMIN),
    )
    assert response.status_code == 422, response.text


async def test_a_batch_job_whose_path_names_another_run_deletes_nothing(
    session, users, api_app, client, tmp_path
) -> None:
    """PR review: `batch_job_dir` checks the folder's shape and `handle.json`, not whose
    folder it is, so a stale `output_dir` would have removed another run's tree."""
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    kept = await _job(
        session, runs_root, environment="gcpbatch", status=RunStatus.SUCCEEDED
    )
    stale = await _job(session, runs_root, environment="gcpbatch")
    stale.output_dir = kept.output_dir
    await session.flush()

    preview = await _preview(client, lanes=["gcpbatch"])
    purge = await client.post(
        "/admin/runs/purge",
        json={"preview_token": preview["preview_token"]},
        headers=as_user(ADMIN),
    )

    outcome = purge.json()["outcomes"][0]
    assert outcome["job_id"] == str(stale.job_id)
    assert outcome["local_bytes_freed"] == 0
    assert Path(kept.output_dir).is_dir()
    assert preview["local_bytes_estimate"] == 0


async def test_the_purge_totals_are_durable_as_each_job_commits(
    session, users, api_app, client, tmp_path, monkeypatch
) -> None:
    """PR review: the totals were one update after the loop; when it failed, the header
    kept zeros for good, since the token was spent and every job already committed."""
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root)
    (Path(job.output_dir) / "result.json").write_text("x" * 64)
    preview = await _preview(client, lanes=["docker"])
    real_commit = session.commit
    calls = {"n": 0}

    async def a_commit_after_the_jobs_fails() -> None:
        calls["n"] += 1
        if calls["n"] == 3:  # 1 is the header, 2 is the one job, 3 was the totals
            raise ConnectionError("server closed the connection")
        await real_commit()

    monkeypatch.setattr(session, "commit", a_commit_after_the_jobs_fails)
    purge = await client.post(
        "/admin/runs/purge",
        json={"preview_token": preview["preview_token"]},
        headers=as_user(ADMIN),
    )

    assert purge.status_code == 200, purge.text
    assert purge.json()["local_bytes_freed"] >= 64
    stored = await session.scalar(
        sa.select(RunPurge.local_bytes_freed).where(
            RunPurge.purge_id == UUID(purge.json()["purge_id"])
        )
    )
    assert stored == purge.json()["local_bytes_freed"]


async def test_a_docker_job_already_shipped_and_removed_purges_with_nothing_local(
    session, users, api_app, client, tmp_path
) -> None:
    """457: `_ship_local_output` already removed the folder once it shipped;
    the purge's local step finds nothing there and reports 0, not an error."""
    import shutil

    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    job = await _job(session, runs_root, environment="docker", with_phase=False)
    job_dir = Path(job.output_dir).parent.parent
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase="grader",
            provider="docker",
            external_job_name=str(job.job_id),
            output_digest="sha256:" + "a" * 64,
        )
    )
    await session.flush()
    shutil.rmtree(job_dir)

    preview = await _preview(client, lanes=["docker"])
    purge = await client.post(
        "/admin/runs/purge",
        json={"preview_token": preview["preview_token"]},
        headers=as_user(ADMIN),
    )

    assert purge.status_code == 200, purge.text
    outcome = purge.json()["outcomes"][0]
    assert outcome["purged"] is True
    assert outcome["failed_step"] is None
    assert outcome["local_bytes_freed"] == 0


async def test_the_preview_counts_every_eligible_run_by_lane_and_status(
    session, users, api_app, client, tmp_path, monkeypatch
) -> None:
    """455 web half: Settings shows the counts by lane and status. They cover the whole
    eligible set, not only the ids one purge acts on."""
    monkeypatch.setattr(run_purge_module, "_PREVIEW_JOB_IDS_SHOWN", 1)
    runs_root = _point_data_root(api_app, tmp_path / "ge-data")
    await _job(session, runs_root)
    await _job(session, runs_root)
    await _job(session, runs_root, environment="gcpbatch", status=RunStatus.CANCELLED)
    await _job(session, runs_root, status=RunStatus.SUCCEEDED)

    preview = await _preview(client)

    assert len(preview["job_ids"]) == 1
    assert preview["counts"] == [
        {"lane": "docker", "status": "failed", "count": 2},
        {"lane": "gcpbatch", "status": "cancelled", "count": 1},
    ]


def test_api_tests_do_not_reach_the_local_docker_daemon() -> None:
    """Every API test gets the stubbed probe, whether or not its module asks for it."""
    assert run_group_lanes.require_local_docker.__module__ != run_group_lanes.__name__
