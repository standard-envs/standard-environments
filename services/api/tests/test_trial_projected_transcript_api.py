"""181: a retained trial's single-agent-step trajectory (goose's shape at any size)
re-folds through `/trials/{id}/artifacts/projected-transcript`; other shapes 404."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Job, JobSubmission, Task, Trial
from ge_api.services.run_outputs import JobOutputReference
from ge_api.services.trial_artifacts import (
    MAX_ARTIFACT_BYTES,
    ResolvedTrialArtifacts,
)
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.native_projection_registry import agent_log_name
from ge_core.ports.runner import RunStatus

RUNNER = "dev-contributor"
STRANGER = "dev-reviewer"

_GOOSE_TRANSCRIPT = (
    Path(__file__).parents[3]
    / "packages"
    / "ge-core"
    / "tests"
    / "fixtures"
    / "goose-1.49-stream.jsonl"
).read_text()


class _LaneBucket:
    """A lane bucket client that records when the resolve's owner releases it."""

    closed = False

    async def close(self) -> None:
        """Record the close."""
        self.closed = True


def _resolved_with_bucket(tmp_path: Path) -> tuple[ResolvedTrialArtifacts, _LaneBucket]:
    """A trial resolved against a fake lane bucket."""
    bucket = _LaneBucket()
    reference = JobOutputReference(
        None,
        bucket,
        "sha256:" + "0" * 64,
        owned=True,  # type: ignore[arg-type]
    )
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=tmp_path,
        job_dir=tmp_path,
        agent_name="goose",
        reference=reference,
    )
    return resolved, bucket


@pytest.mark.asyncio
async def test_cancelled_projection_wait_releases_the_lane_bucket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelled projection wait releases the lane bucket."""
    import ge_api.routers.trials as router

    resolved, bucket = _resolved_with_bucket(tmp_path)
    resolved_ready = asyncio.Event()

    async def resolve(*_args, **_kwargs):
        resolved_ready.set()
        return resolved

    async def no_row(*_args, **_kwargs):
        """No stored projection row."""
        return False, None

    class NoJobSession:
        """A session whose trial ran under no job."""

        async def scalar(self, *_args):
            """No job id."""
            return None

    monkeypatch.setattr(router, "_stored_trial_projection", no_row)
    monkeypatch.setattr(router, "_resolve_trial_artifacts", resolve)
    monkeypatch.setattr(
        router.transcript_projection, "PROJECTION_SLOTS", asyncio.Semaphore(0)
    )
    request = asyncio.create_task(
        router.get_trial_projected_transcript(
            None,
            NoJobSession(),
            SimpleNamespace(secrets=None),
            None,
            None,
            None,
            resolved.trial_id,
        )
    )
    await resolved_ready.wait()
    await asyncio.sleep(0)
    request.cancel()

    with pytest.raises(asyncio.CancelledError):
        await request
    assert bucket.closed


@pytest.mark.asyncio
async def test_cancelled_artifact_read_drains_worker_before_releasing_the_bucket(
    tmp_path: Path,
) -> None:
    """Cancelled artifact read drains worker before releasing the bucket."""
    import ge_api.routers.trials as router

    resolved, bucket = _resolved_with_bucket(tmp_path)
    started = threading.Event()
    release = threading.Event()

    def reader(_resolved: ResolvedTrialArtifacts) -> None:
        """Hold the read until released, checking the bucket stays open."""
        started.set()
        release.wait()
        assert not bucket.closed

    request = asyncio.create_task(router._read_resolved_artifact(resolved, reader))
    assert await asyncio.to_thread(started.wait, 1)
    request.cancel()
    await asyncio.sleep(0)
    assert not bucket.closed
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await request
    assert bucket.closed


def _digest(seed: str) -> str:
    import hashlib

    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


async def _task(session: AsyncSession, *, name: str) -> Task:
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
        provenance=TaskProvenance.CONTRIBUTED,
    )
    task.visibility = TaskVisibility.PRIVATE
    session.add(task)
    await session.flush()
    return task


def _write_trial(
    root: Path,
    job_id: UUID,
    trial_name: str,
    *,
    agent_name: str,
    trajectory_step_bytes: int,
    structured: bool = False,
) -> Path:
    job_dir = root / str(job_id)
    output_dir = job_dir / "jobs" / str(job_id)
    trial_dir = output_dir / trial_name
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "verifier").mkdir(parents=True)
    (job_dir / "harbor.log").write_text("harbor: launching trial\n")
    (job_dir / "harbor.log").chmod(0o600)
    # The file the harness really writes: `agent/cline.txt` for cline-cli.
    transcript = trial_dir / "agent" / agent_log_name(agent_name)
    transcript.write_text(_GOOSE_TRANSCRIPT)
    transcript.chmod(0o600)
    trajectory = trial_dir / "agent" / "trajectory.json"
    trajectory.write_text(
        json.dumps(
            {
                "schema_version": "ATIF-v1.2",
                "agent": {"name": agent_name, "model_name": None, "extra": {}},
                "steps": (
                    [
                        {"step_id": 1, "source": "user", "message": "do the task"},
                        {"step_id": 2, "source": "agent", "message": "done"},
                    ]
                    if structured
                    else [
                        {
                            "step_id": 1,
                            "source": "agent",
                            "message": "x" * trajectory_step_bytes,
                        }
                    ]
                ),
            }
        )
    )
    trajectory.chmod(0o600)
    return output_dir


async def _run(
    session: AsyncSession,
    tmp_path: Path,
    *,
    task: Task,
    agent_name: str,
    trajectory_step_bytes: int,
    trial_name: str = "widget__abc1234",
    structured: bool = False,
) -> Trial:
    job_id = uuid4()
    output_dir = _write_trial(
        tmp_path,
        job_id,
        trial_name,
        agent_name=agent_name,
        trajectory_step_bytes=trajectory_step_bytes,
        structured=structured,
    )
    session.add(
        JobSubmission(
            job_id=job_id,
            task_id=task.task_id,
            env=[],
            credentials=[],
            submitted_by=RUNNER,
            status=RunStatus.SUCCEEDED,
            environment="docker",
            harbor_job_config={},
            output_dir=str(output_dir),
            external_ref="4242",
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=1))
    await session.flush()
    trial = Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name=trial_name,
        trial_uri=f"file://{output_dir}/{trial_name}",
        task_id=task.task_id,
        task_name=f"acme/{task.name}",
        task_digest=task.digest,
        agent_name=agent_name,
        model_name="unknown",
        model_provider="openrouter",
        cost_usd=None,
        submitted_by=RUNNER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()
    return trial




















def _goose_txt(trial: Trial) -> Path:
    return Path(trial.trial_uri.removeprefix("file://")) / "agent" / "goose.txt"
















def _trajectory_json(trial: Trial) -> Path:
    return Path(trial.trial_uri.removeprefix("file://")) / "agent" / "trajectory.json"


















