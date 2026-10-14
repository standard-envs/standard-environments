"""Comparison reads authorize every cache hit and avoid retained I/O once warm."""

from datetime import UTC, datetime

from run_groups_api_support import USER, _benchmark, _request
from test_trial_artifacts_api import RUNNER, STRANGER, _run, _task

from ge_api.db.tables import JobSubmission
from ge_api.db.tables.harbor import TrialMetricProjection
from ge_api.services.trace_metrics import EXTRACTOR_VERSION, source_revision
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility


async def test_indexed_snapshot_contains_lineage_and_task_names(client, session, users):
    """A run needs one metrics request instead of one request for every job and task."""
    dataset, tasks = await _benchmark(session, count=2)
    response = await client.post(
        "/run-groups",
        json=_request(dataset, tasks, key="metrics"),
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    group = response.json()
    result = await client.get(
        f"/observability/run_group/{group['group_id']}", headers=as_user(USER)
    )
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["group"]["group_id"] == group["group_id"]
    assert data["lineage"]
    assert set(data["tasks"]) == {str(t.task_id) for t in tasks}
    assert set(data["jobs"]) == {row["job_id"] for row in data["lineage"]}
    refused = await client.get(
        f"/observability/run_group/{group['group_id']}", headers=as_user(STRANGER)
    )
    assert refused.status_code == 404


async def test_warm_cache_authorization_revision_and_purge(
    client, session, users, tmp_path, monkeypatch
):
    """Private traces stay private; changed or purged sources cannot reuse the cache."""
    task = await _task(
        session, name="metrics-private", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    job = await session.get(JobSubmission, trial.job_id)
    projection = {
        "trace_status": "available",
        "trace_steps": [],
        "metrics": {},
        "tools": {},
    }
    session.add(
        TrialMetricProjection(
            trial_id=trial.trial_id,
            source_revision=source_revision(trial, job),
            extractor_version=EXTRACTOR_VERSION,
            document=projection,
        )
    )
    await session.flush()

    async def no_artifacts(*args, **kwargs):
        """A warm hit must never resolve retained artifacts."""
        raise AssertionError("warm cache read artifacts")

    monkeypatch.setattr(
        "ge_api.routers.observability.resolve_trial_artifacts", no_artifacts
    )
    url = f"/observability/trials/{trial.trial_id}/trace-metrics"
    response = await client.get(url, headers=as_user(RUNNER))
    assert response.status_code == 200, response.text
    assert response.json()["projection"] == projection
    assert (await client.get(url, headers=as_user(STRANGER))).status_code == 404
    job.purged_at = datetime.now(UTC)
    await session.flush()
    assert (await client.get(url, headers=as_user(RUNNER))).status_code == 404


async def test_public_trace_cache_is_readable_to_other_users(
    client, session, users, tmp_path
):
    """Public benchmark traces retain public visibility through the numeric cache."""
    task = await _task(
        session, name="metrics-public", visibility=TaskVisibility.BENCHMARK
    )
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    session.add(
        TrialMetricProjection(
            trial_id=trial.trial_id,
            source_revision=source_revision(trial, job),
            extractor_version=EXTRACTOR_VERSION,
            document={"trace_status": "available", "trace_steps": []},
        )
    )
    await session.flush()
    response = await client.get(
        f"/observability/trials/{trial.trial_id}/trace-metrics",
        headers=as_user(STRANGER),
    )
    assert response.status_code == 200, response.text


async def test_stale_cache_reextracts_without_returning_stale_metrics(
    client, session, users, tmp_path, monkeypatch
):
    """An extractor revision change invalidates cached projections."""
    task = await _task(session, name="metrics-stale", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    session.add(
        TrialMetricProjection(
            trial_id=trial.trial_id,
            source_revision="old",
            extractor_version=0,
            document={"stale": True},
        )
    )
    await session.flush()

    async def absent(*args, **kwargs):
        """An unavailable artifact is not cached as a permanent negative result."""
        return None

    monkeypatch.setattr("ge_api.routers.observability.resolve_trial_artifacts", absent)
    response = await client.get(
        f"/observability/trials/{trial.trial_id}/trace-metrics", headers=as_user(RUNNER)
    )
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "unavailable"
    assert "projection" not in response.json()


async def test_round_snapshot_keeps_public_members_and_refuses_private_members(
    client, session, users, tmp_path
):
    """Round reads use member visibility, even when the trial has no submitted job."""
    from uuid import uuid4

    from ge_api.db.tables import CompletedRound

    dataset, _ = await _benchmark(session, count=1)
    task = await _task(
        session, name="round-metrics", visibility=TaskVisibility.BENCHMARK
    )
    trial = await _run(session, tmp_path, task=task)
    trial.job_id = None
    round_id = uuid4()
    session.add(
        CompletedRound(
            round_id=round_id,
            dataset_id=dataset,
            config_digest="test-config",
            round_pool="community",
            round_number=1,
            member_trial_ids=[trial.trial_id],
            membership_digest="sha256:" + "a" * 64,
            completed_at=datetime.now(UTC),
        )
    )
    await session.flush()
    url = f"/observability/round/{round_id}"
    response = await client.get(url, headers=as_user(STRANGER))
    assert response.status_code == 200, response.text
    assert list(response.json()["trials"]) == [str(trial.trial_id)]
    assert response.json()["jobs"] == {}
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    assert (await client.get(url, headers=as_user(STRANGER))).status_code == 404


async def test_cold_read_populates_cache_and_next_read_skips_artifacts(
    client, session, users, tmp_path, monkeypatch
):
    """Finished local traces are extracted once and remain cache-readable."""
    task = await _task(session, name="cold-metrics", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    trial_id = trial.trial_id
    await session.flush()
    url = f"/observability/trials/{trial_id}/trace-metrics"
    first = await client.get(url, headers=as_user(RUNNER))
    assert first.status_code == 200, first.text
    assert first.json()["state"] == "available"
    assert first.json()["projection"]["metrics"]["steps"]["value"] == 0
    assert await session.get(TrialMetricProjection, trial_id) is not None

    async def no_artifacts(*args, **kwargs):
        """A second read must use the stored numeric projection."""
        raise AssertionError("warm read touched artifacts")

    monkeypatch.setattr(
        "ge_api.routers.observability.resolve_trial_artifacts", no_artifacts
    )
    second = await client.get(url, headers=as_user(RUNNER))
    assert second.status_code == 200, second.text
    assert second.json() == first.json()


async def test_round_snapshot_filters_stale_and_purged_projections(
    client, session, users, tmp_path
):
    """Batched cache hits enforce the same revision and purge checks as trial reads."""
    from uuid import uuid4

    from ge_api.db.tables import CompletedRound

    dataset, _ = await _benchmark(session, count=1)
    task = await _task(session, name="round-cache", visibility=TaskVisibility.BENCHMARK)
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    round_id = uuid4()
    session.add(
        CompletedRound(
            round_id=round_id,
            dataset_id=dataset,
            config_digest="cached",
            round_pool="community",
            round_number=1,
            member_trial_ids=[trial.trial_id],
            membership_digest="sha256:" + "a" * 64,
            completed_at=datetime.now(UTC),
        )
    )
    projection = {"trace_status": "available", "trace_steps": []}
    cached = TrialMetricProjection(
        trial_id=trial.trial_id,
        source_revision=source_revision(trial, job),
        extractor_version=EXTRACTOR_VERSION,
        document=projection,
    )
    session.add(cached)
    await session.flush()
    url = f"/observability/round/{round_id}"
    response = await client.get(url, headers=as_user(STRANGER))
    assert response.status_code == 200, response.text
    assert response.json()["projections"] == {str(trial.trial_id): projection}
    trial.harbor_payload = {"updated": True}
    await session.flush()
    assert (await client.get(url, headers=as_user(STRANGER))).json()[
        "projections"
    ] == {}
    cached.source_revision = source_revision(trial, job)
    job.purged_at = datetime.now(UTC)
    await session.flush()
    assert (await client.get(url, headers=as_user("dev-admin"))).json()[
        "projections"
    ] == {}
