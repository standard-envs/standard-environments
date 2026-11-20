"""TrialDetail.n_reasoning_tokens reads TrialMetricProjection behind existing trial
access checks without altering redacted trajectories or list schemas."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Job, JobSubmission, Task, Trial, TrialMetricProjection
from ge_api.services.trace_metrics import EXTRACTOR_VERSION, source_revision
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.runner import RunStatus
from ge_core.scrubber import scrub

RUNNER = "dev-contributor"
STRANGER = "dev-reviewer"


def _digest(seed: str) -> str:
    """Deterministic content digest for test tasks."""
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


async def _seed_trial(
    session: AsyncSession,
    tmp_path: Path,
    *,
    name: str,
    visibility: TaskVisibility,
    reasoning_metric: dict | None = None,
    stale_revision: bool = False,
    extractor_version: int = EXTRACTOR_VERSION,
    with_projection: bool = True,
) -> tuple[Trial, JobSubmission, bytes]:
    """Create a task, succeeded job, retained ATIF trajectory, and optional
    TrialMetricProjection."""
    task = Task(
        org="acme",
        name=name,
        version=1,
        digest=_digest(name),
        contributor_id=RUNNER,
        title=name.title(),
        domain="office",
        difficulty="medium",
        state=ReviewState.DRAFT,
        provenance=(
            TaskProvenance.BENCHMARK_REFERENCE
            if visibility is TaskVisibility.BENCHMARK
            else TaskProvenance.CONTRIBUTED
        ),
    )
    task.visibility = visibility
    session.add(task)
    await session.flush()

    job_id = uuid4()
    trial_name = f"{name}__attempt1"
    job_dir = tmp_path / str(job_id) / "jobs" / str(job_id)
    agent_dir = job_dir / trial_name / "agent"
    agent_dir.mkdir(parents=True)
    raw_trajectory = json.dumps(
        {
            "schema_version": "ATIF-v1.7",
            "agent": {"name": "claude-code", "model_name": "claude-sonnet-5"},
            "steps": [
                {
                    "step_id": 1,
                    "source": "agent",
                    "reasoning_content": "Check workbook totals before editing.",
                    "message": "Inspecting workbook.",
                    "metrics": {
                        "prompt_tokens": 300,
                        "completion_tokens": 50,
                        "extra": {"output_tokens_details": {"thinking_tokens": 43}},
                    },
                }
            ],
        },
        indent=2,
    ).encode()
    traj_path = agent_dir / "trajectory.json"
    traj_path.write_bytes(raw_trajectory)
    traj_path.chmod(0o600)

    job = JobSubmission(
        job_id=job_id,
        status=RunStatus.SUCCEEDED,
        submitted_by=RUNNER,
        task_id=task.task_id,
        env=[],
        credentials=[],
        environment="docker",
        harbor_job_config={},
        output_dir=str(job_dir),
    )
    session.add(job)
    await session.flush()
    session.add(
        Job(
            job_id=job_id,
            n_total_trials=1,
            n_completed_trials=1,
            started_at=datetime(2026, 11, 19, 10, 0, tzinfo=UTC),
            finished_at=datetime(2026, 11, 19, 10, 5, tzinfo=UTC),
        )
    )
    await session.flush()

    trial = Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name=trial_name,
        trial_uri=f"file:///Users/operator/jobs/{trial_name}",
        task_id=task.task_id,
        task_name=f"acme/{name}",
        task_digest=task.digest,
        agent_name="claude-code",
        model_name="anthropic/claude-sonnet-5",
        model_provider="anthropic",
        n_input_tokens=300,
        n_cache_tokens=100,
        n_output_tokens=50,
        submitted_by=RUNNER,
        credential_source=CredentialSource.UNKNOWN,
        started_at=datetime(2026, 11, 19, 10, 0, tzinfo=UTC),
        finished_at=datetime(2026, 11, 19, 10, 5, tzinfo=UTC),
        harbor_payload={"trial_uri": f"file:///Users/operator/jobs/{trial_name}"},
    )
    session.add(trial)
    await session.flush()

    if with_projection:
        metrics: dict[str, object] = {
            "tool_calls": {
                "value": 0,
                "source": "primary ATIF trace",
                "covered": 1,
                "eligible": 1,
            },
            "steps": {
                "value": 1,
                "source": "primary ATIF trace",
                "covered": 1,
                "eligible": 1,
            },
        }
        if reasoning_metric is not None:
            metrics["reasoning_tokens"] = reasoning_metric
        revision = "stale-revision" if stale_revision else source_revision(trial, job)
        session.add(
            TrialMetricProjection(
                trial_id=trial.trial_id,
                source_revision=revision,
                extractor_version=extractor_version,
                document={
                    "trace_status": "available",
                    "metrics": metrics,
                    "tools": {},
                    "inner_tools": {},
                    "commands": {},
                    "shell_classes": {},
                    "step_metrics": {},
                    "skills": {},
                    "mcp_servers": {},
                    "stop_reasons": {},
                    "models": {},
                    "trace_metadata": {
                        "schema_version": "ATIF-v1.7",
                        "agent": "claude-code",
                        "version": None,
                        "model": "claude-sonnet-5",
                    },
                },
            )
        )
        await session.flush()
    return trial, job, raw_trajectory


async def test_trial_detail_returns_n_reasoning_tokens_and_keeps_redaction_identical(
    client, session: AsyncSession, users, api_app, tmp_path: Path
) -> None:
    """Owners and public readers get n_reasoning_tokens on TrialDetail only, with the
    redacted trajectory unchanged and a private trial's 404 leaking nothing."""
    public_trial, _, raw_trajectory = await _seed_trial(
        session,
        tmp_path,
        name="public-thinking",
        visibility=TaskVisibility.BENCHMARK,
        reasoning_metric={
            "value": 12480,
            "source": "ATIF step metrics extra",
            "covered": 6,
            "eligible": 6,
        },
    )
    private_trial, _, _ = await _seed_trial(
        session,
        tmp_path,
        name="private-thinking",
        visibility=TaskVisibility.PRIVATE,
        reasoning_metric={
            "value": 9999,
            "source": "ATIF step metrics extra",
            "covered": 1,
            "eligible": 1,
        },
    )
    await session.commit()

    owner_resp = await client.get(
        f"/trials/{public_trial.trial_id}", headers=as_user(RUNNER)
    )
    assert owner_resp.status_code == 200
    owner_body = owner_resp.json()
    assert owner_body["redacted"] is False
    assert owner_body["n_reasoning_tokens"] == 12480

    public_resp = await client.get(
        f"/trials/{public_trial.trial_id}", headers=as_user(STRANGER)
    )
    assert public_resp.status_code == 200
    public_body = public_resp.json()
    assert public_body["redacted"] is True
    assert public_body["trial_uri"] is None
    assert public_body["submitted_by"] is None
    assert public_body["harbor_payload"] == {}
    assert public_body["n_reasoning_tokens"] == 12480

    # Condition 1: redacted trajectory served to a public viewer is byte-identical.
    trace_resp = await client.get(
        f"/trials/{public_trial.trial_id}/artifacts/agent/trajectory.json",
        headers=as_user(STRANGER),
    )
    assert trace_resp.status_code == 200
    expected_bytes = scrub(raw_trajectory.decode()).encode()
    assert trace_resp.json()["text"].encode() == expected_bytes
    owner_download = await client.get(
        f"/trials/{public_trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )
    public_download = await client.get(
        f"/trials/{public_trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(STRANGER),
    )
    assert owner_download.status_code == 200
    assert public_download.status_code == 200
    assert public_download.content == owner_download.content
    assert public_download.content == json.dumps(json.loads(expected_bytes)).encode()

    # Condition 1: unauthorized private trial returns 404 with no reasoning count.
    denied = await client.get(
        f"/trials/{private_trial.trial_id}", headers=as_user(STRANGER)
    )
    assert denied.status_code == 404
    assert "n_reasoning_tokens" not in denied.text
    assert "9999" not in denied.text

    # OpenAPI schema exposes n_reasoning_tokens on TrialDetail only, not TrialRead.
    schemas = api_app.openapi()["components"]["schemas"]
    assert "n_reasoning_tokens" in schemas["TrialDetail"]["properties"]
    assert "n_reasoning_tokens" not in schemas["TrialRead"]["properties"]

    listed = (await client.get("/trials", headers=as_user(RUNNER))).json()["items"]
    assert all("n_reasoning_tokens" not in item for item in listed)


async def test_trial_detail_omits_n_reasoning_tokens_when_missing_stale_or_unreported(
    client, session: AsyncSession, users, tmp_path: Path
) -> None:
    """Missing, stale, outdated-extractor, unreported or partly covered projections
    leave n_reasoning_tokens None, while measured zero returns 0."""
    missing, _, _ = await _seed_trial(
        session,
        tmp_path,
        name="missing-proj",
        visibility=TaskVisibility.PRIVATE,
        with_projection=False,
    )
    stale, _, _ = await _seed_trial(
        session,
        tmp_path,
        name="stale-proj",
        visibility=TaskVisibility.PRIVATE,
        stale_revision=True,
        reasoning_metric={
            "value": 500,
            "source": "ATIF step metrics extra",
            "covered": 1,
            "eligible": 1,
        },
    )
    old_ver, _, _ = await _seed_trial(
        session,
        tmp_path,
        name="old-ver-proj",
        visibility=TaskVisibility.PRIVATE,
        extractor_version=EXTRACTOR_VERSION - 1,
        reasoning_metric={
            "value": 600,
            "source": "ATIF step metrics extra",
            "covered": 1,
            "eligible": 1,
        },
    )
    unreported, _, _ = await _seed_trial(
        session,
        tmp_path,
        name="unreported-proj",
        visibility=TaskVisibility.PRIVATE,
        reasoning_metric=None,
    )
    partial, _, _ = await _seed_trial(
        session,
        tmp_path,
        name="partial-proj",
        visibility=TaskVisibility.PRIVATE,
        reasoning_metric={
            "value": 61,
            "source": "ATIF step metrics extra",
            "covered": 2,
            "eligible": 3,
        },
    )
    measured_zero, _, _ = await _seed_trial(
        session,
        tmp_path,
        name="zero-proj",
        visibility=TaskVisibility.PRIVATE,
        reasoning_metric={
            "value": 0,
            "source": "ATIF step metrics extra",
            "covered": 1,
            "eligible": 1,
        },
    )
    await session.commit()

    for trial_id, expected in (
        (missing.trial_id, None),
        (stale.trial_id, None),
        (old_ver.trial_id, None),
        (unreported.trial_id, None),
        (partial.trial_id, None),
        (measured_zero.trial_id, 0),
    ):
        resp = await client.get(f"/trials/{trial_id}", headers=as_user(RUNNER))
        assert resp.status_code == 200
        got = resp.json()["n_reasoning_tokens"]
        if expected is None:
            assert got is None
        else:
            assert got == expected
