"""SN-U14 runtime guard for the worker: a remote-lane claim, a remote draft gate
and a batch job's ingest write nothing to disk outside the object store."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path

import sqlalchemy as sa

from ge_api.db.tables import JobSubmission
from ge_api.testing import recorded_disk_writes
from ge_core.ports.runner import RunStatus


async def test_a_gcpbatch_claim_writes_nothing_to_disk(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Claim and launch on a remote lane hand the runner a reference, nothing more."""
    from test_job_submission import CONTRIBUTOR, FakeRunner, make_service

    from ge_api.services.bundles import ingest_bundle
    from ge_api.services.jobs import submit_task_job
    from ge_api.testing import write_bundle
    from ge_worker.testing import drive

    ingested_task = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "bundle"),
            layered=True,
        )
    ).task

    batch_runner = FakeRunner()
    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "gcp-data", storage=bundle_storage
    )
    service._services = replace(service._services, runners={"gcpbatch": batch_runner})
    job = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        estimated_usd=0.0,
        environment="gcpbatch",
        environment_kwargs={"project_id": "project", "region": "us-east1"},
        may_spend_owner_keys=False,
    )

    with recorded_disk_writes(tmp_path / "blobs") as writes:
        await drive(service)

    assert [spec.job_id for spec in batch_runner.submissions] == [job.job_id]
    assert writes == []


async def test_a_remote_draft_gate_claim_writes_nothing_to_disk(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """The gate checks a draft's identity from its manifest on a remote lane."""
    from test_draft_gate_runs import OWNER, _enqueue

    from ge_api.services.authoring import create_or_resume_new_draft
    from ge_api.services.gate import prepare_gate_run

    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="guarded-gate"
    )
    queued = await _enqueue(session, draft)
    queued.job.environment = "gcpbatch"

    with recorded_disk_writes(tmp_path / "blobs") as writes:
        await prepare_gate_run(
            session,
            queued.job,
            storage=bundle_storage,
            bundle_root=tmp_path / "bundles",
        )

    assert writes == []


async def test_a_batch_jobs_ingest_writes_nothing_to_disk(
    session, users, tmp_path: Path
) -> None:
    """Ingest reads the shipped manifests through the bucket; nothing is extracted."""
    from test_ingest import RECOVERY, _shipped_batch_job

    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.gcp_batch.manifest import BatchPhase
    from ge_core.harbor.batch_evidence import load_phase_tree
    from ge_worker.ingest import ingest_job_result

    job = JobSubmission(
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        environment="gcpbatch",
        harbor_job_config={"jobs": []},
    )
    session.add(job)
    await session.flush()
    shipped, handle = _shipped_batch_job(tmp_path / "vm", job.job_id)
    bucket = LocalFileStorage(tmp_path / "bucket")
    phases = [
        (
            phase,
            bucket,
            (await bucket.put_dir_layered(shipped.parents[2] / phase.value)).digest,
        )
        for phase in BatchPhase
    ]
    shutil.rmtree(tmp_path / "vm")
    document = json.loads((RECOVERY / "result.json").read_text())

    with recorded_disk_writes(tmp_path / "bucket") as writes:
        tree = await load_phase_tree(job.job_id, phases, handle)
        output = tree.root / str(job.job_id) / "grader" / "jobs" / str(job.job_id)
        await ingest_job_result(session, job.job_id, document, output_dir=output)

    from ge_api.db.tables import Trial

    assert await session.scalar(
        sa.select(sa.func.count()).select_from(Trial).where(Trial.job_id == job.job_id)
    )
    assert writes == []
