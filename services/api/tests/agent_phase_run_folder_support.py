"""#2281: a regraded trial's agent-tree folder, where a failed image build leaves its
log, is served by the run folder routes and named by the build-logs route."""

from __future__ import annotations

import io
import json
import tarfile
from datetime import UTC, datetime
from pathlib import Path

import sqlalchemy as sa
from test_trial_artifacts_api import ADMIN, RUNNER, STRANGER, _private, _run, _task

from ge_api.db.tables import JobProviderPhase, JobSubmission
from ge_api.services.run_outputs import LaneOutputUnavailable
from ge_api.testing import as_user
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.models.task import TaskVisibility

SOURCE = "sha256-1ba43482fd460a649cb67fb94__qptkoUT"
GRADED = "sha256-1ba43482fd460a649cb67fb94__k8htxN3"
BUILD_LOG = b'{"event":"buildx","status":"failed","exit":1}\n'
GRADER_LOG = b'{"event":"buildx","role":"tests","status":"ok"}\n'


def _file(path: Path, body: str | bytes) -> None:
    """Write one private run file, as the runner leaves it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(body, bytes):
        path.write_bytes(body)
    else:
        path.write_text(body)
    _private(path)


def _phase_trees(
    root: Path, job_id: str, *, grader_log: bool = False
) -> tuple[Path, Path]:
    """The agent tree whose image build failed and the grader tree that regraded it,
    shaped like job c6f11ee3's two shipped trees; *grader_log* adds the grader's own."""
    agent = root / "agent-tree"
    source = agent / "jobs" / job_id / SOURCE
    _file(source / "image-build-environment.jsonl", BUILD_LOG)
    _file(
        source / "exception.txt",
        "TaskImageBuildError: environment: docker buildx failed",
    )
    _file(agent / "jobs" / job_id / "harbor.log", "agent phase\n")
    grader = root / "grader-tree"
    graded = grader / "jobs" / job_id / GRADED
    _file(
        graded / "exception.txt", "RegradeError: collection failed in the source trial"
    )
    _file(graded / "trial.log", "Trial failed\n")
    if grader_log:
        _file(graded / "image-build-tests.jsonl", GRADER_LOG)
    _file(grader / "jobs" / job_id / "harbor.log", "grader phase\n")
    return agent, grader


async def _regraded_trial(
    session,
    tmp_path: Path,
    api_app,
    *,
    source: bool = True,
    name: str = "buildx",
    grader_log: bool = False,
    agent_tree: bool = True,
):
    """A gcpbatch trial whose grader regraded *SOURCE* from the job's agent tree;
    without *agent_tree* only its grader tree ships, as for a regrade-only job."""
    task = await _task(session, name=name, visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task, trial_name=GRADED)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None
    agent, grader = _phase_trees(
        tmp_path / "trees", str(job.job_id), grader_log=grader_log
    )
    bucket = LocalFileStorage(tmp_path / "lane-bucket")
    for phase, tree in (("agent", agent), ("grader", grader)):
        if phase == "agent" and not agent_tree:
            continue
        shipped = await bucket.put_dir_layered(tree)
        session.add(
            JobProviderPhase(
                job_id=job.job_id,
                phase=phase,
                provider="gcpbatch",
                external_job_name=f"ge-{phase}",
                output_digest=shipped.digest,
            )
        )
    job.environment = "gcpbatch"
    job.output_dir = str(tmp_path / "never-on-this-host" / "grader" / "jobs" / "x")
    path = f"/work/source/jobs/{job.job_id}/{SOURCE}"
    trial.harbor_payload = (
        {"config": {"source_trial": {"path": path}}} if source else {"config": {}}
    )
    # A RegradeError trial is a finished one, as the grader indexes it.
    trial.exception_type = "RegradeError"
    trial.finished_at = datetime(2026, 11, 18, 21, 4, tzinfo=UTC)
    await session.flush()

    async def lane_output_storage(job, phase: str):
        """The job's lane bucket, which holds both phase trees."""
        return bucket

    api_app.state.lane_output_storage = lane_output_storage
    return trial


















