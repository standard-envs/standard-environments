"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from benchmark_sharing_custom_run_access_support import _custom
from human_review_artifact_fixtures import prepare_as_worker

from ge_api.db.tables import (
    Job,
    JobSubmission,
    RunGroupTarget,
    Task,
    Trial,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.run_groups import (
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptSlot,
)
from ge_api.deps import get_object_storage
from ge_api.services.human_review_artifacts import (
    PreparedReviewArtifacts,
)
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus

OWNER = "dev-contributor"
EDITOR = "dev-reviewer"
VIEWER = "dev-lab"
DESCRIPTOR = dict(
    version=1,
    method="n_way_preference",
    group_by="task_version",
    candidates="selected_trials",
    min_candidates=2,
    reveal="after_selection",
    artifact_root="/logs/artifacts/revision",
    original="before.html",
    revised="after.html",
    changes="changes.json",
    provenance="evidence.json",
    completion="done.json",
    completion_field="state",
    completion_values=["finished"],
)


def _prepared(marker: str = "synthetic") -> PreparedReviewArtifacts:
    """Match the renderer's complete CAS payload without asserting model quality."""
    from ge_api.services.human_review_artifacts import (
        POLICY_VERSION,
        ReviewFileEvidence,
    )

    return PreparedReviewArtifacts(
        policy_version=POLICY_VERSION,
        boundary="steps/1",
        boundary_evidence={"result_sha256": "d" * 64, "manifest_sha256": "e" * 64},
        baseline_sha256="a" * 64,
        documents={
            name: f"<p>Synthetic {name}</p>"
            for name in ("original", "revised", "redline")
        },
        document_sha256={name: "b" * 64 for name in ("original", "revised", "redline")},
        changes={"explanation": "private explanation"},
        provenance={"private": marker},
        completion={"state": "finished"},
        files={
            "after.htm": ReviewFileEvidence(
                raw_sha256="c" * 64,
                scrubbed_sha256="f" * 64,
                display_sha256="b" * 64,
                raw_bytes=24,
            )
        },
        notices=(),
    )


async def _benchmark(session, *, role="task_score", task_count=1):
    """Create a review-declared benchmark and the launch body its groups reuse."""
    benchmark, tasks, body = await _custom(session, EDITOR, count=task_count)
    task = tasks[0]
    task.review_metadata = {
        "metadata": {"human_review": DESCRIPTOR, "ge": {"machine_result_role": role}}
    }
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=VIEWER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    await session.commit()
    return benchmark, task, body


async def _launch(client, session, body, agents, *, finish=True):
    """Launch one group of *agents* and, if *finish*, retain production-shaped runs."""
    body = dict(
        body,
        idempotency_key=f"{body['idempotency_key']}:{uuid4().hex}",
        run={
            "agents": list(agents),
            "n_attempts": 1,
            "sandbox": {"provider": "docker"},
        },
    )
    response = await client.post("/run-groups", json=body, headers=as_user(OWNER))
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    rows = (
        await session.execute(
            sa.select(
                RunGroupAttemptSlot, RunGroupAttemptCurrentExecution, RunGroupTarget
            )
            .join(
                RunGroupAttemptCurrentExecution,
                RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
            )
            .join(
                RunGroupTarget,
                sa.and_(
                    RunGroupTarget.group_id == RunGroupAttemptSlot.group_id,
                    RunGroupTarget.ordinal == RunGroupAttemptSlot.target_ordinal,
                ),
            )
            .where(RunGroupAttemptSlot.group_id == group_id)
        )
    ).all()
    for job_id in {current.job_id for _slot, current, _target in rows}:
        job = await session.get(JobSubmission, job_id)
        job.log_redaction_by_pattern = False
    if finish:
        await _finish(session, rows)
    await session.commit()
    return group_id, rows


async def _finish(session, rows):
    """Mark each slot's job succeeded and retain one trial per target."""
    retained_jobs = set()
    for slot, current, target in rows:
        executed_task = await session.get(Task, slot.task_id)
        job = await session.get(JobSubmission, current.job_id)
        job.status = RunStatus.SUCCEEDED
        job.finished_at = datetime.now(UTC)
        if job.job_id not in retained_jobs:
            session.add(
                Job(
                    job_id=job.job_id,
                    n_total_trials=len(job.harbor_job_config["agents"]),
                    harbor_payload={},
                )
            )
            retained_jobs.add(job.job_id)
        session.add(
            Trial(
                trial_id=uuid4(),
                job_id=job.job_id,
                task_id=executed_task.task_id,
                task_digest=executed_task.digest,
                task_name=executed_task.name,
                trial_name=f"synthetic-{slot.target_ordinal}",
                agent_name=target.harness,
                submitted_by=OWNER,
                credential_source="unknown",
                harbor_payload={
                    "_ge_evidence_authority": "host_attested",
                    "agent_result": {},
                    "config": {
                        "agent": job.harbor_job_config["agents"][slot.target_ordinal]
                    },
                },
                finished_at=datetime.now(UTC),
            )
        )
    await session.commit()


def _stub_preparation(monkeypatch, bundle_storage, api_app):
    """Stand in for retained artifacts and scrubbing, never a model execution."""

    async def captured(_session, _store, _job_id):
        """Use a complete empty capture through the canonical scrubber contract."""
        return []

    async def prepare(_session, _principal, trial_id, _descriptor, **_options):
        """Return a complete synthetic display for each trial."""
        return _prepared(str(trial_id))

    def storage():
        """Read the same isolated CAS store preparation writes."""
        return bundle_storage

    monkeypatch.setattr(
        "ge_api.services.job_logs.load_job_log_redaction_materials", captured
    )
    monkeypatch.setattr(
        "ge_api.services.human_review_artifacts.prepare_trial_review_artifacts", prepare
    )
    api_app.dependency_overrides[get_object_storage] = storage


async def _cohort(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
    *,
    finish=True,
    role="task_score",
    task_count=1,
):
    """Launch only the inert test runner and retain production-shaped slot receipts."""
    del users
    benchmark, task, body = await _benchmark(session, role=role, task_count=task_count)
    group_id, rows = await _launch(
        client, session, body, ["nop", "oracle"], finish=finish
    )
    _stub_preparation(monkeypatch, bundle_storage, api_app)
    return benchmark.benchmark_id, group_id, task.task_id, rows


async def _open(client, group_id, task_id, user=OWNER):
    """Prepare as the worker does, then open the caller's reusable presentation."""
    path = f"/run-groups/{group_id}/human-review/{task_id}"
    await prepare_as_worker(client, group_id, task_id, user)
    opened = await client.post(path + "/open", headers=as_user(user))
    assert opened.status_code == 200, opened.text
    return path, opened.json()
