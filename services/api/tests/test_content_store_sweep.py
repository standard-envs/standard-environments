"""459: a purged run's content-store tree is reclaimed, never a live one's."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import (
    Analysis,
    DeletedAnalysisTree,
    JobProviderPhase,
    JobSubmission,
    Task,
)
from ge_api.services.content_store_sweep import (
    SweepRefused,
    live_root_digests,
    purged_job_manifest_digests,
    sweep_content_store,
)
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import task_reference
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance
from ge_core.ports.runner import RunStatus

RUNNER = "dev-contributor"


def _handle(job_id, *, agent: str | None = None, grader: str | None = None) -> str:
    """Serialized as the gcpbatch runner writes it (`typed.model_dump_json()`)."""
    return GcpBatchHandle(
        job_id=job_id,
        project="p",
        region="r",
        bucket="b",
        agent=PhaseRecord(output_digest=agent),
        grader=PhaseRecord(output_digest=grader) if grader else None,
    ).model_dump_json()


async def _purged_job(
    session, job_id, *, output_digest: str, retained_output_ref: str | None = None
) -> None:
    session.add(
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by=RUNNER,
            kind="harbor_run",
            status=RunStatus.FAILED,
            environment="gcpbatch",
            harbor_job_config={},
            purged_at=datetime.now(UTC),
            retained_output_ref=retained_output_ref,
        )
    )
    session.add(
        JobProviderPhase(
            job_id=job_id,
            phase="grader",
            provider="gcpbatch",
            external_job_name=str(job_id),
            output_digest=output_digest,
        )
    )
    await session.flush()


async def _task_with_bundle(session, *, name: str, archive_digest: str) -> Task:
    task = Task(
        org="acme",
        name=name,
        version=1,
        digest="sha256:" + "1" * 64,
        archive_digest=archive_digest,
        contributor_id=RUNNER,
        title=name.title(),
        domain="office",
        difficulty="medium",
        state=ReviewState.DRAFT,
        provenance=TaskProvenance.CONTRIBUTED,
    )
    session.add(task)
    await session.flush()
    return task


def _tree(root: Path, *files: tuple[str, bytes]) -> Path:
    for name, payload in files:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    return root


async def test_live_root_digests_excludes_an_excluded_jobs_own_phase(
    session, users, tmp_path
) -> None:
    """`exclude_purged` drops a purged job's own digest columns from the live set."""
    job_id = uuid4()
    digest = "sha256:" + "a" * 64
    await _purged_job(session, job_id, output_digest=digest)

    with_no_exclusion = await live_root_digests(session)
    assert digest in with_no_exclusion

    excluded = await live_root_digests(session, exclude_purged=True)
    assert digest not in excluded


async def test_live_root_digests_keeps_a_regrades_retained_reference(
    session, users, tmp_path
) -> None:
    """182/459: a regrade job's `retained_output_ref` still names the source
    job's tree, so purging the source must not drop it from the live set."""
    source_id, regrade_id = uuid4(), uuid4()
    digest = "sha256:" + "b" * 64
    await _purged_job(session, source_id, output_digest=digest)
    session.add(
        JobSubmission(
            job_id=regrade_id,
            env=[],
            credentials=[],
            submitted_by=RUNNER,
            kind="harbor_run",
            status=RunStatus.SUCCEEDED,
            environment="gcpbatch",
            harbor_job_config={},
            retained_output_ref=f"cas:{digest}:{source_id}",
        )
    )
    await session.flush()

    live = await live_root_digests(session, exclude_purged=True)
    assert digest in live


async def test_live_root_digests_keeps_a_live_jobs_handle_only_root(
    session, users
) -> None:
    """471: a live batch job that failed before ingest has no phase row; its
    handle still names the tree readers serve, so the sweep must keep it."""
    root = "sha256:" + "d" * 64
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by=RUNNER,
            kind="harbor_run",
            status=RunStatus.FAILED,
            environment="gcpbatch",
            harbor_job_config={},
            external_ref=_handle(job_id, agent=root),
        )
    )
    await session.flush()

    assert root in await live_root_digests(session, exclude_purged=True)


async def test_sweep_delete_keeps_a_purged_root_a_live_handle_still_names(
    session, users, tmp_path
) -> None:
    storage = LocalFileStorage(tmp_path / "cas")
    stored = await storage.put_dir_layered(_tree(tmp_path / "tree", ("a.txt", b"a")))
    await _purged_job(session, uuid4(), output_digest=stored.digest)
    live_id = uuid4()
    session.add(
        JobSubmission(
            job_id=live_id,
            env=[],
            credentials=[],
            submitted_by=RUNNER,
            kind="harbor_run",
            status=RunStatus.FAILED,
            environment="gcpbatch",
            harbor_job_config={},
            external_ref=_handle(live_id, grader=stored.digest),
        )
    )
    await session.flush()

    report = await sweep_content_store(
        session, storage, delete=True, writers_stopped=True
    )

    assert report.deleted == []
    assert await storage.exists(stored.digest)


async def test_sweep_keeps_a_purged_root_another_live_row_still_names(
    session, users, tmp_path
) -> None:
    storage = LocalFileStorage(tmp_path / "cas")
    stored = await storage.put_dir_layered(_tree(tmp_path / "tree", ("a.txt", b"a")))
    job_id, other_id = uuid4(), uuid4()
    await _purged_job(session, job_id, output_digest=stored.digest)
    # A live job's own trial artifact snapshot happens to name the same tree.
    from ge_api.db.tables import Job, Trial
    from ge_core.models.market import CredentialSource

    session.add(
        JobSubmission(
            job_id=other_id,
            env=[],
            credentials=[],
            submitted_by=RUNNER,
            kind="harbor_run",
            status=RunStatus.SUCCEEDED,
            environment="docker",
            harbor_job_config={},
        )
    )
    await session.flush()
    session.add(Job(job_id=other_id, n_total_trials=1))
    session.add(
        Trial(
            trial_id=uuid4(),
            job_id=other_id,
            trial_name="t1",
            task_name="acme/unindexed",
            agent_name="antigravity-cli",
            submitted_by=RUNNER,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
            artifacts_digest=stored.digest,
        )
    )
    await session.flush()

    report = await sweep_content_store(
        session, storage, delete=True, writers_stopped=True
    )

    assert report.deleted == []
    assert await storage.exists(stored.digest)


async def test_sweep_deletes_a_purged_root_only_after_a_complete_scan(
    session, users, tmp_path
) -> None:
    """The root manifest is the only trace from a purged run to its leaves,
    so it goes last, and never on a pass `--limit` cut short."""
    storage = LocalFileStorage(tmp_path / "cas")
    stored = await storage.put_dir_layered(
        _tree(tmp_path / "tree", ("a.txt", b"a"), ("b.txt", b"b"))
    )
    await _purged_job(session, uuid4(), output_digest=stored.digest)

    truncated = await sweep_content_store(
        session, storage, limit=1, delete=True, writers_stopped=True
    )

    assert stored.digest not in truncated.deleted
    assert await storage.exists(stored.digest)

    complete = await sweep_content_store(
        session, storage, delete=True, writers_stopped=True
    )

    assert stored.digest in complete.deleted
    assert complete.deleted.index(stored.digest) == len(complete.deleted) - 1
    assert not await storage.exists(stored.digest)


async def test_sweep_dry_run_classifies_and_deletes_nothing(
    session, users, tmp_path
) -> None:
    storage = LocalFileStorage(tmp_path / "cas")
    shared_payload = b"shared between a purged run and a kept task"
    purged_tree = _tree(
        tmp_path / "purged",
        ("jobs/j/a.txt", b"purged run's own file"),
        ("jobs/j/shared.txt", shared_payload),
    )
    purged_only = await storage.put_dir_layered(purged_tree)
    task_bundle = await storage.put_dir_layered(
        _tree(tmp_path / "task", ("shared.txt", shared_payload))
    )
    garbage = await storage.put_bytes(b"never referenced by anything")

    from ge_core.layer_manifest import decode_layer_manifest

    entries = decode_layer_manifest(await storage.get_bytes(purged_only.digest))
    shared_leaf = next(e.digest for e in entries if e.path == "jobs/j/shared.txt")

    job_id = uuid4()
    await _purged_job(session, job_id, output_digest=purged_only.digest)
    await _task_with_bundle(
        session, name="kept-task", archive_digest=task_bundle.digest
    )

    report = await sweep_content_store(session, storage, delete=False)

    unreferenced = {item.digest: item for item in report.samples}
    assert purged_only.digest in unreferenced
    assert unreferenced[purged_only.digest].from_purged_run is True
    assert garbage.digest in unreferenced
    assert unreferenced[garbage.digest].from_purged_run is False
    # Referenced by the kept task's bundle too: never even reported as orphaned.
    assert shared_leaf not in unreferenced
    assert task_bundle.digest not in unreferenced
    assert report.from_purged_runs == 2 and report.unknown == 1
    assert report.deleted == []
    # Nothing was removed: every object this test stored is still there.
    for digest in (purged_only.digest, task_bundle.digest, garbage.digest):
        assert await storage.exists(digest)


async def test_sweep_delete_removes_a_purged_runs_orphans_and_keeps_a_shared_leaf(
    session, users, tmp_path
) -> None:
    storage = LocalFileStorage(tmp_path / "cas")
    shared_payload = b"shared between a purged run and a kept task"
    purged_tree = _tree(
        tmp_path / "purged",
        ("jobs/j/unique.txt", b"purged run's own unshared file"),
        ("jobs/j/shared.txt", shared_payload),
    )
    purged_only = await storage.put_dir_layered(purged_tree)
    task_bundle = await storage.put_dir_layered(
        _tree(tmp_path / "task", ("shared.txt", shared_payload))
    )
    garbage = await storage.put_bytes(b"never referenced by anything")

    from ge_core.layer_manifest import decode_layer_manifest

    entries = decode_layer_manifest(await storage.get_bytes(purged_only.digest))
    unique_leaf = next(e.digest for e in entries if e.path == "jobs/j/unique.txt")
    shared_leaf = next(e.digest for e in entries if e.path == "jobs/j/shared.txt")

    job_id = uuid4()
    await _purged_job(session, job_id, output_digest=purged_only.digest)
    await _task_with_bundle(
        session, name="kept-task", archive_digest=task_bundle.digest
    )

    report = await sweep_content_store(
        session, storage, delete=True, writers_stopped=True
    )

    assert purged_only.digest in report.deleted
    assert unique_leaf in report.deleted
    # Kept: another live row (the task bundle) still names this exact blob.
    assert shared_leaf not in report.deleted
    assert await storage.exists(shared_leaf)
    assert await storage.exists(task_bundle.digest)
    # Not traceable to a purged run's manifest, so this command leaves it --
    # the report still names it, for a human to judge separately.
    assert garbage.digest not in report.deleted
    assert await storage.exists(garbage.digest)
    assert not await storage.exists(purged_only.digest)
    assert not await storage.exists(unique_leaf)


async def test_the_sweep_drops_the_scan_verdict_of_what_it_deletes(
    session, users, tmp_path
) -> None:
    """A clean scan verdict lives only as long as its object: deleting a purged run's
    leaf drops its verdict, and a verdict never keeps an object alive."""
    from ge_api.services.upload_secrets import clean_digests, record_clean
    from ge_core.layer_manifest import decode_layer_manifest

    storage = LocalFileStorage(tmp_path / "cas")
    tree = await storage.put_dir_layered(
        _tree(tmp_path / "purged", ("jobs/j/run.log", b"a purged run's own log"))
    )
    other = await storage.put_bytes(b"bytes an import scanned, named by no run")
    entries = decode_layer_manifest(await storage.get_bytes(tree.digest))
    [leaf] = [entry.digest for entry in entries if not entry.directory]
    await _purged_job(session, uuid4(), output_digest=tree.digest)
    await record_clean(session, [leaf, other.digest])

    report = await sweep_content_store(
        session, storage, delete=True, writers_stopped=True
    )

    assert leaf in report.deleted
    assert other.digest not in report.deleted
    assert await clean_digests(session, [leaf, other.digest]) == {other.digest}


async def test_sweep_respects_limit(session, users, tmp_path) -> None:
    storage = LocalFileStorage(tmp_path / "cas")
    await storage.put_bytes(b"one")
    await storage.put_bytes(b"two")
    await storage.put_bytes(b"three")

    report = await sweep_content_store(session, storage, limit=2)

    assert report.scanned == 2


async def test_a_purged_jobs_roots_come_from_its_handle_when_ingest_never_ran(
    session, users, tmp_path
) -> None:
    """A batch job that failed before ingest has no phase row; its handle
    still names the trees the VM shipped (Codex)."""
    job_id = uuid4()
    root = "sha256:" + "c" * 64
    session.add(
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by=RUNNER,
            kind="harbor_run",
            status=RunStatus.FAILED,
            environment="gcpbatch",
            harbor_job_config={},
            purged_at=datetime.now(UTC),
            external_ref=_handle(job_id, agent=root),
        )
    )
    await session.flush()

    assert await purged_job_manifest_digests(session, job_id) == [root]


async def test_delete_is_refused_while_a_run_is_live(session, users, tmp_path) -> None:
    """A live run may publish a tree that reuses a purged digest (Codex)."""
    storage = LocalFileStorage(tmp_path / "cas")
    session.add(
        JobSubmission(
            job_id=uuid4(),
            env=[],
            credentials=[],
            submitted_by=RUNNER,
            kind="harbor_run",
            status=RunStatus.RUNNING,
            environment="docker",
            harbor_job_config={},
        )
    )
    await session.flush()

    with pytest.raises(SweepRefused, match="1 run"):
        await sweep_content_store(session, storage, delete=True, writers_stopped=True)
    # A dry run still reports.
    assert (await sweep_content_store(session, storage)).scanned == 0


async def test_an_oversized_live_object_is_never_read_as_a_manifest(
    session, users, tmp_path, monkeypatch
) -> None:
    """A live archive is protected by its root alone; it is not downloaded (Codex)."""
    storage = LocalFileStorage(tmp_path / "cas")
    archive = await storage.put_bytes(b"x" * 1024)
    await _task_with_bundle(session, name="big", archive_digest=archive.digest)
    monkeypatch.setattr("ge_api.services.content_store_sweep.MAX_MANIFEST_BYTES", 512)
    reads: list[str] = []
    original = storage.get_bytes

    async def counting(digest: str) -> bytes:
        reads.append(digest)
        return await original(digest)

    monkeypatch.setattr(storage, "get_bytes", counting)

    report = await sweep_content_store(session, storage)

    assert report.referenced == 1
    assert reads == []


async def test_the_report_keeps_samples_not_the_inventory(
    session, users, tmp_path, monkeypatch
) -> None:
    """Counts cover every orphan; only a bounded sample is retained (Codex)."""
    storage = LocalFileStorage(tmp_path / "cas")
    monkeypatch.setattr("ge_api.services.content_store_sweep.REPORT_SAMPLE_SIZE", 2)
    for i in range(5):
        await storage.put_bytes(f"orphan {i}".encode())

    report = await sweep_content_store(session, storage)

    assert report.unknown == 5
    assert len(report.samples) == 2


@pytest.mark.parametrize("spelling", ["cas", "legacy_path"])
async def test_a_cli_snapshot_named_only_by_output_dir_is_kept(
    session, users, tmp_path, spelling
) -> None:
    """A CLI import's `output_dir` alone keeps its snapshot live, in the
    `cas:<digest>` form new rows write and the directory form older rows hold."""
    storage = LocalFileStorage(tmp_path / "cas")
    shared = b"a leaf a purged run and a CLI snapshot both hold"
    purged = await storage.put_dir_layered(
        _tree(tmp_path / "purged", ("jobs/j/shared.txt", shared))
    )
    retained = await storage.put_dir_layered(
        _tree(tmp_path / "retained", ("t1/shared.txt", shared))
    )
    from ge_core.layer_manifest import decode_layer_manifest

    shared_leaf = next(
        e.digest
        for e in decode_layer_manifest(await storage.get_bytes(purged.digest))
        if e.path == "jobs/j/shared.txt"
    )
    await _purged_job(session, uuid4(), output_digest=purged.digest)
    output_dir = (
        task_reference(retained.digest)
        if spelling == "cas"
        else "/srv/trial-artifacts/" + retained.digest.replace(":", "-")
    )
    session.add(
        JobSubmission(
            job_id=uuid4(),
            env=[],
            credentials=[],
            submitted_by=RUNNER,
            kind="harbor_run",
            status=RunStatus.SUCCEEDED,
            environment="docker",
            output_dir=output_dir,
            harbor_job_config={},
        )
    )
    await session.flush()

    report = await sweep_content_store(
        session, storage, delete=True, writers_stopped=True
    )

    assert retained.digest not in {sample.digest for sample in report.samples}
    assert shared_leaf not in report.deleted
    assert await storage.exists(shared_leaf)
    assert purged.digest in report.deleted


async def test_a_cli_imports_path_and_projection_roots_protect_their_leaves(
    session, users, tmp_path
) -> None:
    """A CLI import names its tree by `output_dir` path and by projection
    digests in `harbor_job_config`, not a digest column (Codex security)."""
    storage = LocalFileStorage(tmp_path / "cas")
    shared = b"a file a purged run and a CLI import both retained"
    purged = await storage.put_dir_layered(
        _tree(tmp_path / "purged", ("jobs/j/shared.txt", shared))
    )
    retained = await storage.put_dir_layered(
        _tree(tmp_path / "retained", ("t1/shared.txt", shared))
    )
    private = await storage.put_dir_layered(
        _tree(tmp_path / "private", ("t1/secret.txt", b"private evidence"))
    )
    from ge_core.layer_manifest import decode_layer_manifest

    shared_leaf = next(
        e.digest
        for e in decode_layer_manifest(await storage.get_bytes(purged.digest))
        if e.path == "jobs/j/shared.txt"
    )
    await _purged_job(session, uuid4(), output_digest=purged.digest)
    session.add(
        JobSubmission(
            job_id=uuid4(),
            env=[],
            credentials=[],
            submitted_by=RUNNER,
            kind="harbor_run",
            status=RunStatus.SUCCEEDED,
            environment="docker",
            output_dir="/srv/trial-artifacts/" + retained.digest.replace(":", "-"),
            harbor_job_config={
                "_cli_evidence_projection": {
                    "private_snapshot_digest": private.digest,
                    "public_snapshot_digest": retained.digest,
                }
            },
        )
    )
    await session.flush()

    report = await sweep_content_store(
        session, storage, delete=True, writers_stopped=True
    )

    assert shared_leaf not in report.deleted
    assert await storage.exists(shared_leaf)
    assert (
        private.digest not in report.deleted and retained.digest not in report.deleted
    )
    assert purged.digest in report.deleted


async def test_the_sweep_never_walks_the_batch_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#710: the batch bucket's `sha256/` copy is gone and nothing writes trees there,
    so a GCP Batch estate adds no store; the sweep walks only the default CAS."""
    from unittest.mock import Mock

    from ge_api.services.content_store_sweep import configured_content_stores
    from ge_core.config import Settings, StorageSettings

    monkeypatch.setattr(
        "ge_core.gcp_batch.credentials.worker_credentials", lambda _: object()
    )
    client = Mock()
    monkeypatch.setattr("google.cloud.storage.Client", Mock(return_value=client))
    settings = Settings(
        storage=StorageSettings(http_pool_size=1000),
        gcpbatch={
            "project": "project",
            "bucket": "project-batch",
            "worker_service_account": "ge-batch-worker@project.iam.gserviceaccount.com",
        },
    )

    names = [name async for name, _ in configured_content_stores(settings, Mock())]

    assert names == ["default"]
    client.bucket.assert_not_called()


def _report_row(manifest_digest: str, status: str = "ready") -> Analysis:
    """A live analysis whose report is *manifest_digest*, as `store_report` files it."""
    ready = status == "ready"
    return Analysis(
        target_kind="jobs",
        producer="run-analysis@0.4.0",
        submitted_by=RUNNER,
        status=status,
        manifest_digest=manifest_digest if ready else None,
        file_count=1 if ready else None,
        unpacked_bytes=1 if ready else None,
    )


async def test_sweep_delete_frees_a_deleted_analysiss_report_and_keeps_a_shared_leaf(
    session, users, tmp_path
) -> None:
    """A deleted analysis's own files go; a page a live report shares stays."""
    storage = LocalFileStorage(tmp_path / "cas")
    shared = b"## Summary\nshared by two reports\n"
    deleted = await storage.put_dir_layered(
        _tree(
            tmp_path / "gone",
            ("index.md", b"only the deleted report"),
            ("summary.md", shared),
        )
    )
    live = await storage.put_dir_layered(
        _tree(tmp_path / "live", ("summary.md", shared))
    )
    from ge_core.layer_manifest import decode_layer_manifest

    entries = decode_layer_manifest(await storage.get_bytes(deleted.digest))
    own = next(e.digest for e in entries if e.path == "index.md")
    kept = next(e.digest for e in entries if e.path == "summary.md")
    session.add(DeletedAnalysisTree(manifest_digest=deleted.digest))
    session.add(_report_row(live.digest))
    await session.flush()

    report = await sweep_content_store(
        session, storage, delete=True, writers_stopped=True
    )

    assert {deleted.digest, own} <= set(report.deleted)
    assert await storage.exists(kept)
    assert await storage.exists(live.digest)
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(DeletedAnalysisTree)
        )
        == 0
    )


async def test_a_delete_recorded_during_the_sweep_waits_for_the_next_one(
    session, users, tmp_path
) -> None:
    """Security review: clearing every row after the scan would drop a root recorded
    mid-sweep that this pass never read, leaving its files unreclaimable."""
    storage = LocalFileStorage(tmp_path / "cas")
    first = await storage.put_dir_layered(
        _tree(tmp_path / "a", ("a.md", b"first report"))
    )
    late = "sha256:" + "e" * 64
    session.add(DeletedAnalysisTree(manifest_digest=first.digest))
    await session.flush()
    scan = storage.iter_digests

    async def recording_midway():  # noqa: ANN202
        """List the store as usual, recording another delete once the scan began."""
        session.add(DeletedAnalysisTree(manifest_digest=late))
        await session.flush()
        async for digest in scan():
            yield digest

    storage.iter_digests = recording_midway  # type: ignore[method-assign]

    await sweep_content_store(session, storage, delete=True, writers_stopped=True)

    left = list(await session.scalars(sa.select(DeletedAnalysisTree.manifest_digest)))
    assert left == [late]


async def test_delete_is_refused_while_an_analysis_is_queued(
    session, users, tmp_path
) -> None:
    """A report filed mid-sweep may reuse a leaf the sweep is about to delete."""
    storage = LocalFileStorage(tmp_path / "cas")
    session.add(_report_row("", status="queued"))
    await session.flush()

    with pytest.raises(SweepRefused, match="1 run"):
        await sweep_content_store(session, storage, delete=True, writers_stopped=True)


async def test_a_renewed_tombstone_survives_the_sweep(session, users, tmp_path) -> None:
    """Deleting the last report sharing a root mid-scan preserves its cleanup marker."""
    storage = LocalFileStorage(tmp_path / "cas")
    tree = await storage.put_dir_layered(
        _tree(tmp_path / "shared-report", ("summary.md", b"shared report"))
    )
    session.add(DeletedAnalysisTree(manifest_digest=tree.digest))
    session.add(_report_row(tree.digest))
    await session.flush()
    scan = storage.iter_digests

    async def renew_midway():
        """Renew the shared root after this sweep decided it was still reachable."""
        await session.execute(sa.delete(Analysis))
        await session.execute(
            sa.update(DeletedAnalysisTree).values(deleted_at=sa.func.clock_timestamp())
        )
        async for digest in scan():
            yield digest

    storage.iter_digests = renew_midway
    await sweep_content_store(session, storage, delete=True, writers_stopped=True)

    assert (
        await session.scalar(sa.select(DeletedAnalysisTree.manifest_digest))
        == tree.digest
    )
    assert await storage.exists(tree.digest)
    await sweep_content_store(session, storage, delete=True, writers_stopped=True)
    assert not await storage.exists(tree.digest)


async def test_destructive_sweep_requires_stopped_writer_confirmation() -> None:
    """Even an idle database cannot prove that uploads have stopped across stacks."""
    from unittest.mock import Mock

    session, storage = Mock(), Mock()
    with pytest.raises(SweepRefused, match="writers"):
        await sweep_content_store(session, storage, delete=True)
    assert not session.mock_calls and not storage.mock_calls


async def test_cli_refuses_delete_without_writer_confirmation(
    monkeypatch, capsys
) -> None:
    """The destructive CLI refuses before connecting to any configured store."""
    from ge_api import cli

    def unexpected_settings():
        """The refusal must happen before configuring a database or storage client."""
        raise AssertionError("connected before confirming maintenance")

    monkeypatch.setattr(cli, "get_settings", unexpected_settings)
    args = cli.build_parser().parse_args(["content-store-sweep", "--delete"])
    assert await cli._run_content_store_sweep(args) == 2
    assert "--writers-stopped" in capsys.readouterr().err


@pytest.mark.parametrize("destructive", [False, True])
async def test_cli_preserves_dry_run_and_accepts_confirmed_maintenance(
    monkeypatch, session, tmp_path, destructive
) -> None:
    """The real CLI forwards maintenance confirmation, while dry runs need none."""
    from contextlib import asynccontextmanager

    from ge_api import cli

    storage = LocalFileStorage(tmp_path / "cas")

    @asynccontextmanager
    async def scope():
        """Use this test's isolated transaction."""
        yield session

    async def stores(settings, default):
        """Visit one local CAS with no publishers."""
        yield "default", storage

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "get_settings", lambda: None)
    monkeypatch.setattr(cli, "build_object_storage", lambda _: storage)
    monkeypatch.setattr(cli, "configured_content_stores", stores)
    flags = ["--delete", "--writers-stopped"] if destructive else []
    args = cli.build_parser().parse_args(["content-store-sweep", *flags])
    assert await cli._run_content_store_sweep(args) == 0


async def test_deleted_report_root_already_owned_as_leaf_is_expanded(
    session, users, tmp_path
) -> None:
    """A manifest stored inside another tree still owns its own report children."""
    from ge_core.layer_manifest import decode_layer_manifest

    storage = LocalFileStorage(tmp_path / "cas")
    deleted = await storage.put_dir_layered(
        _tree(tmp_path / "report", ("index.md", b"deleted report content"))
    )
    manifest = await storage.get_bytes(deleted.digest)
    child = decode_layer_manifest(manifest)[0].digest
    enclosing = await storage.put_dir_layered(
        _tree(tmp_path / "job", ("report-manifest.json", manifest))
    )
    await _purged_job(session, uuid4(), output_digest=enclosing.digest)
    session.add(DeletedAnalysisTree(manifest_digest=deleted.digest))
    await session.flush()

    report = await sweep_content_store(
        session, storage, delete=True, writers_stopped=True
    )

    assert {enclosing.digest, deleted.digest, child} <= set(report.deleted)
    assert not await storage.exists(child)
    assert await session.get(DeletedAnalysisTree, deleted.digest) is None
