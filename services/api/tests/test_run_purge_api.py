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








































































def test_api_tests_do_not_reach_the_local_docker_daemon() -> None:
    """Every API test gets the stubbed probe, whether or not its module asks for it."""
    assert run_group_lanes.require_local_docker.__module__ != run_group_lanes.__name__
