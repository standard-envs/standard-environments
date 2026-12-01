"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    Job,
    JobProviderPhase,
    JobSubmission,
    Task,
    Trial,
    User,
)
from ge_api.services import jobs as grading
from ge_api.services import owned_run_deletion as deletion
from ge_api.services import trial_analysis as analysis
from ge_api.services.run_outputs import LOCAL_SHIP_PHASE
from ge_api.testing import write_bundle
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.config import MeterSettings
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


@dataclass
class Evidence:
    """A committed owner run, real task bundle, and retained Harbor trial."""

    factory: async_sessionmaker
    storage: LocalFileStorage
    source_id: UUID
    trial_id: UUID
    task_id: UUID
    root: Path


@pytest.fixture
async def evidence(isolated_engine, tmp_path, monkeypatch):
    """Seed foreign keys and evidence using the same shapes admission reads."""
    storage = LocalFileStorage(tmp_path / "cas")
    archive = await storage.put_dir_layered(write_bundle(tmp_path / "bundle"))
    root = tmp_path / "outputs"
    source_id, trial_id, task_id = uuid4(), uuid4(), uuid4()
    # The worker's layout and ship (457): a regrade reads only the shipped tree.
    job_dir = root / str(source_id)
    output_dir = job_dir / "jobs" / str(source_id)
    trial_dir = output_dir / "widget__retained"
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "artifacts").mkdir()
    for name, payload in (
        ("config.json", "{}"),
        ("result.json", "{}"),
        ("artifacts/manifest.json", "[]"),
    ):
        (trial_dir / name).write_text(payload)
    shipped = await storage.put_dir_layered(job_dir)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        session.add(User(user_id="owner", role=Role.CONTRIBUTOR))
        await session.flush()
        session.add(
            Task(
                task_id=task_id,
                org="acme",
                name="widget",
                version=1,
                digest="sha256:" + "e" * 64,
                archive_digest=archive.digest,
                contributor_id="owner",
                title="Widget",
                domain="test",
                state=ReviewState.DRAFT,
            )
        )
        await session.flush()
        session.add(
            JobSubmission(
                job_id=source_id,
                kind="harbor_run",
                submitted_by="owner",
                task_id=task_id,
                status=RunStatus.SUCCEEDED,
                environment="docker",
                output_dir=str(output_dir),
                finished_at=datetime.now(UTC),
                harbor_job_config={"agents": [{"name": "nop"}]},
            )
        )
        await session.flush()
        session.add(
            JobProviderPhase(
                job_id=source_id,
                phase=LOCAL_SHIP_PHASE,
                provider="docker",
                external_job_name=str(source_id),
                output_digest=shipped.digest,
            )
        )
        session.add(Job(job_id=source_id, harbor_payload={}, n_total_trials=1))
        await session.flush()
        session.add(
            Trial(
                trial_id=trial_id,
                job_id=source_id,
                trial_name="widget__retained",
                task_id=task_id,
                task_name="acme/widget",
                task_digest="sha256:" + "e" * 64,
                agent_name="nop",
                submitted_by="owner",
                credential_source=CredentialSource.UNKNOWN,
                finished_at=datetime.now(UTC),
                harbor_payload={"agent_result": {"completed": True}},
            )
        )
        await session.commit()

    async def no_files(*args):
        """Keep external cleanup hermetic; the database lifecycle remains real."""
        return 0

    monkeypatch.setattr(deletion, "_purge_bucket", no_files)
    monkeypatch.setattr(deletion, "_purge_local", no_files)
    return Evidence(factory, storage, source_id, trial_id, task_id, root)


async def preview(evidence):
    """Persist the owner-bound preview on a separate committed connection."""
    async with evidence.factory() as session:
        result = await deletion.preview_owned_deletion(
            session, "owner", [evidence.source_id]
        )
        await session.commit()
        return result["preview_token"]


async def purge(evidence, token):
    """Run the actual confirmed deletion, including its outcome commits."""
    async with evidence.factory() as session:
        return await deletion.delete_owned_runs(
            session, "owner", token, live_relay_store=None, data_root=evidence.root
        )


async def admit(evidence, session, kind):
    """Use the public service admissions with credentialless native fixtures."""
    if kind != "analysis":
        return await grading.retry_grading_job(
            session,
            evidence.trial_id,
            meter=NoopCostMeter(MeterSettings()),
            principal=Principal(user_id="owner", role=Role.CONTRIBUTOR),
            storage=evidence.storage,
            may_spend_owner_keys=False,
        )
    trial = await session.get(Trial, evidence.trial_id)
    return await analysis.enqueue_trial_analysis(
        session,
        trial,
        agent="nop",
        model="nop",
        credential_id=None,
        submitted_by="owner",
        environment="docker",
    )


async def blocked_by(evidence, waiter, holder):
    """Observe PostgreSQL's real blocking graph with a bounded polling window."""
    async with evidence.factory() as observer:
        # Postgres sends a client no event when a backend starts waiting on a lock, so
        # this reads pg_blocking_pids in a bounded window.
        for _ in range(100):
            blockers = await observer.scalar(
                sa.text("SELECT pg_blocking_pids(:pid)"), {"pid": waiter}
            )
            if holder in blockers:
                return True
            await asyncio.sleep(0.01)
    return False


async def replacement_trial(evidence):
    """Retry a completed grading job while retaining the original evidence root."""
    async with evidence.factory() as session:
        replacement = await admit(evidence, session, "regrade")
        replacement.status = RunStatus.SUCCEEDED
        assert replacement.source_agent_job_id == evidence.source_id
        session.add(Job(job_id=replacement.job_id, harbor_payload={}))
        await session.flush()
        trial_id = uuid4()
        session.add(
            Trial(
                trial_id=trial_id,
                job_id=replacement.job_id,
                trial_name="widget__graded",
                task_id=evidence.task_id,
                task_name="acme/widget",
                task_digest="sha256:" + "e" * 64,
                agent_name="nop",
                submitted_by="owner",
                credential_source=CredentialSource.UNKNOWN,
                finished_at=datetime.now(UTC),
                harbor_payload={"agent_result": {"completed": True}},
            )
        )
        await session.commit()
        evidence.trial_id = trial_id


async def stop_tasks(tasks):
    """Cancel and drain concurrent work before its database sessions close."""
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)
