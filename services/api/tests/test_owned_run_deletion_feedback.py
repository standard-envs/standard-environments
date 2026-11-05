"""Owned deletion serializes retained-evidence admissions and releases private roots."""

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
    RunPurge,
    Task,
    Trial,
    TrialAnalysis,
    TrialMetricProjection,
    TrialRecord,
    User,
)
from ge_api.services import jobs as grading
from ge_api.services import owned_run_deletion as deletion
from ge_api.services import trial_analysis as analysis
from ge_api.services.content_store_sweep import live_root_digests, sweep_content_store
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


@pytest.mark.parametrize("kind", ["regrade", "analysis"])
async def test_admission_wins_keeps_source_until_replacement_commits(
    evidence, monkeypatch, kind
):
    """A source SHARE lock blocks deletion until accepted work is visible."""
    token = await preview(evidence)
    entered, release = asyncio.Event(), asyncio.Event()
    target = grading if kind != "analysis" else analysis
    name = (
        "regrade_task_choices" if kind != "analysis" else "_resolve_analysis_credential"
    )
    original = getattr(target, name)

    async def gated(*args, **kwargs):
        """Pause admission after its retained source lock and before insertion."""
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(target, name, gated)
    async with evidence.factory() as accepting, evidence.factory() as deleting:
        tasks = []
        holder = await accepting.scalar(sa.text("SELECT pg_backend_pid()"))
        waiter = await deleting.scalar(sa.text("SELECT pg_backend_pid()"))
        admission = asyncio.create_task(admit(evidence, accepting, kind))
        tasks.append(admission)
        try:
            await asyncio.wait_for(entered.wait(), 5)
            removal = asyncio.create_task(
                deletion.delete_owned_runs(
                    deleting,
                    "owner",
                    token,
                    live_relay_store=None,
                    data_root=evidence.root,
                )
            )
            tasks.append(removal)
            serialized = await blocked_by(evidence, waiter, holder)
            release.set()
            admitted = await asyncio.wait_for(admission, 5)
            await accepting.commit()
            try:
                outcome = await asyncio.wait_for(removal, 5)
            except ValueError:
                outcome = {"deleted_job_ids": []}
            assert serialized, "deletion did not wait on the admitted source job"
            assert outcome["deleted_job_ids"] == []
        finally:
            release.set()
            await stop_tasks(tasks)
    async with evidence.factory() as session:
        assert (await session.get(JobSubmission, evidence.source_id)).purged_at is None
        accepted_job = await session.get(JobSubmission, admitted.job_id)
        assert accepted_job.status == RunStatus.PENDING
        if kind == "analysis":
            record = await session.get(TrialAnalysis, admitted.job_id)
            assert record.source_trial_id == evidence.trial_id
        else:
            root = await session.scalar(
                sa.select(Trial.trial_id).where(Trial.job_id == evidence.source_id)
            )
            assert accepted_job.retry_of_trial_id == root
            assert accepted_job.source_agent_job_id == evidence.source_id


@pytest.mark.parametrize("kind", ["regrade", "analysis"])
async def test_deletion_wins_refuses_stale_admission_before_expensive_work(
    evidence, monkeypatch, kind
):
    """A waiter reloads cached source state and refuses after purge commits."""
    token = await preview(evidence)
    entered, release, expensive = asyncio.Event(), asyncio.Event(), asyncio.Event()
    holder = None

    async def gated_cleanup(*args):
        """Hold deletion inside external cleanup while its UPDATE lock is live."""
        nonlocal holder
        holder = await deleting.scalar(sa.text("SELECT pg_backend_pid()"))
        entered.set()
        await release.wait()
        return 0

    target = grading if kind != "analysis" else analysis
    name = (
        "regrade_task_choices" if kind != "analysis" else "_resolve_analysis_credential"
    )
    original = getattr(target, name)

    async def observed(*args, **kwargs):
        """Record whether admission reached work that must follow source locking."""
        expensive.set()
        return await original(*args, **kwargs)

    monkeypatch.setattr(deletion, "_purge_bucket", gated_cleanup)
    monkeypatch.setattr(target, name, observed)
    async with evidence.factory() as accepting, evidence.factory() as deleting:
        before = await accepting.scalar(
            sa.select(sa.func.count()).select_from(JobSubmission)
        )
        cached = await accepting.get(JobSubmission, evidence.source_id)
        assert cached.purged_at is None
        waiter = await accepting.scalar(sa.text("SELECT pg_backend_pid()"))
        removal = asyncio.create_task(
            deletion.delete_owned_runs(
                deleting, "owner", token, live_relay_store=None, data_root=evidence.root
            )
        )
        tasks = [removal]
        try:
            await asyncio.wait_for(entered.wait(), 5)
            admission = asyncio.create_task(admit(evidence, accepting, kind))
            tasks.append(admission)
            serialized = await blocked_by(evidence, waiter, holder)
            premature = expensive.is_set()
            release.set()
            outcome = await asyncio.wait_for(removal, 5)
            try:
                await asyncio.wait_for(admission, 5)
                refused = False
            except (grading.JobSubmissionRefused, analysis.TrialAnalysisRefused):
                refused = True
            assert serialized and not premature, (
                "admission bypassed the retained source lock"
            )
            assert outcome["deleted_job_ids"] == [evidence.source_id]
            assert refused, "purged cached source was accepted"
            assert cached.purged_at is not None
            await accepting.rollback()
        finally:
            release.set()
            await stop_tasks(tasks)
    async with evidence.factory() as session:
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
            == before
        )
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(TrialAnalysis))
            == 0
        )


@pytest.mark.parametrize("status", [RunStatus.PENDING, RunStatus.RUNNING])
async def test_active_analysis_blocks_preview_and_confirmation(evidence, status):
    """Pending and running analyses protect inputs at both eligibility checks."""
    token = await preview(evidence)
    async with evidence.factory() as session:
        queued = await admit(evidence, session, "analysis")
        (await session.get(JobSubmission, queued.job_id)).status = status
        await session.commit()
    async with evidence.factory() as session:
        with pytest.raises(ValueError, match="select only"):
            await deletion.preview_owned_deletion(
                session, "owner", [evidence.source_id]
            )
    with pytest.raises(ValueError, match="changed"):
        await purge(evidence, token)


async def test_terminal_analysis_does_not_block_deletion(evidence):
    """Completed analyses release the source without deleting their audit rows."""
    async with evidence.factory() as session:
        queued = await admit(evidence, session, "analysis")
        (await session.get(JobSubmission, queued.job_id)).status = RunStatus.SUCCEEDED
        await session.commit()
    async with evidence.factory() as session:
        session.add(
            TrialMetricProjection(
                trial_id=evidence.trial_id,
                source_revision="source",
                extractor_version=1,
                document={"tools": {"exec": 1}},
            )
        )
        session.add(
            TrialRecord(
                trial_id=evidence.trial_id,
                source_revision="source",
                extractor_version=1,
                scrub_version=1,
                complete=True,
            )
        )
        await session.commit()
    outcome = await purge(evidence, await preview(evidence))
    assert outcome["deleted_job_ids"] == [evidence.source_id]
    async with evidence.factory() as session:
        assert await session.get(TrialMetricProjection, evidence.trial_id) is None
        assert (
            await session.scalar(
                sa.select(TrialRecord.record_id).where(
                    TrialRecord.trial_id == evidence.trial_id
                )
            )
            is None
        )
    async with evidence.factory() as session:
        assert await session.get(TrialAnalysis, queued.job_id) is not None


@pytest.mark.parametrize(
    "cleanup_fails,shared_root", [(False, False), (False, True), (True, False)]
)
async def test_cleanup_releases_only_selected_artifact_roots(
    evidence, tmp_path, monkeypatch, cleanup_fails, shared_root
):
    """Successful cleanup releases only private snapshots and preserves audit rows."""
    roots = []
    for name in ("selected", "neighbor"):
        tree = tmp_path / name
        tree.mkdir()
        (tree / "output.txt").write_text(name)
        roots.append((await evidence.storage.put_dir_layered(tree)).digest)
    async with evidence.factory() as session:
        selected = await session.get(Trial, evidence.trial_id)
        selected.artifacts_digest = roots[0]
        neighbor_id = uuid4()
        session.add(
            JobSubmission(
                job_id=neighbor_id,
                kind="harbor_run",
                submitted_by="owner",
                status=RunStatus.SUCCEEDED,
                harbor_job_config={},
            )
        )
        await session.flush()
        session.add(Job(job_id=neighbor_id, harbor_payload={}))
        await session.flush()
        session.add(
            Trial(
                trial_id=uuid4(),
                job_id=neighbor_id,
                trial_name="neighbor",
                task_name="acme/widget",
                agent_name="nop",
                submitted_by="owner",
                credential_source=CredentialSource.UNKNOWN,
                harbor_payload={},
                artifacts_digest=roots[1],
            )
        )
        if shared_root:
            session.add(
                Trial(
                    trial_id=uuid4(),
                    job_id=neighbor_id,
                    trial_name="shared",
                    task_name="acme/widget",
                    agent_name="nop",
                    submitted_by="owner",
                    credential_source=CredentialSource.UNKNOWN,
                    harbor_payload={},
                    artifacts_digest=roots[0],
                )
            )
        # The fixture's shipped row now names the root under test.
        await session.execute(
            sa.update(JobProviderPhase)
            .where(
                JobProviderPhase.job_id == evidence.source_id,
                JobProviderPhase.phase == LOCAL_SHIP_PHASE,
            )
            .values(output_digest=roots[0])
        )
        await session.commit()
    if cleanup_fails:

        async def fail_cleanup(*args):
            """Fail before root release, without touching real external resources."""
            raise OSError("transient cleanup failure")

        monkeypatch.setattr(deletion, "_purge_local", fail_cleanup)
    outcome = await purge(evidence, await preview(evidence))
    async with evidence.factory() as session:
        selected = await session.get(Trial, evidence.trial_id)
        source = await session.get(JobSubmission, evidence.source_id)
        task = await session.get(Task, evidence.task_id)
        live = await live_root_digests(session, exclude_purged=True)
        assert roots[1] in live and task.archive_digest in live
        assert await session.get(RunPurge, UUID(outcome["purge_id"])) is not None
        if cleanup_fails:
            assert selected.artifacts_digest == roots[0] and roots[0] in live
            assert source.purged_at is None
            assert outcome["failed_job_ids"] == [evidence.source_id]
        else:
            assert selected.artifacts_digest is None
            assert (roots[0] in live) == shared_root
            assert source.purged_at is not None
            report = await sweep_content_store(
                session, evidence.storage, delete=True, writers_stopped=True
            )
            assert (roots[0] in report.deleted) != shared_root
            assert await evidence.storage.exists(roots[0]) == shared_root
            assert await evidence.storage.exists(roots[1])
            assert await evidence.storage.exists(task.archive_digest)


async def test_deletion_wins_refuses_metrics_cache_write(evidence, monkeypatch):
    """A completed extractor waits for deletion and cannot recreate a purged cache."""
    from types import SimpleNamespace

    from ge_api.services import trace_metrics

    token = await preview(evidence)
    entered, release = asyncio.Event(), asyncio.Event()
    extracted, asked = asyncio.Event(), asyncio.Event()
    granted_after_purge: list[bool] = []
    purged = False

    async def gated_cleanup(*args):
        """Hold the purge's job lock while numeric extraction finishes."""
        entered.set()
        await release.wait()
        return 0

    def purge_committed(_session):
        """Mark the purge's commit, the one that releases its job lock."""
        nonlocal purged
        purged = purged or entered.is_set()

    def share_lock(_conn, _cursor, statement, *_args):
        """Mark the cache write asking for the job lock."""
        if extracted.is_set() and "FOR SHARE OF job_submissions" in statement:
            asked.set()

    def share_granted(_conn, _cursor, statement, *_args):
        """Record whether the purge had committed when that lock was granted."""
        if extracted.is_set() and "FOR SHARE OF job_submissions" in statement:
            granted_after_purge.append(purged)

    async def close():
        """Close the fake artifact handle without changing the database transaction."""

    async def resolve(*args, **kwargs):
        """Supply an artifact handle after the initial authorized read."""
        return SimpleNamespace(aclose=close)

    async def extract(*args):
        """Finish extraction; the cache write's job lock is asked for next."""
        extracted.set()
        return trace_metrics.MetricsExtraction(
            {"trace_status": "available", "trace_steps": []}
        )

    monkeypatch.setattr(deletion, "_purge_bucket", gated_cleanup)
    monkeypatch.setattr(trace_metrics, "resolve_trial_artifacts", resolve)
    monkeypatch.setattr(trace_metrics, "extract_async", extract)
    async with evidence.factory() as accepting, evidence.factory() as deleting:
        engine = accepting.bind.sync_engine
        sa.event.listen(deleting.sync_session, "after_commit", purge_committed)
        sa.event.listen(engine, "before_cursor_execute", share_lock)
        sa.event.listen(engine, "after_cursor_execute", share_granted)
        removal = asyncio.create_task(
            deletion.delete_owned_runs(
                deleting, "owner", token, live_relay_store=None, data_root=evidence.root
            )
        )
        tasks = [removal]
        try:
            await asyncio.wait_for(entered.wait(), 5)
            reading = asyncio.create_task(
                trace_metrics.read_metrics(
                    accepting,
                    Principal(user_id="owner", role=Role.CONTRIBUTOR),
                    evidence.trial_id,
                    evidence.storage,
                    evidence.storage,
                    None,
                )
            )
            tasks.append(reading)
            # The purge holds its job lock until the cache write has asked for it.
            await asyncio.wait_for(asked.wait(), 5)
            release.set()
            await asyncio.wait_for(removal, 5)
            result = await asyncio.wait_for(reading, 5)
            await accepting.commit()
            assert granted_after_purge == [True], (
                "metrics cache write bypassed the purge lock"
            )
            assert result is None
        finally:
            release.set()
            await stop_tasks(tasks)
            sa.event.remove(engine, "before_cursor_execute", share_lock)
            sa.event.remove(engine, "after_cursor_execute", share_granted)
            sa.event.remove(deleting.sync_session, "after_commit", purge_committed)
    async with evidence.factory() as session:
        assert await session.get(TrialMetricProjection, evidence.trial_id) is None
