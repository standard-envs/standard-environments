"""Canonical publication and owner deletion share one Harbor task identity mutex."""

import asyncio
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from harbor_dataset_test_support import (
    admin_principal,
    committed_session_scope,
    validated_import,
    write_unique_fixture,
)
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_dataset_reads_api import _run, _score
from test_owned_run_deletion_feedback import blocked_by, stop_tasks

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    JobSubmission,
    TrialReward,
    User,
)
from ge_api.services import harbor_dataset_publish as publishing
from ge_api.services import owned_run_deletion as deletion
from ge_api.services.bundles import index_prepared_bundle
from ge_api.services.dataset_leaderboard import dataset_leaderboard
from ge_api.services.harbor_dataset_import import ValidatedDatasetImport
from ge_api.testing import HANG_GUARD_S, drain_score_queue
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus


@dataclass
class PublicationRun:
    """A scored exact bundle that canonical publication can reuse without mutation."""

    factory: async_sessionmaker
    publisher: publishing.PostgresDatasetPublisher
    validated: ValidatedDatasetImport
    job_id: UUID
    trial_id: UUID
    task_id: UUID
    digest: str
    token: str


@pytest.fixture
async def publication_run(isolated_engine, tmp_path, monkeypatch):
    """Seed real import and standalone ingest before publishing their exact digest."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all(
            [
                User(user_id="owner", role=Role.CONTRIBUTOR),
                User(user_id="curator", role=Role.ADMIN),
            ]
        )
        await session.commit()
    validated = await validated_import(
        write_unique_fixture(tmp_path / "dataset", uuid4().hex[:12]),
        tmp_path / "validated",
    )
    publisher = publishing.PostgresDatasetPublisher(
        principal=admin_principal("curator"),
        storage=LocalFileStorage(tmp_path / "cas"),
        session_scope=committed_session_scope(isolated_engine),
        allow_legacy_unclassified=True,
    )
    uploaded = await publisher.upload(validated, await publisher.precheck(validated))
    async with factory() as session:
        result = await index_prepared_bundle(
            session,
            admin_principal("curator"),
            uploaded.tasks[0],
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
        )
        job = await _run(
            session, result.task, status=RunStatus.SUCCEEDED, submitted_by="owner"
        )
        trial = await _score(
            session,
            job,
            result.task,
            seed=uuid4().hex,
            config_version="0.156.1",
            value=0.75,
        )
        preview = await deletion.preview_owned_deletion(session, "owner", [job.job_id])
        await session.commit()

    async def no_outputs(*args):
        """Keep external cleanup hermetic while deletion commits remain intact."""
        return 0

    monkeypatch.setattr(deletion, "_purge_bucket", no_outputs)
    monkeypatch.setattr(deletion, "_purge_local", no_outputs)
    return PublicationRun(
        factory,
        publisher,
        validated,
        job.job_id,
        trial.trial_id,
        result.task.task_id,
        result.task.digest,
        preview["preview_token"],
    )


async def _assert_publication(run, retained):
    """Check exact committed membership, rewards and the real canonical leaderboard."""
    async with run.factory() as session:
        publication = await session.scalar(sa.select(CanonicalDatasetPublication))
        membership = await session.scalar(sa.select(CanonicalDatasetTask))
        assert (
            membership.task_id == run.task_id and membership.task_digest == run.digest
        )
        assert (
            (await session.get(JobSubmission, run.job_id)).purged_at is None
        ) == retained
        reward = await session.scalar(
            sa.select(TrialReward).where(TrialReward.trial_id == run.trial_id)
        )
        assert (reward is not None) == retained
        if retained:
            assert reward.value == 0.75
        await drain_score_queue(session)
        board = await dataset_leaderboard(
            session,
            None,
            publication.dataset_id,
            limit=20,
            offset=0,
            incomplete_offset=0,
            missing_limit=20,
            missing_offset=0,
        )
        assert board.total == int(retained)


async def test_publication_wins_preserves_reused_digest_grade(
    publication_run, monkeypatch, tmp_path
):
    """Deletion waits for reused-digest publication and refuses its public score."""
    run = publication_run
    entered, release = asyncio.Event(), asyncio.Event()
    holder = None
    original = publishing.index_prepared_bundles

    async def gated_index(session, *args, **kwargs):
        """Pause after real reused-digest indexing while publication holds its mutex."""
        nonlocal holder
        results = await original(session, *args, **kwargs)
        assert results and not any(result.created for result in results)
        holder = await session.scalar(sa.text("SELECT pg_backend_pid()"))
        entered.set()
        await release.wait()
        return results

    monkeypatch.setattr(publishing, "index_prepared_bundles", gated_index)
    async with run.factory() as deleting:
        waiter = await deleting.scalar(sa.text("SELECT pg_backend_pid()"))
        publication = asyncio.create_task(run.publisher.publish(run.validated))
        tasks = [publication]
        try:
            await asyncio.wait_for(entered.wait(), HANG_GUARD_S)
            removal = asyncio.create_task(
                deletion.delete_owned_runs(
                    deleting,
                    "owner",
                    run.token,
                    live_relay_store=None,
                    data_root=tmp_path,
                )
            )
            tasks.append(removal)
            serialized = await blocked_by(run, waiter, holder)
            release.set()
            published = await asyncio.wait_for(publication, HANG_GUARD_S)
            assert published.status == "accepted"
            with pytest.raises(ValueError, match="changed"):
                await asyncio.wait_for(removal, HANG_GUARD_S)
            assert serialized, "deletion bypassed the task publication mutex"
        finally:
            release.set()
            await stop_tasks(tasks)
    await _assert_publication(run, retained=True)


async def test_deletion_wins_publication_excludes_purged_score(
    publication_run, monkeypatch, tmp_path
):
    """Publication waits on confirmed cleanup and cannot revive its purged grade."""
    run = publication_run
    entered, release = asyncio.Event(), asyncio.Event()
    holder, waiter = None, None
    original = publishing._lock_publication_identities

    async def gated_cleanup(*args):
        """Hold the actual per-job deletion transaction during external cleanup."""
        nonlocal holder
        holder = await deleting.scalar(sa.text("SELECT pg_backend_pid()"))
        entered.set()
        await release.wait()
        return 0

    async def observed_lock(session, *args):
        """Capture the publisher connection before it waits on the identity lock."""
        nonlocal waiter
        waiter = await session.scalar(sa.text("SELECT pg_backend_pid()"))
        return await original(session, *args)

    monkeypatch.setattr(deletion, "_purge_bucket", gated_cleanup)
    monkeypatch.setattr(publishing, "_lock_publication_identities", observed_lock)
    async with run.factory() as deleting:
        removal = asyncio.create_task(
            deletion.delete_owned_runs(
                deleting, "owner", run.token, live_relay_store=None, data_root=tmp_path
            )
        )
        tasks = [removal]
        try:
            await asyncio.wait_for(entered.wait(), HANG_GUARD_S)
            publication = asyncio.create_task(run.publisher.publish(run.validated))
            tasks.append(publication)
            for _ in range(100):
                if waiter is not None:
                    break
                await asyncio.sleep(0.01)
            assert waiter is not None
            serialized = await blocked_by(run, waiter, holder)
            release.set()
            removed = await asyncio.wait_for(removal, HANG_GUARD_S)
            assert removed["deleted_job_ids"] == [run.job_id]
            published = await asyncio.wait_for(publication, HANG_GUARD_S)
            assert published.status == "accepted"
            assert serialized, "publication bypassed the confirmed deletion mutex"
        finally:
            release.set()
            await stop_tasks(tasks)
    await _assert_publication(run, retained=False)
