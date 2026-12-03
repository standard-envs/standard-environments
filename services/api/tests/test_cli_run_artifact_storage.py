"""Durable snapshots for accepted historical Harbor trials."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import tarfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from row_shape_support import unset_required
from sqlalchemy.ext.asyncio import AsyncSession

import ge_api.services.cli_run_artifact_storage as artifact_storage
import ge_api.services.trial_artifacts as trial_artifacts
from ge_api.db.tables import JobSubmission, Trial
from ge_api.services.cli_evidence_policy import PROJECTION_KEY
from ge_api.services.cli_run_artifact_storage import (
    StoredCliTrialArtifacts,
    store_cli_trial_artifacts,
)
from ge_api.services.cli_run_artifacts import _artifact_digest
from ge_api.services.cli_run_import import (
    CliRunArtifactError,
    CliRunImportConflict,
    _preserve_artifacts,
    _recover_snapshot_files,
    attach_stored_cli_artifacts,
)
from ge_api.services.run_outputs import StoredTree
from ge_api.services.trial_artifacts import (
    ResolvedTrialArtifacts,
    _archive_members,
    _Entry,
    list_artifacts,
)
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import bundle_path, task_reference
from ge_core.layer_manifest import (
    LayerEntry,
    decode_layer_manifest,
    digest_bytes,
    encode_layer_manifest,
    read_layer_manifest,
    tree_entries,
)
from ge_core.live_trajectory import (
    LiveStreamMeta,
    LiveStreamState,
    make_stream_ref,
    write_authoritative,
    write_meta,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import StoredObject
from ge_core.storage_stream import read_entry


class _ManifestOnlyStorage(LocalFileStorage):
    """A local-identity storage fake that keeps only content-addressed manifests."""

    def __init__(self, root: Path) -> None:
        """Create the namespace used by protected-evidence provenance."""
        super().__init__(root)
        self.manifests: dict[str, bytes] = {}

    def seed_manifest(self, payload: bytes) -> str:
        """Store exact bytes under their own digest for manifest-read cases."""
        digest = digest_bytes(payload)
        self.manifests[digest] = payload
        return digest

    async def put_dir_layered(
        self, source: Path, *, resolve_links: bool = False
    ) -> StoredObject:
        """Record a real layered manifest while mocking its object I/O."""
        del resolve_links
        payload = encode_layer_manifest(tree_entries(source))
        digest = self.seed_manifest(payload)
        return StoredObject(digest=digest, size_bytes=len(payload))

    async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
        """Read the stored manifest prefix or report a missing object."""
        try:
            return self.manifests[digest][:max_bytes]
        except KeyError as exc:
            raise FileNotFoundError(digest) from exc


class _UnavailableManifestStorage(_ManifestOnlyStorage):
    """Raise a storage outage at the object-store boundary."""

    async def put_dir_layered(
        self, source: Path, *, resolve_links: bool = False
    ) -> StoredObject:
        """Model an object-store upload that cannot reach its backend."""
        del source, resolve_links
        raise OSError("object store unavailable")


class _TransientArtifactSession:
    """Return complete projected ORM rows without opening a database."""

    def __init__(self, job: JobSubmission | None, trial: Trial | None) -> None:
        """Keep the rows keyed by their mapped type."""
        self.rows = {JobSubmission: job, Trial: trial}
        self.flush_count = 0

    async def get(
        self, model: type[JobSubmission] | type[Trial], row_id: UUID
    ) -> JobSubmission | Trial | None:
        """Return the requested transient row when its primary key matches."""
        row = self.rows[model]
        if isinstance(row, JobSubmission) and model is JobSubmission:
            return row if row.job_id == row_id else None
        if isinstance(row, Trial) and model is Trial:
            return row if row.trial_id == row_id else None
        return None

    async def flush(self) -> None:
        """Count the transaction boundary without persisting the rows."""
        self.flush_count += 1


def _artifact_owner_rows(
    *,
    job_id: UUID | None = None,
    trial_id: UUID | None = None,
    output_dir: str | None = None,
    artifacts_digest: str | None = None,
    harbor_job_config: dict[str, Any] | None = None,
) -> tuple[JobSubmission, Trial]:
    """Build transient job and trial rows with the production required fields."""
    job_id = job_id or uuid4()
    trial_id = trial_id or uuid4()
    job = JobSubmission(
        job_id=job_id,
        kind="harbor_run",
        status=RunStatus.SUCCEEDED,
        terminal_status=RunStatus.SUCCEEDED,
        orchestration="external",
        submitted_by="owner",
        finished_at=datetime(2026, 12, 3, tzinfo=UTC),
        output_dir=output_dir,
        harbor_job_config=harbor_job_config or {},
    )
    trial = Trial(
        trial_id=trial_id,
        job_id=job_id,
        trial_name="task-a__trial",
        task_name="task-a",
        agent_name="codex",
        credential_source=CredentialSource.UNKNOWN,
        artifacts_digest=artifacts_digest,
        finished_at=datetime(2026, 12, 3, tzinfo=UTC),
        harbor_payload={},
    )
    assert unset_required(job) == []
    assert unset_required(trial) == []
    return job, trial


def _protected_source_tree(root: Path) -> tuple[Path, Path, str, str]:
    """Write complete bounded source evidence for a protected real-agent import."""
    source_job = root / "source-job"
    source_trial = source_job / "task-a__trial"
    (source_trial / "agent").mkdir(parents=True)
    (source_trial / "verifier").mkdir()
    (source_trial / "result.json").write_text(
        json.dumps({"verifier_result": {"rewards": {"reward": 0.75}}})
    )
    (source_trial / "lock.json").write_text('{"task": {"digest": "task"}}\n')
    (source_trial / "agent/trajectory.json").write_text('{"steps": []}\n')
    (source_trial / "agent/codex.txt").write_text("completed\n")
    source_job_result = source_job / "result.json"
    source_job_result.write_text('{"trials": []}\n')
    return (
        source_job,
        source_trial,
        _artifact_digest(source_trial / "result.json", source_trial / "lock.json"),
        digest_bytes(source_job_result.read_bytes()),
    )


async def _preserve_protected_artifacts(
    session: _TransientArtifactSession,
    job: JobSubmission,
    trial: Trial,
    *,
    source_job_dir: Path,
    source_trial_dir: Path,
    expected_trial_digest: str,
    expected_job_digest: str,
    storage: LocalFileStorage,
    snapshot_root: Path,
) -> bool:
    """Run protected retention through the mocked database and storage ports."""
    return await _preserve_artifacts(
        cast(AsyncSession, session),
        job_id=job.job_id,
        trial_id=trial.trial_id,
        trial_name=trial.trial_name,
        source_job_dir=source_job_dir,
        source_trial_dir=source_trial_dir,
        evidence_policy="numeric-grading-v1",
        evidence_role="real_agent",
        agent_name="codex",
        expected_trial_digest=expected_trial_digest,
        expected_job_digest=expected_job_digest,
        storage=storage,
        snapshot_root=snapshot_root,
    )


def _write_source(root: Path) -> tuple[Path, Path, str]:
    job = root / "source-job"
    trial_name = "task-a__trial"
    trial = job / trial_name
    (trial / "agent").mkdir(parents=True)
    (trial / "verifier").mkdir()
    (trial / "artifacts").mkdir()
    (trial / "agent/trajectory.json").write_text('{"steps": []}\n')
    (trial / "agent/codex.txt").write_text("completed\n")
    (trial / "verifier/reward.json").write_text('{"reward": 1.0}\n')
    (trial / "verifier/reward-details.json").write_text(
        '{"criteria": [{"name": "correct", "reward": 1.0}]}\n'
    )
    (trial / "artifacts/manifest.json").write_text("[]\n")
    (trial / "result.json").write_text('{"id": "trial"}\n')
    (job / "job.log").write_text("historical harbor log\n")
    # Retained CLI jobs are commonly group-writable. The served snapshot must
    # not inherit that mode because the trace reader deliberately rejects it.
    (trial / "agent/trajectory.json").chmod(0o664)
    return job, trial, trial_name


async def _stored_entries(
    storage: LocalFileStorage, stored: StoredCliTrialArtifacts
) -> dict[str, LayerEntry]:
    """The stored snapshot's manifest entries by path: the only copy kept."""
    raw = await read_layer_manifest(storage, stored.snapshot_digest)
    return {entry.path: entry for entry in decode_layer_manifest(raw)}


async def _stored_bytes(
    storage: LocalFileStorage, stored: StoredCliTrialArtifacts, path: str
) -> bytes:
    """One file of the stored snapshot, verified against its digest."""
    entries = await _stored_entries(storage, stored)
    return await read_entry(storage, entries[path], cap=64 * 1024 * 1024)


def _files_of(root: Path) -> dict[str, str]:
    """A test tree's files and sha256 hex digests, as a snapshot manifest lists them."""
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _stored_like(
    new: Path, snapshot_digest: str, trial_digest: str
) -> StoredCliTrialArtifacts:
    """What `store_cli_trial_artifacts` records for the staged tree *new*."""
    files = _files_of(new)
    return StoredCliTrialArtifacts(
        snapshot_digest=snapshot_digest,
        trial_digest=trial_digest,
        output_dir=new,
        snapshot_files=files,
        historical_aggregate_details=frozenset(
            name
            for name in files
            if name.endswith("/verifier/reward-details.json")
            and artifact_storage._is_historical_aggregate_details(new / name)
        ),
        historical_aggregate_payloads=artifact_storage._aggregate_payloads(new, files),
    )


def _archive_entry(root: Path, members: list[tarfile.TarInfo]) -> _Entry:
    root.mkdir(mode=0o700)
    archive_path = root / "output.tar.gz"
    with tarfile.open(archive_path, "w:gz", format=tarfile.PAX_FORMAT) as archive:
        for member in members:
            payload = b"x" if member.isfile() else None
            archive.addfile(
                member, io.BytesIO(payload) if payload is not None else None
            )
    archive_path.chmod(0o600)
    return _Entry(
        name=archive_path.name,
        kind="output-archive",
        root=root,
        segments=(),
        filename=archive_path.name,
    )


def test_archive_listing_counts_non_file_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directories = []
    for index in range(3):
        member = tarfile.TarInfo(f"directory-{index}/")
        member.type = tarfile.DIRTYPE
        directories.append(member)
    file_member = tarfile.TarInfo("answer.txt")
    file_member.size = 1
    entry = _archive_entry(tmp_path / "archive", [*directories, file_member])
    monkeypatch.setattr(trial_artifacts, "MAX_OUTPUT_MEMBERS", 2)

    assert _archive_members(entry) is None


def test_archive_listing_bounds_decompressed_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    long_name = tarfile.TarInfo("directory/" + "x" * 5000)
    long_name.type = tarfile.DIRTYPE
    entry = _archive_entry(tmp_path / "archive", [long_name])
    monkeypatch.setattr(trial_artifacts, "MAX_OUTPUT_ARCHIVE_HEADER_BYTES", 512)

    assert _archive_members(entry) is None


@pytest.mark.asyncio
async def test_store_cli_trial_artifacts_uploads_the_complete_snapshot_and_keeps_none(
    tmp_path: Path,
) -> None:
    """Store cli trial artifacts uploads the complete snapshot and keeps none."""
    source_job, source_trial, trial_name = _write_source(tmp_path)
    storage = LocalFileStorage(tmp_path / "object-store")
    cache = tmp_path / "artifact-cache"

    first = await store_cli_trial_artifacts(
        storage,
        cache,
        projected_job_id=uuid4(),
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )
    second = await store_cli_trial_artifacts(
        storage,
        cache,
        projected_job_id=uuid4(),
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )

    assert first.snapshot_digest == second.snapshot_digest
    assert first.trial_digest == second.trial_digest
    assert first.snapshot_digest != first.trial_digest
    assert first.output_dir == second.output_dir
    assert first.output_dir == task_reference(first.snapshot_digest)
    # Store-nothing: the bucket is the only copy; no cache tree is written.
    assert not cache.exists()
    assert first.snapshot_files == await _recover_snapshot_files(
        str(first.output_dir), storage=storage
    )
    entries = await _stored_entries(storage, first)
    for name in (
        "agent/trajectory.json",
        "agent/codex.txt",
        "verifier/reward.json",
        "verifier/reward-details.json",
        "artifacts/manifest.json",
        "result.json",
    ):
        assert f"{trial_name}/{name}" in entries
    harbor_log = await _stored_bytes(storage, first, "harbor.log")
    assert harbor_log == b"historical harbor log\n"
    listed = list_artifacts(
        ResolvedTrialArtifacts(
            trial_id=uuid4(),
            trial_dir=PurePosixPath(trial_name),
            job_dir=PurePosixPath("."),
            agent_name="codex",
            tree=StoredTree(storage, entries),
        )
    )
    assert {artifact.name for artifact in listed} == {
        "agent/codex.txt",
        "agent/trajectory.json",
        "harbor.log",
        "verifier/reward-details.json",
    }


@pytest.mark.asyncio
async def test_store_cli_trial_artifacts_rebinds_live_stream_identity(
    tmp_path: Path,
) -> None:
    """Store cli trial artifacts rebinds live stream identity."""
    source_job, source_trial, trial_name = _write_source(tmp_path)
    source_ref = make_stream_ref(uuid4(), trial_name)
    trajectory = {"schema_version": "ATIF-v1.7", "steps": []}
    write_authoritative(source_trial, trajectory, stream_ref=source_ref)
    write_meta(
        source_trial,
        LiveStreamMeta(
            stream_ref=source_ref,
            trial_name=trial_name,
            agent_name="codex",
            state=LiveStreamState.COMPLETE,
        ),
    )
    projected_job_id = uuid4()

    storage = LocalFileStorage(tmp_path / "object-store")
    stored = await store_cli_trial_artifacts(
        storage,
        tmp_path / "artifact-cache",
        projected_job_id=projected_job_id,
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )

    projected_ref = make_stream_ref(projected_job_id, trial_name)
    live = f"{trial_name}/.ge-live"
    meta = json.loads(await _stored_bytes(storage, stored, f"{live}/meta.json"))
    authoritative = json.loads(
        await _stored_bytes(storage, stored, f"{live}/trajectory.json")
    )
    assert meta["stream_ref"] == projected_ref
    assert authoritative == {"stream_ref": projected_ref, "trajectory": trajectory}


@pytest.mark.asyncio
async def test_store_snapshot_file_limit_matches_the_layer_manifest(
    tmp_path: Path,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    storage = LocalFileStorage(tmp_path / "object-store")
    cache = tmp_path / "artifact-cache"
    stored = await store_cli_trial_artifacts(
        storage,
        cache,
        projected_job_id=uuid4(),
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )
    manifest = decode_layer_manifest(await storage.get_bytes(stored.snapshot_digest))

    exact = await store_cli_trial_artifacts(
        storage,
        cache,
        projected_job_id=uuid4(),
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
        max_snapshot_files=len(manifest),
    )
    assert exact.snapshot_digest == stored.snapshot_digest

    with pytest.raises(ValueError, match="configured limits"):
        await store_cli_trial_artifacts(
            storage,
            cache,
            projected_job_id=uuid4(),
            trial_name=trial_name,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
            max_snapshot_files=len(manifest) - 1,
        )


@pytest.mark.asyncio
async def test_store_cli_trial_artifacts_stops_before_copying_oversized_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    existing_bytes = sum(
        path.lstat().st_size
        for path in source_trial.rglob("*")
        if path.is_file() and not path.is_symlink()
    )
    oversized = source_trial / "zz-oversized.bin"
    oversized.write_bytes(b"x" * 4096)
    copyfile = artifact_storage.shutil.copyfile

    def guarded_copy(source, target, *, follow_symlinks=True):
        if Path(source) == oversized:
            pytest.fail("oversized source was copied before the limit refusal")
        return copyfile(source, target, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(artifact_storage.shutil, "copyfile", guarded_copy)
    with pytest.raises(ValueError, match="snapshot exceeds configured limits"):
        await store_cli_trial_artifacts(
            LocalFileStorage(tmp_path / "object-store"),
            tmp_path / "artifact-cache",
            projected_job_id=uuid4(),
            trial_name=trial_name,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
            max_snapshot_bytes=existing_bytes,
        )


@pytest.mark.asyncio
async def test_store_cli_trial_artifacts_preserves_symlinks_without_dereferencing(
    tmp_path: Path,
) -> None:
    """Store cli trial artifacts preserves symlinks without dereferencing."""
    source_job, source_trial, trial_name = _write_source(tmp_path)
    outside = tmp_path / "secret.txt"
    outside.write_text("must not enter snapshot\n")
    outside_dir = tmp_path / "private"
    outside_dir.mkdir()
    (outside_dir / "token").write_text("directory target secret\n")
    (source_trial / "agent/absolute-escape").symlink_to(outside)
    (source_trial / "agent/directory-escape").symlink_to(
        outside_dir, target_is_directory=True
    )
    (source_trial / "artifacts/relative-escape").symlink_to("../../../secret.txt")

    storage = LocalFileStorage(tmp_path / "object-store")
    stored = await store_cli_trial_artifacts(
        storage,
        tmp_path / "artifact-cache",
        projected_job_id=uuid4(),
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )

    entries = await _stored_entries(storage, stored)
    assert f"{trial_name}/agent/absolute-escape" not in entries
    assert f"{trial_name}/agent/directory-escape" not in entries
    assert f"{trial_name}/artifacts/relative-escape" not in entries
    stored_text = b"".join(
        [
            await _stored_bytes(storage, stored, path)
            for path, entry in entries.items()
            if not entry.directory
        ]
    )
    assert b"must not enter snapshot" not in stored_text
    retained = await _stored_bytes(
        storage, stored, f"{trial_name}/.ge-retained-symlinks.json"
    )
    assert json.loads(retained) == {
        "entries": [
            {
                "path": "agent/absolute-escape",
                "target": str(outside),
            },
            {
                "path": "agent/directory-escape",
                "target": str(outside_dir),
            },
            {
                "path": "artifacts/relative-escape",
                "target": "../../../secret.txt",
            },
        ],
        "schema_version": "ge.retained-symlinks/v1",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "evidence_path",
    [
        "result.json",
        "lock.json",
        "analysis.json",
        "artifacts/analysis.json",
        "agent/trajectory.json",
        "verifier/reward-errors.json",
        "steps/render/verifier/reward-details.json",
        "steps/render/verifier/reward-errors.json",
    ],
)
async def test_store_cli_trial_artifacts_refuses_symlinked_read_evidence(
    tmp_path: Path,
    evidence_path: str,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    evidence = source_trial / evidence_path
    evidence.parent.mkdir(parents=True, exist_ok=True)
    if evidence.exists():
        evidence.unlink()
    outside = tmp_path / "outside-evidence.json"
    outside.write_text("{}\n")
    evidence.symlink_to(outside)

    with pytest.raises(ValueError, match="evidence must be a regular path"):
        await store_cli_trial_artifacts(
            LocalFileStorage(tmp_path / "object-store"),
            tmp_path / "artifact-cache",
            projected_job_id=uuid4(),
            trial_name=trial_name,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "parent_path", ["steps", "steps/render", "steps/render/verifier"]
)
async def test_store_cli_trial_artifacts_refuses_symlinked_step_evidence_parent(
    tmp_path: Path,
    parent_path: str,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    outside = tmp_path / "outside-step"
    (outside / "render/verifier").mkdir(parents=True)
    (outside / "render/verifier/reward-details.json").write_text("{}\n")
    evidence_parent = source_trial / parent_path
    evidence_parent.parent.mkdir(parents=True, exist_ok=True)
    evidence_parent.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="evidence must be a regular path"):
        await store_cli_trial_artifacts(
            LocalFileStorage(tmp_path / "object-store"),
            tmp_path / "artifact-cache",
            projected_job_id=uuid4(),
            trial_name=trial_name,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
        )


@pytest.mark.asyncio
async def test_store_cli_trial_artifacts_still_refuses_special_files(
    tmp_path: Path,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    os.mkfifo(source_trial / "agent/events")

    with pytest.raises(ValueError, match="regular paths"):
        await store_cli_trial_artifacts(
            LocalFileStorage(tmp_path / "object-store"),
            tmp_path / "artifact-cache",
            projected_job_id=uuid4(),
            trial_name=trial_name,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
        )


@pytest.mark.asyncio
async def test_store_cli_trial_artifacts_refuses_reserved_manifest_symlink(
    tmp_path: Path,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_text("{}\n")
    (source_trial / ".ge-retained-symlinks.json").symlink_to(outside)

    with pytest.raises(ValueError, match="reserved path"):
        await store_cli_trial_artifacts(
            LocalFileStorage(tmp_path / "object-store"),
            tmp_path / "artifact-cache",
            projected_job_id=uuid4(),
            trial_name=trial_name,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
        )


@pytest.mark.asyncio
async def test_missing_reward_details_is_reconstructed_from_exact_result_rewards(
    tmp_path: Path,
) -> None:
    """Missing reward details is reconstructed from exact result rewards."""
    source_job, source_trial, trial_name = _write_source(tmp_path)
    (source_trial / "verifier/reward-details.json").unlink()
    (source_trial / "result.json").write_text(
        json.dumps({"verifier_result": {"rewards": {"reward": 0.75}}})
    )
    (source_trial / "verifier/reward.json").write_text('{"reward": 0.75}\n')

    storage = LocalFileStorage(tmp_path / "object-store")
    stored = await store_cli_trial_artifacts(
        storage,
        tmp_path / "artifact-cache",
        projected_job_id=uuid4(),
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )

    details = json.loads(
        await _stored_bytes(
            storage, stored, f"{trial_name}/verifier/reward-details.json"
        )
    )
    assert details == {
        "reward": {
            "criteria": [
                {
                    "description": (
                        "Exact aggregate retained from Harbor result.json; the "
                        "original verifier emitted no criterion-level sidecar."
                    ),
                    "id": "historical_aggregate:reward",
                    "name": "reward",
                    "reasoning": (
                        "Aggregate reconstruction only; no per-clause judge "
                        "reasoning was present in the retained trial."
                    ),
                    "value": 0.75,
                }
            ],
            "kind": "historical-aggregate",
            "score": 0.75,
            "source": "verifier_result.rewards",
        }
    }


@pytest.mark.asyncio
async def test_a_registered_details_file_blocks_the_aggregate_reconstruction(
    tmp_path: Path,
) -> None:
    """A registered details file blocks the aggregate reconstruction."""
    source_job, source_trial, trial_name = _write_source(tmp_path)
    (source_trial / "verifier/reward-details.json").unlink()
    (source_trial / "result.json").write_text(
        json.dumps({"verifier_result": {"rewards": {"reward": 0.5}}})
    )
    (source_trial / "verifier/reward.json").write_text('{"reward": 0.5}\n')
    # The shape AutomationBench's verifier writes (ticket 480).
    (source_trial / "verifier/assertion_results.json").write_text(
        json.dumps(
            [
                {
                    "type": "file_exists",
                    "passed": True,
                    "excluded": False,
                    "params": {"path": "/tmp/a"},
                },
                {
                    "type": "file_exists",
                    "passed": False,
                    "excluded": False,
                    "params": {"path": "/tmp/b"},
                },
            ]
        )
    )

    storage = LocalFileStorage(tmp_path / "object-store")
    stored = await store_cli_trial_artifacts(
        storage,
        tmp_path / "artifact-cache",
        projected_job_id=uuid4(),
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )

    entries = await _stored_entries(storage, stored)
    verifier = f"{trial_name}/verifier"
    assert f"{verifier}/reward-details.json" not in entries
    assert f"{verifier}/assertion_results.json" in entries


@pytest.mark.asyncio
async def test_boolean_reward_sidecar_matches_harbor_numeric_aggregate(
    tmp_path: Path,
) -> None:
    """Boolean reward sidecar matches harbor numeric aggregate."""
    source_job, source_trial, trial_name = _write_source(tmp_path)
    (source_trial / "verifier/reward-details.json").unlink()
    (source_trial / "result.json").write_text(
        json.dumps({"verifier_result": {"rewards": {"all_pass": 0.0, "reward": 0.0}}})
    )
    (source_trial / "verifier/reward.json").write_text(
        '{"all_pass": false, "reward": 0.0}\n'
    )

    storage = LocalFileStorage(tmp_path / "object-store")
    stored = await store_cli_trial_artifacts(
        storage,
        tmp_path / "artifact-cache",
        projected_job_id=uuid4(),
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )

    details = json.loads(
        await _stored_bytes(
            storage, stored, f"{trial_name}/verifier/reward-details.json"
        )
    )
    assert details["all_pass"]["score"] == 0.0
    assert details["reward"]["score"] == 0.0


@pytest.mark.asyncio
async def test_boolean_reward_sidecar_still_rejects_a_numeric_disagreement(
    tmp_path: Path,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    (source_trial / "verifier/reward-details.json").unlink()
    (source_trial / "result.json").write_text(
        json.dumps({"verifier_result": {"rewards": {"all_pass": 0.0}}})
    )
    (source_trial / "verifier/reward.json").write_text('{"all_pass": true}\n')

    with pytest.raises(ValueError, match="reward.json disagrees"):
        await store_cli_trial_artifacts(
            LocalFileStorage(tmp_path / "object-store"),
            tmp_path / "artifact-cache",
            projected_job_id=uuid4(),
            trial_name=trial_name,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
        )


def test_attach_stored_artifacts_enriches_replay_without_changing_identity(
    tmp_path: Path,
) -> None:
    """Attach stored artifacts enriches replay without changing identity."""

    class Job:
        output_dir: str | None = None

    class Trial:
        artifacts_digest: str | None = None

    job = Job()
    trial = Trial()
    stored = StoredCliTrialArtifacts(
        snapshot_digest="sha256:" + "b" * 64,
        trial_digest="sha256:" + "a" * 64,
        output_dir=tmp_path / "snapshot",
    )

    assert attach_stored_cli_artifacts(job, trial, stored) is True
    assert trial.artifacts_digest == stored.trial_digest
    assert job.output_dir == str(stored.output_dir)
    assert attach_stored_cli_artifacts(job, trial, stored) is False

    changed = StoredCliTrialArtifacts(
        snapshot_digest="sha256:" + "c" * 64,
        trial_digest="sha256:" + "d" * 64,
        output_dir=tmp_path / "changed",
    )
    with pytest.raises(RuntimeError, match="artifact snapshot changed"):
        attach_stored_cli_artifacts(job, trial, changed)


def test_attach_allows_only_the_aggregate_details_snapshot_upgrade(
    tmp_path: Path,
) -> None:
    """Attach allows only the aggregate details snapshot upgrade."""
    old = tmp_path / "old"
    new = tmp_path / "new"
    (old / "trial/verifier").mkdir(parents=True)
    (old / "trial/result.json").write_text("{}\n")
    shutil.copytree(old, new)
    (new / "trial/verifier/reward-details.json").write_text(
        json.dumps(
            {
                "reward": {
                    "score": 1.0,
                    "kind": "historical-aggregate",
                    "source": "verifier_result.rewards",
                    "criteria": [
                        {
                            "id": "historical_aggregate:reward",
                            "value": 1.0,
                        }
                    ],
                }
            }
        )
    )

    job = type("Job", (), {"output_dir": str(old)})()
    trial = type("Trial", (), {"artifacts_digest": "sha256:" + "a" * 64})()
    stored = _stored_like(new, "sha256:" + "b" * 64, "sha256:" + "c" * 64)

    assert attach_stored_cli_artifacts(
        job, trial, stored, previous_snapshot_files=_files_of(old)
    )
    assert trial.artifacts_digest == stored.trial_digest
    assert job.output_dir == str(new)


def test_attach_refuses_an_unrelated_added_snapshot_file(tmp_path: Path) -> None:
    """A newly retained Harbor log cannot masquerade as the declared sidecar repair."""
    old = tmp_path / "old"
    (old / "trial").mkdir(parents=True)
    (old / "trial/result.json").write_text("{}\n")
    new = tmp_path / "new"
    shutil.copytree(old, new)
    (new / "harbor.log").write_text("new source log\n")

    job, trial = _artifact_owner_rows(
        output_dir=str(old), artifacts_digest="sha256:" + "a" * 64
    )
    stored = _stored_like(new, "sha256:" + "b" * 64, "sha256:" + "c" * 64)

    with pytest.raises(CliRunImportConflict, match="artifact snapshot changed"):
        attach_stored_cli_artifacts(
            job, trial, stored, previous_snapshot_files=_files_of(old)
        )

    assert job.output_dir == str(old)
    assert trial.artifacts_digest == "sha256:" + "a" * 64


def _synthetic_sidecar_snapshot(root: Path, *, with_assertions: bool = True) -> None:
    """An older full-evidence import: the whole tree was copied, so the grader's
    assertion_results.json sits beside a synthetic reward-details.json."""
    (root / "trial/verifier").mkdir(parents=True)
    (root / "trial/result.json").write_text(
        json.dumps({"verifier_result": {"rewards": {"reward": 0.5}}})
    )
    (root / "trial/verifier/reward.json").write_text('{"reward": 0.5}\n')
    if with_assertions:
        (root / "trial/verifier/assertion_results.json").write_text(
            json.dumps(
                [
                    {
                        "type": "file_exists",
                        "passed": True,
                        "excluded": False,
                        "params": {},
                    }
                ]
            )
        )
    # The pre-480 reconstruction: it ran whenever reward-details.json was absent.
    budget = artifact_storage._SnapshotBudget(1024 * 1024, 100)
    payload = artifact_storage.historical_aggregate_payload(root / "trial")
    assert payload is not None
    budget.reserve(size=len(payload.encode()))
    (root / "trial/verifier/reward-details.json").write_text(payload)


def test_attach_allows_a_registered_details_file_to_replace_the_synthetic_sidecar(
    tmp_path: Path,
) -> None:
    """Attach allows a registered details file to replace the synthetic sidecar."""
    old = tmp_path / "old"
    _synthetic_sidecar_snapshot(old)
    new = tmp_path / "new"
    shutil.copytree(old, new)
    (new / "trial/verifier/reward-details.json").unlink()  # 480: no longer written

    job = type("Job", (), {"output_dir": str(old)})()
    trial = type("Trial", (), {"artifacts_digest": "sha256:" + "a" * 64})()
    stored = _stored_like(new, "sha256:" + "b" * 64, "sha256:" + "c" * 64)

    assert attach_stored_cli_artifacts(
        job, trial, stored, previous_snapshot_files=_files_of(old)
    )
    assert job.output_dir == str(new)


@pytest.mark.parametrize(
    "drift",
    ["real-sidecar", "unregistered-file", "changed-result", "no-details-file"],
)
def test_attach_refuses_a_sidecar_removal_that_is_not_the_declared_repair(
    tmp_path: Path, drift: str
) -> None:
    """Attach refuses a sidecar removal that is not the declared repair."""
    old = tmp_path / "old"
    _synthetic_sidecar_snapshot(
        old, with_assertions=drift not in ("unregistered-file", "no-details-file")
    )
    if drift == "real-sidecar":
        (old / "trial/verifier/reward-details.json").write_text(
            '{"reward": {"score": 0.5, "criteria": [{"id": "a", "value": 0.5}]}}\n'
        )
    new = tmp_path / "new"
    shutil.copytree(old, new)
    (new / "trial/verifier/reward-details.json").unlink()
    if drift == "unregistered-file":
        (new / "trial/verifier/notes.json").write_text("[]\n")
    if drift == "changed-result":
        (new / "trial/result.json").write_text(
            json.dumps({"verifier_result": {"rewards": {"reward": 1.0}}})
        )

    job = type("Job", (), {"output_dir": str(old)})()
    trial = type("Trial", (), {"artifacts_digest": "sha256:" + "a" * 64})()
    stored = _stored_like(new, "sha256:" + "b" * 64, "sha256:" + "c" * 64)

    with pytest.raises(CliRunImportConflict):
        attach_stored_cli_artifacts(
            job, trial, stored, previous_snapshot_files=_files_of(old)
        )


@pytest.mark.asyncio
async def test_a_snapshot_known_by_its_manifest_authorizes_the_details_upgrade(
    tmp_path: Path,
) -> None:
    """A snapshot known by its manifest authorizes the details upgrade."""
    old = tmp_path / "old"
    (old / "trial/verifier").mkdir(parents=True)
    (old / "trial/result.json").write_text("{}\n")
    storage = LocalFileStorage(tmp_path / "object-store")
    uploaded = await storage.put_dir_layered(old)
    remote_path = f"/other-host/cache/{uploaded.digest.replace(':', '-')}"
    previous_files = await _recover_snapshot_files(remote_path, storage=storage)

    new = tmp_path / "new"
    shutil.copytree(old, new)
    (new / "trial/verifier/reward-details.json").write_text(
        json.dumps(
            {
                "reward": {
                    "score": 1.0,
                    "kind": "historical-aggregate",
                    "source": "verifier_result.rewards",
                    "criteria": [{"id": "historical_aggregate:reward", "value": 1.0}],
                }
            }
        )
    )
    new_files = _files_of(new)
    shutil.rmtree(new)
    job = type("Job", (), {"output_dir": remote_path})()
    trial = type("Trial", (), {"artifacts_digest": "sha256:" + "a" * 64})()
    stored = StoredCliTrialArtifacts(
        snapshot_digest="sha256:" + "b" * 64,
        trial_digest="sha256:" + "c" * 64,
        output_dir=new,
        snapshot_files=new_files,
        historical_aggregate_details=frozenset({"trial/verifier/reward-details.json"}),
    )

    assert previous_files is not None
    assert new_files is not None
    assert attach_stored_cli_artifacts(
        job,
        trial,
        stored,
        previous_snapshot_files=previous_files,
    )


def test_attach_normalizes_the_legacy_outer_snapshot_digest(tmp_path: Path) -> None:
    snapshot_digest = "sha256:" + "a" * 64
    trial_digest = "sha256:" + "b" * 64
    stored = StoredCliTrialArtifacts(
        snapshot_digest=snapshot_digest,
        trial_digest=trial_digest,
        output_dir=tmp_path / "snapshot",
    )
    job = type("Job", (), {"output_dir": str(tmp_path / "missing-cache")})()
    trial = type("Trial", (), {"artifacts_digest": snapshot_digest})()

    assert attach_stored_cli_artifacts(job, trial, stored) is True
    assert trial.artifacts_digest == trial_digest
    assert job.output_dir == str(stored.output_dir)


def test_attach_rejects_changed_outer_snapshot_with_same_trial_tree(
    tmp_path: Path,
) -> None:
    old_snapshot_digest = "sha256:" + "a" * 64
    new_snapshot_digest = "sha256:" + "b" * 64
    trial_digest = "sha256:" + "c" * 64
    old = bundle_path(tmp_path, old_snapshot_digest)
    new = bundle_path(tmp_path, new_snapshot_digest)
    (old / "trial").mkdir(parents=True)
    (new / "trial").mkdir(parents=True)
    (old / "trial/result.json").write_text("{}\n")
    (new / "trial/result.json").write_text("{}\n")
    (old / "harbor.log").write_text("original\n")
    (new / "harbor.log").write_text("changed\n")
    job = type("Job", (), {"output_dir": str(old)})()
    trial = type("Trial", (), {"artifacts_digest": trial_digest})()
    stored = StoredCliTrialArtifacts(
        snapshot_digest=new_snapshot_digest,
        trial_digest=trial_digest,
        output_dir=new,
    )

    with pytest.raises(RuntimeError, match="artifact snapshot changed"):
        attach_stored_cli_artifacts(job, trial, stored)


async def test_typed_call_copy_drift_is_rejected_before_upload(tmp_path, monkeypatch):
    from ge_core.harbor.attempt_outcome import collect_agent_model_call_evidence

    job, trial, name = _write_source(tmp_path)
    path = trial / "agent/trajectory.json"
    path.write_text(
        json.dumps({"steps": [{"source": "agent", "model_name": "openai/gpt-oss"}]})
    )
    _, digest = collect_agent_model_call_evidence(trial)
    original_copy = artifact_storage._copy_regular_tree

    def changed_copy(source, target, budget):
        original_copy(source, target, budget)
        (target / "agent/trajectory.json").write_text('{"steps": []}')

    monkeypatch.setattr(artifact_storage, "_copy_regular_tree", changed_copy)
    storage = LocalFileStorage(tmp_path / "objects")
    writes = []

    async def unexpected_write(*args, **kwargs):
        writes.append(args)
        raise AssertionError("storage must not be written")

    monkeypatch.setattr(storage, "put_dir_layered", unexpected_write)
    with pytest.raises(
        ValueError, match="typed model-call evidence changed during copy"
    ):
        await store_cli_trial_artifacts(
            storage,
            tmp_path / "cache",
            projected_job_id=uuid4(),
            trial_name=name,
            source_job_dir=job,
            source_trial_dir=trial,
            expected_trajectory_digest=digest,
        )
    assert writes == []


@pytest.mark.parametrize("changed_file", ["result.json", "lock.json"])
async def test_full_typed_rescue_pins_copied_trial_identity(
    tmp_path, monkeypatch, changed_file
):
    from ge_api.services.cli_run_artifacts import _artifact_digest
    from ge_core.harbor.attempt_outcome import collect_agent_model_call_evidence

    job, trial, name = _write_source(tmp_path)
    (trial / "lock.json").write_text('{"task":{"digest":"original"}}')
    (trial / "agent/trajectory.json").write_text(
        '{"steps":[{"source":"agent","model_name":"model"}]}'
    )
    expected = _artifact_digest(trial / "result.json", trial / "lock.json")
    _, trajectory_digest = collect_agent_model_call_evidence(trial)
    original_copy = artifact_storage._copy_regular_tree

    def drift(source, destination, budget):
        original_copy(source, destination, budget)
        if source == trial:
            (destination / changed_file).write_text('{"copied_drift":true}')

    monkeypatch.setattr(artifact_storage, "_copy_regular_tree", drift)
    store = LocalFileStorage(tmp_path / "objects")
    writes = []

    async def forbidden(*args):
        writes.append(True)
        raise AssertionError("no CAS expected")

    monkeypatch.setattr(store, "put_dir_layered", forbidden)
    with pytest.raises(ValueError, match="typed-call trial identity changed"):
        await store_cli_trial_artifacts(
            store,
            tmp_path / "cache",
            projected_job_id=uuid4(),
            trial_name=name,
            source_job_dir=job,
            source_trial_dir=trial,
            expected_trial_digest=expected,
            expected_trajectory_digest=trajectory_digest,
        )
    assert writes == []
    assert _artifact_digest(trial / "result.json", trial / "lock.json") == expected


async def test_unrelated_full_snapshot_retains_existing_digest_behavior(tmp_path):
    """Unrelated full snapshot retains existing digest behavior."""
    job, trial, name = _write_source(tmp_path)
    store = LocalFileStorage(tmp_path / "objects")
    stored = await store_cli_trial_artifacts(
        store,
        tmp_path / "cache",
        projected_job_id=uuid4(),
        trial_name=name,
        source_job_dir=job,
        source_trial_dir=trial,
        expected_trial_digest="sha256:" + "0" * 64,
    )
    assert (
        await _stored_bytes(store, stored, f"{name}/result.json")
        == (trial / "result.json").read_bytes()
    )


def test_protected_projection_keeps_the_mapped_log_name(tmp_path: Path) -> None:
    """cline-cli writes `agent/cline.txt`; a protected real-agent snapshot must
    retain that file, not look for `agent/cline-cli.txt` (CodeRabbit, 417)."""
    source = tmp_path / "source"
    trial = source / "task-a__trial"
    (trial / "agent").mkdir(parents=True)
    (trial / "agent/trajectory.json").write_text('{"steps": []}\n')
    (trial / "agent/cline.txt").write_text("completed\n")
    (trial / "result.json").write_text(
        json.dumps({"verifier_result": {"rewards": {"reward": 0.75}}})
    )
    staging = tmp_path / "staging"
    staging.mkdir()

    artifact_storage._protected_projection(
        staging, "task-a__trial", "real_agent", "cline-cli", None, source
    )

    assert (staging / "task-a__trial/agent/cline.txt").read_text() == "completed\n"


@pytest.mark.parametrize("role", ["real_agent", "analysis"])
def test_protected_projection_keeps_step_agent_evidence_only(tmp_path, role):
    """Only real-agent protected snapshots retain step trajectories and mapped logs."""
    source = tmp_path / "source"
    trial = source / "trial"
    for name in ("first", "second"):
        agent = trial / "steps" / name / "agent"
        agent.mkdir(parents=True)
        (agent / "trajectory.json").write_text('{"steps": []}')
        (agent / "cline.txt").write_text(name)
        verifier = agent.parent / "verifier"
        verifier.mkdir()
        (verifier / "test-stdout.txt").write_text("private judge text")
    (trial / "result.json").write_text(
        json.dumps({"verifier_result": {"rewards": {"reward": 0.5}}})
    )
    staging = tmp_path / "public"
    staging.mkdir()
    artifact_storage._protected_projection(
        staging,
        "trial",
        role,
        "cline-cli",
        {
            "checks": {
                name: {"outcome": "pass"}
                for name in ("reward_hacking", "task_specification")
            }
        },
        source,
    )
    for name in ("first", "second"):
        agent = staging / "trial/steps" / name / "agent"
        assert (agent / "trajectory.json").exists() is (role == "real_agent")
        if role == "real_agent":
            assert (agent / "cline.txt").read_text() == name
        assert not (agent.parent / "verifier/test-stdout.txt").exists()


@pytest.mark.asyncio
async def test_snapshot_manifest_read_failure_returns_no_baseline(
    tmp_path: Path,
) -> None:
    """A missing previous manifest returns no recovery baseline."""
    storage = _ManifestOnlyStorage(tmp_path / "objects")
    missing_digest = "sha256:" + "f" * 64

    assert (
        await _recover_snapshot_files(task_reference(missing_digest), storage=storage)
        is None
    )


@pytest.mark.asyncio
async def test_snapshot_manifest_decode_failure_returns_no_baseline(
    tmp_path: Path,
) -> None:
    """A digest-correct but malformed manifest cannot authorize a repair."""
    storage = _ManifestOnlyStorage(tmp_path / "objects")
    malformed_digest = storage.seed_manifest(b"not-a-layer-manifest")

    assert (
        await _recover_snapshot_files(task_reference(malformed_digest), storage=storage)
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_owner", ["job", "trial"])
async def test_artifact_preservation_refuses_an_incomplete_projected_owner(
    tmp_path: Path, missing_owner: str
) -> None:
    """A missing projected row prevents artifact storage and row flushing."""
    job, trial = _artifact_owner_rows()
    session = _TransientArtifactSession(
        job if missing_owner != "job" else None,
        trial if missing_owner != "trial" else None,
    )
    storage = _ManifestOnlyStorage(tmp_path / "objects")

    with pytest.raises(
        CliRunImportConflict, match="projected artifact owner is incomplete"
    ):
        await _preserve_artifacts(
            cast(AsyncSession, session),
            job_id=job.job_id,
            trial_id=trial.trial_id,
            trial_name=trial.trial_name,
            source_job_dir=tmp_path / "not-read-job",
            source_trial_dir=tmp_path / "not-read-trial",
            storage=storage,
            snapshot_root=tmp_path / "cache",
        )

    assert session.flush_count == 0
    assert storage.manifests == {}


@pytest.mark.asyncio
async def test_protected_artifact_preservation_records_projection_metadata(
    tmp_path: Path,
) -> None:
    """Initial protected retention records public and private snapshot identity."""
    job, trial = _artifact_owner_rows()
    session = _TransientArtifactSession(job, trial)
    source_job, source_trial, trial_digest, job_digest = _protected_source_tree(
        tmp_path
    )
    storage = _ManifestOnlyStorage(tmp_path / "objects")

    changed = await _preserve_protected_artifacts(
        session,
        job,
        trial,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
        expected_trial_digest=trial_digest,
        expected_job_digest=job_digest,
        storage=storage,
        snapshot_root=tmp_path / "cache",
    )

    metadata = job.harbor_job_config[PROJECTION_KEY]
    assert changed is True
    assert metadata["policy"] == "numeric-grading-v1"
    assert metadata["role"] == "real_agent"
    assert metadata["private_snapshot_digest"].startswith("sha256:")
    assert metadata["public_snapshot_digest"].startswith("sha256:")
    assert metadata["private_storage_scope"].startswith("sha256:")
    assert metadata["private_snapshot_digest"] != metadata["public_snapshot_digest"]
    assert job.output_dir == task_reference(metadata["public_snapshot_digest"])
    assert trial.artifacts_digest is not None


@pytest.mark.asyncio
async def test_legacy_protected_projection_replay_keeps_scope_omitted(
    tmp_path: Path,
) -> None:
    """A legacy projection without storage scope replays without metadata churn."""
    job, trial = _artifact_owner_rows()
    session = _TransientArtifactSession(job, trial)
    source_job, source_trial, trial_digest, job_digest = _protected_source_tree(
        tmp_path
    )
    storage = _ManifestOnlyStorage(tmp_path / "objects")
    assert (
        await _preserve_protected_artifacts(
            session,
            job,
            trial,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
            expected_trial_digest=trial_digest,
            expected_job_digest=job_digest,
            storage=storage,
            snapshot_root=tmp_path / "cache",
        )
        is True
    )
    recorded = job.harbor_job_config[PROJECTION_KEY]
    legacy = {
        key: value for key, value in recorded.items() if key != "private_storage_scope"
    }
    job.harbor_job_config = {**job.harbor_job_config, PROJECTION_KEY: legacy}
    output_dir = job.output_dir
    artifacts_digest = trial.artifacts_digest

    assert (
        await _preserve_protected_artifacts(
            session,
            job,
            trial,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
            expected_trial_digest=trial_digest,
            expected_job_digest=job_digest,
            storage=storage,
            snapshot_root=tmp_path / "cache",
        )
        is False
    )
    assert job.harbor_job_config[PROJECTION_KEY] == legacy
    assert job.output_dir == output_dir
    assert trial.artifacts_digest == artifacts_digest


@pytest.mark.asyncio
async def test_artifact_storage_outage_does_not_attach_partial_projection(
    tmp_path: Path,
) -> None:
    """A real storage error is surfaced before any projected row is attached."""
    job, trial = _artifact_owner_rows()
    session = _TransientArtifactSession(job, trial)
    source_job, source_trial, trial_digest, job_digest = _protected_source_tree(
        tmp_path
    )
    storage = _UnavailableManifestStorage(tmp_path / "objects")

    with pytest.raises(CliRunArtifactError, match="artifact preservation failed"):
        await _preserve_protected_artifacts(
            session,
            job,
            trial,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
            expected_trial_digest=trial_digest,
            expected_job_digest=job_digest,
            storage=storage,
            snapshot_root=tmp_path / "cache",
        )

    assert job.output_dir is None
    assert job.harbor_job_config == {}
    assert trial.artifacts_digest is None


@pytest.mark.asyncio
async def test_full_artifact_replay_refuses_source_file_drift(tmp_path: Path) -> None:
    """Reject changed retained files while keeping the recorded snapshot attached."""
    job, trial = _artifact_owner_rows()
    session = _TransientArtifactSession(job, trial)
    source_job, source_trial, trial_digest, job_digest = _protected_source_tree(
        tmp_path
    )
    storage = _ManifestOnlyStorage(tmp_path / "objects")

    async def preserve() -> bool:
        """Store and attach the current full-evidence snapshot."""
        return await _preserve_artifacts(
            cast(AsyncSession, session),
            job_id=job.job_id,
            trial_id=trial.trial_id,
            trial_name=trial.trial_name,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
            expected_trial_digest=trial_digest,
            expected_job_digest=job_digest,
            storage=storage,
            snapshot_root=tmp_path / "cache",
        )

    assert await preserve() is True
    recorded_snapshot = job.output_dir
    recorded_trial_digest = trial.artifacts_digest
    (source_trial / "agent/codex.txt").write_text("different retained log\n")

    with pytest.raises(
        CliRunImportConflict, match="historical artifact snapshot changed"
    ):
        await preserve()

    assert job.output_dir == recorded_snapshot
    assert trial.artifacts_digest == recorded_trial_digest
