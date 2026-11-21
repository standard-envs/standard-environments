"""Comparison reads authorize every cache hit and avoid retained I/O once warm."""

import logging
import shutil
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from httpx import Response
from run_groups_api_support import USER, _benchmark, _request
from test_trial_artifacts_api import RUNNER, STRANGER, _run, _task

from ge_api.db.tables import JobSubmission, TrialMetricProjection
from ge_api.services.trace_metrics import EXTRACTOR_VERSION, source_revision
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility


def _assert_private_cache_boundary(response: Response) -> None:
    """Authorized bodies and refusals must not be reused for another principal."""
    assert response.headers["cache-control"] == "private, no-store"
    assert "x-dev-user" in {
        item.strip().casefold() for item in response.headers["vary"].split(",")
    }


# Python recognizes each test's first body string below as its docstring.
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
    _assert_private_cache_boundary(result)
    _assert_private_cache_boundary(refused)


async def test_indexed_snapshot_keeps_jobs_and_tasks_after_first_lineage_page(
    client, session, users
):
    """All 208 persisted attempts survive the snapshot's 200-row lineage page."""
    dataset, tasks = await _benchmark(session, count=26)
    request = _request(dataset, tasks, key="metrics-paginated")
    request["run"]["n_attempts"] = 8
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    group = response.json()

    result = await client.get(
        f"/observability/run_group/{group['group_id']}", headers=as_user(USER)
    )
    assert result.status_code == 200, result.text
    data = result.json()
    assert len(data["lineage"]) == 208
    assert set(data["jobs"]) == {child["job_id"] for child in group["children"]}
    assert set(data["tasks"]) == {str(task.task_id) for task in tasks}
    last_task = tasks[-1]
    last_child = group["children"][-1]
    assert len(data["lineage"][200:]) == 8
    assert all(
        row["task_id"] == str(last_task.task_id)
        and row["job_id"] == last_child["job_id"]
        for row in data["lineage"][200:]
    )
    assert data["tasks"][str(last_task.task_id)] == {
        "org": last_task.org,
        "name": last_task.name,
        "digest": last_task.digest,
    }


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
        "ge_api.services.trace_metrics.resolve_trial_artifacts", no_artifacts
    )
    url = f"/observability/trials/{trial.trial_id}/trace-metrics"
    response = await client.get(url, headers=as_user(RUNNER))
    assert response.status_code == 200, response.text
    assert response.json()["projection"] == projection
    refused = await client.get(url, headers=as_user(STRANGER))
    assert refused.status_code == 404
    _assert_private_cache_boundary(response)
    _assert_private_cache_boundary(refused)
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

    monkeypatch.setattr("ge_api.services.trace_metrics.resolve_trial_artifacts", absent)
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


async def test_trial_set_snapshot_observes_listed_trials_and_refuses_hidden_ones(
    client, session, users, tmp_path
):
    """A leaderboard row's evidence is read as one set under the round rule."""
    from uuid import uuid4

    task = await _task(session, name="set-metrics", visibility=TaskVisibility.BENCHMARK)
    first = await _run(session, tmp_path, task=task)
    second = await _run(session, tmp_path, task=task)
    ids = [str(first.trial_id), str(second.trial_id)]
    response = await client.post(
        "/observability/trials",
        json={"trial_ids": [*ids, ids[0]]},
        headers=as_user(STRANGER),
    )
    assert response.status_code == 200, response.text
    _assert_private_cache_boundary(response)
    assert set(response.json()["trials"]) == set(ids)
    assert response.json()["group"] is None
    unknown = await client.post(
        "/observability/trials",
        json={"trial_ids": [ids[0], str(uuid4())]},
        headers=as_user(STRANGER),
    )
    assert unknown.status_code == 404
    empty = await client.post(
        "/observability/trials", json={"trial_ids": []}, headers=as_user(STRANGER)
    )
    assert empty.status_code == 422
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    hidden = await client.post(
        "/observability/trials", json={"trial_ids": ids}, headers=as_user(STRANGER)
    )
    assert hidden.status_code == 404
    owner = await client.post(
        "/observability/trials", json={"trial_ids": ids}, headers=as_user(RUNNER)
    )
    assert owner.status_code == 200, owner.text


async def test_trial_set_over_the_entry_limit_is_refused_before_any_query(
    client, session, users, monkeypatch
):
    """A posted set larger than the snapshot's entry limit never reaches SQL."""
    from uuid import uuid4

    from ge_api.services import observability

    monkeypatch.setattr(observability, "MAX_SNAPSHOT_ENTRIES", 1)
    queried = AsyncMock(side_effect=AssertionError("oversized set reached SQL"))
    monkeypatch.setattr(observability, "_member_snapshot_sources", queried)
    response = await client.post(
        "/observability/trials",
        json={"trial_ids": [str(uuid4()), str(uuid4())]},
        headers=as_user(STRANGER),
    )
    assert response.status_code == 413


async def test_trial_set_counts_repeated_ids_against_the_entry_limit(
    client, users, monkeypatch
):
    """One id repeated past the limit is refused, not collapsed and admitted."""
    from uuid import uuid4

    from ge_api.services import observability

    monkeypatch.setattr(observability, "MAX_SNAPSHOT_ENTRIES", 2)
    response = await client.post(
        "/observability/trials",
        json={"trial_ids": [str(uuid4())] * 3},
        headers=as_user(STRANGER),
    )
    assert response.status_code == 413


async def test_trial_set_snapshot_refuses_an_oversized_set(
    client, session, users, tmp_path, monkeypatch
):
    """A pooled row larger than the snapshot limit is refused whole, never truncated."""
    from ge_api.services import observability

    task = await _task(session, name="set-limit", visibility=TaskVisibility.BENCHMARK)
    trial = await _run(session, tmp_path, task=task)
    monkeypatch.setattr(observability, "MAX_SNAPSHOT_BYTES", 16)
    response = await client.post(
        "/observability/trials",
        json={"trial_ids": [str(trial.trial_id)]},
        headers=as_user(STRANGER),
    )
    assert response.status_code == 413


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
        "ge_api.services.trace_metrics.resolve_trial_artifacts", no_artifacts
    )
    second = await client.get(url, headers=as_user(RUNNER))
    assert second.status_code == 200, second.text
    assert second.json() == first.json()


async def test_backfill_requeues_a_trial_whose_saved_source_changed(
    session, users, tmp_path, monkeypatch
):
    """A projection saved for an older source revision is missing, as reads treat it."""
    from ge_api.services.trace_metrics import (
        save_trial_metrics,
        trials_missing_metrics,
    )

    task = await _task(
        session, name="changed-source", visibility=TaskVisibility.BENCHMARK
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    await session.flush()
    monkeypatch.setattr(session, "close", AsyncMock())
    await save_trial_metrics(session, trial.trial_id)
    assert trial.trial_id not in await trials_missing_metrics(session)
    # A later backfill rewrites the retained Harbor result the revision covers.
    trial.harbor_payload = {**(trial.harbor_payload or {}), "verifier_details": {}}
    await session.flush()
    assert trial.trial_id in await trials_missing_metrics(session)


async def test_saved_metrics_need_no_viewer_and_reach_trial_set_snapshots(
    client, session, users, tmp_path, monkeypatch
):
    """Metrics saved at finish are what a row's snapshot and trace reads return."""
    from ge_api.services.trace_metrics import (
        save_trial_metrics,
        trials_missing_metrics,
    )

    task = await _task(
        session, name="saved-metrics", visibility=TaskVisibility.BENCHMARK
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    trial_id = trial.trial_id
    await session.flush()
    # The worker's own session holds committed rows; a request's session close is a
    # no-op here for the same reason, so the suite's savepoint must not roll back.
    monkeypatch.setattr(session, "close", AsyncMock())
    assert trial_id in await trials_missing_metrics(session)
    saved = await save_trial_metrics(session, trial_id)
    assert saved is not None and saved["state"] == "available"
    assert trial_id not in await trials_missing_metrics(session)
    assert await session.get(TrialMetricProjection, trial_id) is not None

    async def no_artifacts(*args, **kwargs):
        """Viewers read the saved projection, never the trace tree."""
        raise AssertionError("read touched artifacts after metrics were saved")

    monkeypatch.setattr(
        "ge_api.services.trace_metrics.resolve_trial_artifacts", no_artifacts
    )
    snapshot = await client.post(
        "/observability/trials",
        json={"trial_ids": [str(trial_id)]},
        headers=as_user(STRANGER),
    )
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["projections"][str(trial_id)]["trace_status"] == "available"
    read = await client.get(
        f"/observability/trials/{trial_id}/trace-metrics", headers=as_user(STRANGER)
    )
    assert read.status_code == 200, read.text
    assert read.json()["state"] == "available"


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
    from ge_api.db.tables.gateway_routes import JobGatewayRoute

    session.add(
        JobGatewayRoute(
            job_id=job.job_id,
            gateway_id="https://gateway.test",
            key_alias=f"metrics-{job.job_id}",
            model="model",
            secret_ref="secret:test",
            model_quantization="q4",
            model_load_cache_type_kv="q8",
        )
    )
    trial.harbor_payload = {
        "secret_extra": "never expose",
        "agent_execution": {"started_at": "2026-10-12T00:00:00Z"},
        "step_results": [
            {
                "step_name": "review",
                "secret_extra": "never expose",
                "agent_result": {"cost_usd": 1},
            }
        ],
    }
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
    public_job = response.json()["jobs"][str(job.job_id)]
    assert public_job["model_quantization"] == "q4"
    assert public_job["model_load_settings"] == {"cache_type_kv": "q8"}
    payload = response.json()["trials"][str(trial.trial_id)]["harbor_payload"]
    assert payload == {}
    owner = await client.get(url, headers=as_user(RUNNER))
    assert owner.json()["jobs"][str(job.job_id)]["model_quantization"] == "q4"
    assert owner.json()["jobs"][str(job.job_id)]["model_load_settings"]
    owner_payload = owner.json()["trials"][str(trial.trial_id)]["harbor_payload"]
    assert set(owner_payload) == {"agent_execution", "step_results"}
    assert set(owner_payload["step_results"][0]) == {"step_name", "agent_result"}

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
    purged = (await client.get(url, headers=as_user("dev-admin"))).json()
    assert purged["trials"][str(trial.trial_id)]["harbor_payload"] == {}


async def test_incomplete_and_unfinished_reads_are_not_cached(
    client, session, users, tmp_path, monkeypatch
):
    """Only complete projections from finished trials can become warm cache hits."""
    from ge_api.services import trace_metrics

    task = await _task(session, name="no-cache", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_id = trial.trial_id
    url = f"/observability/trials/{trial_id}/trace-metrics"
    for finished, status in [(None, "available"), (datetime.now(UTC), "unavailable")]:
        trial.finished_at = finished
        await session.flush()

        async def extract(*args, status=status):
            """Return the coverage state under test without retained I/O."""
            return trace_metrics.MetricsExtraction(
                {"trace_status": status, "trace_steps": []}
            )

        monkeypatch.setattr(trace_metrics, "extract_async", extract)
        response = await client.get(url, headers=as_user(RUNNER))
        assert response.status_code == 200, response.text
        assert response.json()["projection"]["trace_status"] == status
        assert await session.get(TrialMetricProjection, trial_id) is None


async def test_source_change_or_purge_during_extraction_is_not_cached(
    client, session, users, tmp_path, monkeypatch
):
    """Post-read authorization and revision guards reject obsolete metrics."""
    from ge_api.services import trace_metrics

    task = await _task(session, name="changed-cache", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    trial_id, job_id = trial.trial_id, trial.job_id
    await session.flush()
    for purge in [False, True]:

        async def extract(*args, purge=purge):
            """Change retained source identity while the request is reading it."""
            if purge:
                job = await session.get(JobSubmission, job_id)
                job.purged_at = datetime.now(UTC)
            else:
                trial.harbor_payload = {"changed": True}
            await session.flush()
            return trace_metrics.MetricsExtraction(
                {"trace_status": "available", "trace_steps": []}
            )

        monkeypatch.setattr(trace_metrics, "extract_async", extract)
        response = await client.get(
            f"/observability/trials/{trial_id}/trace-metrics", headers=as_user(RUNNER)
        )
        assert response.status_code == (404 if purge else 200), response.text
        if not purge:
            assert response.json()["state"] == "pending"
        assert await session.get(TrialMetricProjection, trial_id) is None


def test_job_projection_groups_trials_in_one_pass():
    """Job membership keeps trial order without rescanning trials for every job."""
    from uuid import uuid4

    from ge_api.db.tables import Trial
    from ge_api.services.observability import _project_jobs
    from ge_core.ports.identity import Principal, Role

    class CountedTrials(list):
        """Count visited members to detect quadratic job projection work."""

        visits = 0

        def __iter__(self):
            """Record each trial consumed by the projection."""
            for trial in super().__iter__():
                self.visits += 1
                yield trial

    jobs = [
        JobSubmission(job_id=uuid4(), submitted_by=RUNNER, status="completed")
        for _ in range(3)
    ]
    first, second, third, orphan = [uuid4() for _ in range(4)]
    trials = CountedTrials(
        [
            Trial(trial_id=first, job_id=jobs[0].job_id),
            Trial(trial_id=second, job_id=jobs[1].job_id),
            Trial(trial_id=third, job_id=jobs[0].job_id),
            Trial(trial_id=orphan, job_id=None),
        ]
    )
    result = _project_jobs(
        {job.job_id: job for job in jobs},
        trials,
        {},
        {},
        Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
        {},
    )
    assert [result[str(job.job_id)]["trial_ids"] for job in jobs] == [
        [str(first), str(third)],
        [str(second)],
        [],
    ]
    assert trials.visits == len(trials)


@pytest.mark.parametrize("changed_field", ["artifacts_digest", "output_dir"])
async def test_artifact_identity_change_invalidates_snapshot_and_trace_cache(
    client, session, users, tmp_path, monkeypatch, changed_field
):
    """Both reads reject a previously warm projection when retained artifacts move."""
    from uuid import uuid4

    from ge_api.db.tables import CompletedRound

    dataset, _ = await _benchmark(session, count=1)
    task = await _task(session, name="moved-cache", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    round_id = uuid4()
    session.add(
        CompletedRound(
            round_id=round_id,
            dataset_id=dataset,
            config_digest="moved-cache",
            round_pool="community",
            round_number=1,
            member_trial_ids=[trial.trial_id],
            membership_digest="sha256:" + "a" * 64,
            completed_at=datetime.now(UTC),
        )
    )
    projection = {"trace_status": "available", "trace_steps": []}
    session.add(
        TrialMetricProjection(
            trial_id=trial.trial_id,
            source_revision=source_revision(trial, job),
            extractor_version=EXTRACTOR_VERSION,
            document=projection,
        )
    )
    await session.flush()
    snapshot_url = f"/observability/round/{round_id}"
    trace_url = f"/observability/trials/{trial.trial_id}/trace-metrics"
    warm_snapshot = await client.get(snapshot_url, headers=as_user(RUNNER))
    assert warm_snapshot.status_code == 200, warm_snapshot.text
    assert warm_snapshot.json()["projections"] == {str(trial.trial_id): projection}
    warm_trace = await client.get(trace_url, headers=as_user(RUNNER))
    assert warm_trace.status_code == 200, warm_trace.text
    assert warm_trace.json()["projection"] == projection

    if changed_field == "artifacts_digest":
        trial.artifacts_digest = "sha256:" + "b" * 64
    else:
        job.output_dir = str(tmp_path / "replacement-output")
    await session.flush()
    reads = []

    async def absent(*args, **kwargs):
        """Record that the endpoint tries the new artifact location."""
        reads.append(True)
        return None

    monkeypatch.setattr("ge_api.services.trace_metrics.resolve_trial_artifacts", absent)
    snapshot = await client.get(snapshot_url, headers=as_user(RUNNER))
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["projections"] == {}
    trace = await client.get(trace_url, headers=as_user(RUNNER))
    assert trace.status_code == 200, trace.text
    assert trace.json()["state"] == "unavailable"
    assert "projection" not in trace.json()
    assert reads == [True]


async def test_stored_only_selects_an_older_extractor_but_not_a_trial_without_a_row(
    session, users, tmp_path, monkeypatch
):
    """The worker's start-up refresh re-reads stale saved traces only: a trial whose
    trace never saved is left to cold reads, so it is not re-read on every start."""
    from ge_api.services.trace_metrics import (
        save_trial_metrics,
        trials_missing_metrics,
    )

    task = await _task(session, name="stored-only", visibility=TaskVisibility.BENCHMARK)
    saved = await _run(session, tmp_path, task=task)
    never = await _run(session, tmp_path, task=task)
    saved.finished_at = never.finished_at = datetime.now(UTC)
    await session.flush()
    monkeypatch.setattr(session, "close", AsyncMock())
    await save_trial_metrics(session, saved.trial_id)
    await session.execute(
        sa.update(TrialMetricProjection)
        .where(TrialMetricProjection.trial_id == saved.trial_id)
        # Version 6 counted no MCP calls inside Codex code mode, so its rows must be
        # re-read.
        .values(extractor_version=6)
    )
    stale = await trials_missing_metrics(session, stored_only=True)
    assert saved.trial_id in stale and never.trial_id not in stale
    assert never.trial_id in await trials_missing_metrics(session)


# Review note: Git rule 3 budgets the PR diff. These scenarios sit beside
# the existing startup and cold-read tests for the same trace cache.
async def _stale_trace_without_local_output(session, tmp_path, artifacts_digest=None):
    """Seed an old projection for a run whose output lives on another host."""
    task = await _task(
        session, name="absent-trace", visibility=TaskVisibility.BENCHMARK
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    trial.artifacts_digest = artifacts_digest
    job = await session.get(JobSubmission, trial.job_id)
    local_output = Path(job.output_dir)
    job.output_dir = str(tmp_path / "other-host" / "runs" / str(job.job_id))
    revision = source_revision(trial, job)
    saved = TrialMetricProjection(
        trial_id=trial.trial_id,
        source_revision=revision,
        extractor_version=EXTRACTOR_VERSION - 1,
        document={
            "trace_status": "available",
            "trace_steps": [],
            "metrics": {},
            "tools": {},
        },
    )
    session.add(saved)
    await session.flush()
    return trial, job, saved, local_output


@pytest.mark.parametrize("artifacts_digest", [None, "sha256:" + "a" * 64])
async def test_start_pass_marks_a_stale_trace_whose_output_is_absent(
    session, users, tmp_path, monkeypatch, artifacts_digest
):
    """Each revision and version gets one start read and no job-row lock to mark."""
    from test_score_projection import _sessions

    from ge_api.services import trace_metrics
    from ge_api.services.trace_metrics_refresh import refresh_stale_metrics

    trial, job, saved, _ = await _stale_trace_without_local_output(
        session, tmp_path, artifacts_digest
    )
    load = AsyncMock(wraps=trace_metrics.finished_trial)
    monkeypatch.setattr(trace_metrics, "finished_trial", load)
    sessions = _sessions(session)
    first = await refresh_stale_metrics(
        sessions, storage=None, lane_output_storage=None
    )
    second = await refresh_stale_metrics(
        sessions, storage=None, lane_output_storage=None
    )
    assert first == {"unavailable": 1}
    assert second == {}
    await session.refresh(saved)
    assert saved.source_revision == source_revision(trial, job)
    assert saved.extractor_version == EXTRACTOR_VERSION
    assert saved.document == {"state": "unavailable", "reason": "files_not_on_host"}

    trial.finished_at = datetime.now(UTC)
    await session.flush()
    assert await refresh_stale_metrics(
        sessions, storage=None, lane_output_storage=None
    ) == {"unavailable": 1}
    await session.refresh(saved)
    assert saved.source_revision == source_revision(trial, job)
    assert (
        await refresh_stale_metrics(sessions, storage=None, lane_output_storage=None)
        == {}
    )

    monkeypatch.setattr(trace_metrics, "EXTRACTOR_VERSION", EXTRACTOR_VERSION + 1)
    assert await refresh_stale_metrics(
        sessions, storage=None, lane_output_storage=None
    ) == {"unavailable": 1}
    await session.refresh(saved)
    assert saved.extractor_version == EXTRACTOR_VERSION + 1
    assert (
        await refresh_stale_metrics(sessions, storage=None, lane_output_storage=None)
        == {}
    )
    assert not any(call.kwargs.get("lock") for call in load.await_args_list)


async def test_cold_read_marks_absence_and_recovers_when_output_returns(
    client, session, users, tmp_path
):
    """A viewer read can mark a stale row and replace the mark with real metrics."""
    trial, job, saved, local_output = await _stale_trace_without_local_output(
        session, tmp_path
    )
    url = f"/observability/trials/{trial.trial_id}/trace-metrics"
    missing = await client.get(url, headers=as_user(RUNNER))
    assert missing.status_code == 200
    assert missing.json()["state"] == "unavailable"
    await session.refresh(saved)
    assert saved.extractor_version == EXTRACTOR_VERSION
    assert saved.document["reason"] == "files_not_on_host"

    restored = Path(job.output_dir)
    restored.parent.mkdir(parents=True)
    shutil.move(local_output, restored)
    response = await client.get(url, headers=as_user(RUNNER))
    assert response.status_code == 200
    assert response.json()["state"] == "available"
    await session.refresh(saved)
    assert saved.document["trace_status"] == "available"


async def test_start_pass_recovers_a_marked_trial_after_its_output_is_shipped(
    session, users, tmp_path
):
    """Recording a Docker phase tree makes its marked trace eligible again."""
    from test_score_projection import _sessions

    from ge_api.db.tables import JobProviderPhase
    from ge_api.services.trace_metrics import trials_missing_metrics
    from ge_api.services.trace_metrics_refresh import refresh_stale_metrics
    from ge_core.adapters.local_storage import LocalFileStorage

    trial, job, saved, local_output = await _stale_trace_without_local_output(
        session, tmp_path
    )
    sessions = _sessions(session)
    await refresh_stale_metrics(sessions, storage=None, lane_output_storage=None)
    await session.refresh(saved)
    assert saved.document["reason"] == "files_not_on_host"
    revision = source_revision(trial, job)
    assert trial.trial_id not in await trials_missing_metrics(session)

    bucket = LocalFileStorage(tmp_path / "lane-bucket")
    stored = await bucket.put_dir_layered(local_output.parent.parent)
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase="grader",
            provider="docker",
            external_job_name=str(job.job_id),
            output_digest=stored.digest,
        )
    )
    await session.flush()
    assert source_revision(trial, job) == revision
    assert trial.trial_id in await trials_missing_metrics(session)

    async def open_lane(job, phase: str):
        """Open the shipped tree from the test lane bucket."""
        return bucket

    assert await refresh_stale_metrics(
        sessions, storage=None, lane_output_storage=open_lane
    ) == {"available": 1}
    await session.refresh(saved)
    assert saved.document["trace_status"] == "available"
    assert trial.trial_id not in await trials_missing_metrics(session)


async def test_absence_mark_refreshes_board_trace_metrics(
    isolated_engine, tmp_path, monkeypatch
):
    """The marker's commit clears stale trace measurements and keeps the verdict."""
    from committed_seed_support import committed_seed

    from ge_api.db.tables import Trial, TrialMetricValue, TrialOutcome
    from ge_api.services import trace_metrics
    from ge_api.services.trace_metrics_refresh import refresh_stale_metrics

    sessions, _, job_id, trial_id = await committed_seed(isolated_engine)
    async with sessions() as session:
        job = await session.get(JobSubmission, job_id)
        trial = await session.get(Trial, trial_id)
        job.output_dir = str(tmp_path / "missing-output")
        await session.flush()
        await trace_metrics.store_metrics(
            session,
            trial_id,
            source_revision(trial, job),
            {
                "trace_status": "available",
                "metrics": {"reasoning_tokens": trace_metrics.measurement(17)},
            },
        )
        await session.commit()

    metric = sa.select(TrialMetricValue.value).where(
        TrialMetricValue.trial_id == trial_id,
        TrialMetricValue.metric_key == "reasoning_tokens",
    )
    verdict = sa.select(
        TrialOutcome.score_reward, TrialOutcome.eligible, TrialOutcome.solved
    ).where(TrialOutcome.trial_id == trial_id)
    async with sessions() as session:
        assert await session.scalar(metric) == 17
        prior_verdict = (await session.execute(verdict)).one()
        assert prior_verdict.score_reward == 0.25

    monkeypatch.setattr(trace_metrics, "EXTRACTOR_VERSION", EXTRACTOR_VERSION + 1)
    assert await refresh_stale_metrics(
        sessions, storage=None, lane_output_storage=None
    ) == {"unavailable": 1}
    async with sessions() as session:
        assert await session.scalar(metric) is None
        assert (await session.execute(verdict)).one() == prior_verdict


async def test_absence_mark_preserves_metrics_saved_during_the_read(
    session, users, tmp_path, monkeypatch
):
    """Another writer's current projection wins against the older missing read."""
    from test_score_projection import _sessions

    from ge_api.services import trace_metrics
    from ge_api.services.trace_metrics_refresh import refresh_stale_metrics

    trial, job, saved, _ = await _stale_trace_without_local_output(session, tmp_path)
    projection = saved.document.copy()
    revision = source_revision(trial, job)
    extract_async = trace_metrics.extract_async

    async def extract(*args):
        """Publish a current projection after the reader picked up the old one."""
        result = await extract_async(*args)
        await trace_metrics.store_metrics(session, trial.trial_id, revision, projection)
        return result

    monkeypatch.setattr(trace_metrics, "extract_async", extract)
    await refresh_stale_metrics(
        _sessions(session), storage=None, lane_output_storage=None
    )
    await session.refresh(saved)
    assert saved.extractor_version == EXTRACTOR_VERSION
    assert saved.document == projection


@pytest.mark.parametrize(
    "reference",
    ["phase", "handle", "retained-original", "snapshot-cas", "snapshot-path"],
)
async def test_missing_local_trace_retries_when_a_stored_source_is_named(
    session, users, tmp_path, reference
):
    """A local fallback cannot mark a source inaccessible through its store."""
    from test_score_projection import _sessions

    from ge_api.db.tables import JobProviderPhase
    from ge_api.services.trace_metrics_refresh import refresh_stale_metrics
    from ge_core.adapters.local_storage import LocalFileStorage

    trial, job, saved, _ = await _stale_trace_without_local_output(session, tmp_path)
    digest = "sha256:" + "b" * 64
    store = None
    if reference == "phase":
        session.add(
            JobProviderPhase(
                job_id=job.job_id,
                phase="grader",
                provider="gcpbatch",
                external_job_name="ge-grader",
                output_digest=digest,
            )
        )
    elif reference == "handle":
        job.external_ref = f'{{"grader":{{"output_digest":"{digest}"}}}}'
    elif reference == "retained-original":
        job.harbor_job_config = {
            "_cli_evidence_projection": {
                "policy": "numeric-grading-v1",
                "private_snapshot_digest": digest,
            }
        }
    else:
        store = LocalFileStorage(tmp_path / "empty-snapshot-store")
        job.output_dir = (
            f"cas:{digest}"
            if reference == "snapshot-cas"
            else str(tmp_path / "other-host" / digest.replace(":", "-"))
        )
    saved.source_revision = source_revision(trial, job)
    await session.flush()
    for _ in range(2):
        outcome = await refresh_stale_metrics(
            _sessions(session), storage=store, lane_output_storage=None
        )
        assert outcome == {"unavailable": 1}
    await session.refresh(saved)
    assert saved.source_revision == source_revision(trial, job)
    assert saved.extractor_version == EXTRACTOR_VERSION - 1


@pytest.mark.parametrize("tree", ["stored", "local", "none"])
async def test_the_start_pass_names_a_saved_trace_it_cannot_re_read(
    session, users, tmp_path, monkeypatch, caplog, tree
):
    """A saved trace whose source moved and no longer reads is named with its run and
    the tree the pass read, so a count that repeats at every start can be traced."""
    from test_score_projection import _sessions

    from ge_api.db.tables import JobProviderPhase
    from ge_api.services.trace_metrics import save_trial_metrics
    from ge_api.services.trace_metrics_refresh import refresh_stale_metrics
    from ge_core.adapters.local_storage import LocalFileStorage

    task = await _task(
        session, name=f"unread-{tree}", visibility=TaskVisibility.BENCHMARK
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    await session.flush()
    monkeypatch.setattr(session, "close", AsyncMock())
    await save_trial_metrics(session, trial.trial_id)
    job = await session.get(JobSubmission, trial.job_id)
    local_output = Path(job.output_dir)
    lane_bucket = LocalFileStorage(tmp_path / "lane-bucket")

    class Unreachable(LocalFileStorage):
        """A store whose reads fail as they do while it cannot be reached."""

        async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
            """Fail the read of a snapshot's file list."""
            raise ConnectionError("store unreachable")

    store = None
    if tree == "none":
        # A CLI import: its files are one snapshot in the store, which is down.
        job.output_dir = f"/other-host/cli-cache/sha256-{'0' * 64}"
        store = Unreachable(tmp_path / "store")
    else:
        # A Batch run: its files were never on this host. Either way the row moved
        # off the revision the trace was saved at.
        job.environment = "gcpbatch"
        job.output_dir = str(tmp_path / "never-on-this-host" / "grader" / "jobs" / "x")
    if tree == "stored":
        # The shipped tree holds the trial, with no trace in it.
        shutil.rmtree(local_output / trial.trial_name / "agent")
        shipped = await lane_bucket.put_dir_layered(local_output.parent.parent)
        session.add(
            JobProviderPhase(
                job_id=job.job_id,
                phase="grader",
                provider="gcpbatch",
                external_job_name="ge-grader",
                output_digest=shipped.digest,
            )
        )
    await session.flush()
    shutil.rmtree(local_output.parent.parent)
    if tree == "local":
        # The local job directory is present, with no usable trace in it.
        Path(job.output_dir).mkdir(parents=True)

    async def lane_output_storage(job, phase: str):
        """The job's lane bucket."""
        return lane_bucket

    with caplog.at_level(logging.INFO, logger="ge_api.services.trace_metrics_refresh"):
        outcomes = await refresh_stale_metrics(
            _sessions(session), storage=store, lane_output_storage=lane_output_storage
        )

    assert outcomes == {"unavailable": 1}
    assert (
        f"trace metrics refresh unsaved trial={trial.trial_id} run={job.job_id} "
        f"tree={tree}"
    ) in caplog.text


async def test_the_start_pass_names_a_saved_trace_whose_re_read_is_partial(
    session, users, tmp_path, monkeypatch, caplog
):
    """A re-read that finds only part of the trace stores nothing either, though it
    counts as available, so the pass names it the same way."""
    from test_score_projection import _sessions

    from ge_api.services.trace_metrics import save_trial_metrics
    from ge_api.services.trace_metrics_refresh import refresh_stale_metrics

    task = await _task(session, name="unread-part", visibility=TaskVisibility.BENCHMARK)
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    await session.flush()
    monkeypatch.setattr(session, "close", AsyncMock())
    await save_trial_metrics(session, trial.trial_id)
    saved = await session.get(TrialMetricProjection, trial.trial_id)
    saved_revision = saved.source_revision
    job = await session.get(JobSubmission, trial.job_id)
    # A regrade moved the row, and the run's files now hold one trajectory of two.
    trial.finished_at = datetime.now(UTC)
    trajectory = Path(job.output_dir) / trial.trial_name / "agent" / "trajectory.json"
    trajectory.write_text(
        '{"schema_version":"ATIF-v1.7","agent":{"name":"antigravity-cli"},"steps":[],'
        '"extra":{"_ge_retained_metrics":'
        '{"total_trajectories":2,"observed_trajectories":1}}}'
    )
    await session.flush()

    with caplog.at_level(logging.INFO, logger="ge_api.services.trace_metrics_refresh"):
        outcomes = await refresh_stale_metrics(
            _sessions(session), storage=None, lane_output_storage=None
        )

    assert outcomes == {"available": 1}
    await session.refresh(saved)
    assert saved.source_revision == saved_revision
    assert (
        f"trace metrics refresh unsaved trial={trial.trial_id} run={job.job_id} "
        "tree=local"
    ) in caplog.text


async def test_the_start_pass_names_a_saved_trace_regraded_during_its_re_read(
    session, users, tmp_path, monkeypatch, caplog
):
    """A regrade that lands while the pass reads the trace leaves it unsaved and
    counted as pending, so the pass names it the same way."""
    from test_score_projection import _sessions

    from ge_api.services import trace_metrics
    from ge_api.services.trace_metrics_refresh import refresh_stale_metrics

    task = await _task(session, name="moved-read", visibility=TaskVisibility.BENCHMARK)
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    await session.flush()
    monkeypatch.setattr(session, "close", AsyncMock())
    await trace_metrics.save_trial_metrics(session, trial.trial_id)
    saved = await session.get(TrialMetricProjection, trial.trial_id)
    saved_revision = saved.source_revision
    job = await session.get(JobSubmission, trial.job_id)
    # One regrade moved the row before the start, and a second lands mid-read.
    trial.finished_at = datetime.now(UTC)
    await session.flush()
    extract_async = trace_metrics.extract_async

    async def extract(*args):
        """Read the real trace, then move the trial's revision as a regrade would."""
        extracted = await extract_async(*args)
        trial.harbor_payload = {"changed": True}
        await session.flush()
        return extracted

    monkeypatch.setattr(trace_metrics, "extract_async", extract)

    with caplog.at_level(logging.INFO, logger="ge_api.services.trace_metrics_refresh"):
        outcomes = await refresh_stale_metrics(
            _sessions(session), storage=None, lane_output_storage=None
        )

    assert outcomes == {"pending": 1}
    await session.refresh(saved)
    assert saved.source_revision == saved_revision
    assert (
        f"trace metrics refresh unsaved trial={trial.trial_id} run={job.job_id} "
        "tree=local"
    ) in caplog.text


async def test_snapshot_jobs_carry_failure_class_and_regrade_lineage(
    client, session, users, tmp_path
):
    """The export splits system failures from the agent's and groups a regrade with
    the review it re-judged; both need the job's failure kind and regrade root."""
    task = await _task(
        session, name="export-lineage", visibility=TaskVisibility.BENCHMARK
    )
    original = await _run(session, tmp_path, task=task)
    regrade = await _run(session, tmp_path, task=task)
    original_job = await session.get(JobSubmission, original.job_id)
    original_job.failure_reason = "capacity_unavailable"
    original_job.failure_stage = "agent"
    regrade_job = await session.get(JobSubmission, regrade.job_id)
    regrade_job.retry_of_trial_id = original.trial_id
    regrade_job.source_agent_job_id = original.job_id
    regrade_job.failure_reason = "model_failure"
    await session.flush()

    response = await client.post(
        "/observability/trials",
        json={"trial_ids": [str(original.trial_id), str(regrade.trial_id)]},
        headers=as_user(RUNNER),
    )
    assert response.status_code == 200, response.text
    jobs = response.json()["jobs"]
    first, second = jobs[str(original.job_id)], jobs[str(regrade.job_id)]
    assert first["failure_kind"] == "capacity_unavailable"
    assert first["failure_class"] == "system"
    assert first["graded_trial_of"] is None and first["retry_of_trial_id"] is None
    assert (second["failure_kind"], second["failure_class"]) == (
        "model_failure",
        "agent",
    )
    assert second["retry_of_trial_id"] == str(original.trial_id)
    assert second["source_agent_job_id"] == str(original.job_id)
    assert second["graded_trial_of"] == str(original.trial_id)


async def test_snapshot_does_not_mark_an_upserted_replacement_trial_as_a_regrade(
    client, session, users, tmp_path
):
    """A grading replacement that rewrote the original trial row in place holds the
    slot's only record, so it is not a second grading the statistics should skip."""
    task = await _task(
        session, name="upsert-lineage", visibility=TaskVisibility.BENCHMARK
    )
    agent = await _run(session, tmp_path, task=task)
    replaced = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, replaced.job_id)
    job.retry_of_trial_id = replaced.trial_id
    job.source_agent_job_id = agent.job_id
    await session.flush()

    response = await client.post(
        "/observability/trials",
        json={"trial_ids": [str(replaced.trial_id)]},
        headers=as_user(RUNNER),
    )
    assert response.status_code == 200, response.text
    read = response.json()["jobs"][str(replaced.job_id)]
    assert read["retry_of_trial_id"] == str(replaced.trial_id)
    assert read["graded_trial_of"] is None
