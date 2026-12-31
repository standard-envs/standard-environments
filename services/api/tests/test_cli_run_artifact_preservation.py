"""Protected artifact preservation and replay contracts."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from row_shape_support import unset_required
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, Trial
from ge_api.services.cli_evidence_policy import PROJECTION_KEY
from ge_api.services.cli_run_artifact_storage import store_cli_trial_artifacts
from ge_api.services.cli_run_artifacts import _artifact_digest
from ge_api.services.cli_run_import import (
    CliRunArtifactError,
    CliRunImportConflict,
    _attach_artifacts,
    _RecordedSnapshot,
    _recover_snapshot_files,
    _store_artifacts,
    _StoredEvidence,
    attach_stored_cli_artifacts,
)
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import task_reference
from ge_core.layer_manifest import (
    decode_layer_manifest,
    digest_bytes,
    encode_layer_manifest,
    tree_entries,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import StoredObject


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
    evidence = await _store_artifacts(
        job_id=job.job_id,
        trial_id=trial.trial_id,
        trial_name=trial.trial_name,
        source_job_dir=source_job_dir,
        source_trial_dir=source_trial_dir,
        recorded=_RecordedSnapshot(
            job.output_dir, job.harbor_job_config.get(PROJECTION_KEY)
        ),
        evidence_policy="numeric-grading-v1",
        evidence_role="real_agent",
        agent_name="codex",
        expected_trial_digest=expected_trial_digest,
        expected_job_digest=expected_job_digest,
        storage=storage,
        snapshot_root=snapshot_root,
    )
    return await _attach_artifacts(
        cast(AsyncSession, session),
        job_id=job.job_id,
        trial_id=trial.trial_id,
        evidence=evidence,
        evidence_role="real_agent",
    )


@pytest.mark.asyncio
async def test_attach_refuses_an_unrelated_added_snapshot_file(tmp_path: Path) -> None:
    """Reject a real Harbor-log-only outer snapshot change on replay."""
    trial_name = "task-a__trial"
    source_job = tmp_path / "source-job"
    source_trial = source_job / trial_name
    source_trial.mkdir(parents=True)
    (source_trial / "result.json").write_text('{"trial_name": "task-a__trial"}\n')
    (source_trial / "lock.json").write_text('{"task": {"digest": "task"}}\n')

    storage = _ManifestOnlyStorage(tmp_path / "objects")
    cache = tmp_path / "cache"
    job_id = uuid4()
    previous = await store_cli_trial_artifacts(
        storage,
        cache,
        projected_job_id=job_id,
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )
    job, trial = _artifact_owner_rows(
        job_id=job_id,
        output_dir=str(previous.output_dir),
        artifacts_digest=previous.trial_digest,
    )
    previous_files = await _recover_snapshot_files(job.output_dir, storage=storage)
    assert previous_files is not None

    replay = await store_cli_trial_artifacts(
        storage,
        cache,
        projected_job_id=job_id,
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )
    assert replay.snapshot_digest == previous.snapshot_digest
    assert replay.trial_digest == previous.trial_digest
    assert (
        attach_stored_cli_artifacts(
            job, trial, replay, previous_snapshot_files=previous_files
        )
        is False
    )

    (source_job / "harbor.log").write_text("new retained Harbor log\n")
    with_log = await store_cli_trial_artifacts(
        storage,
        cache,
        projected_job_id=job_id,
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )
    new_files = await _recover_snapshot_files(str(with_log.output_dir), storage=storage)

    assert with_log.snapshot_digest != previous.snapshot_digest
    assert with_log.trial_digest == previous.trial_digest
    assert new_files is not None
    assert set(new_files) - set(previous_files) == {"harbor.log"}
    assert set(previous_files) - set(new_files) == set()
    assert all(new_files[name] == digest for name, digest in previous_files.items())
    with pytest.raises(
        CliRunImportConflict, match="historical artifact snapshot changed"
    ):
        attach_stored_cli_artifacts(
            job, trial, with_log, previous_snapshot_files=previous_files
        )

    assert job.output_dir == str(previous.output_dir)
    assert trial.artifacts_digest == previous.trial_digest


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
    """A missing projected row refuses the stored snapshot before any row flush."""
    job, trial = _artifact_owner_rows()
    session = _TransientArtifactSession(
        job if missing_owner != "job" else None,
        trial if missing_owner != "trial" else None,
    )
    source_job, source_trial, *_ = _protected_source_tree(tmp_path)
    evidence = await _store_artifacts(
        job_id=job.job_id,
        trial_id=trial.trial_id,
        trial_name=trial.trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
        recorded=_RecordedSnapshot(),
        storage=_ManifestOnlyStorage(tmp_path / "objects"),
        snapshot_root=tmp_path / "cache",
    )

    with pytest.raises(
        CliRunImportConflict, match="projected artifact owner is incomplete"
    ):
        await _attach_artifacts(
            cast(AsyncSession, session),
            job_id=job.job_id,
            trial_id=trial.trial_id,
            evidence=evidence,
        )

    assert session.flush_count == 0
    assert job.output_dir is None
    assert trial.artifacts_digest is None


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
        evidence = await _store_artifacts(
            job_id=job.job_id,
            trial_id=trial.trial_id,
            trial_name=trial.trial_name,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
            recorded=_RecordedSnapshot(job.output_dir),
            expected_trial_digest=trial_digest,
            expected_job_digest=job_digest,
            storage=storage,
            snapshot_root=tmp_path / "cache",
        )
        return await _attach_artifacts(
            cast(AsyncSession, session),
            job_id=job.job_id,
            trial_id=trial.trial_id,
            evidence=evidence,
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


@pytest.mark.asyncio
@pytest.mark.parametrize("moved", [False, True])
async def test_declared_repair_applies_only_to_the_snapshot_read_before_upload(
    tmp_path: Path, moved: bool
) -> None:
    """A row renamed during the upload loses the repair its old files allowed."""
    job, trial = _artifact_owner_rows()
    session = cast(AsyncSession, _TransientArtifactSession(job, trial))
    source_job, source_trial, *_ = _protected_source_tree(tmp_path)
    storage = _ManifestOnlyStorage(tmp_path / "objects")
    owner: dict[str, Any] = {"job_id": job.job_id, "trial_id": trial.trial_id}

    async def store() -> _StoredEvidence:
        """Upload the source tree against what the row names now."""
        return await _store_artifacts(
            **owner,
            trial_name=trial.trial_name,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
            recorded=_RecordedSnapshot(job.output_dir),
            storage=storage,
            snapshot_root=tmp_path / "cache",
        )

    current = await store()
    [details] = current.stored.historical_aggregate_details
    entries = [
        entry
        for entry in decode_layer_manifest(
            storage.manifests[current.stored.snapshot_digest]
        )
        if entry.path != details
    ]
    before_repair = storage.seed_manifest(encode_layer_manifest(entries))
    job.output_dir = task_reference(before_repair)
    trial.artifacts_digest = "sha256:" + "a" * 64
    repair = await store()
    if moved:
        job.output_dir = task_reference("sha256:" + "b" * 64)
    named = job.output_dir

    if moved:
        with pytest.raises(CliRunImportConflict, match="snapshot changed"):
            await _attach_artifacts(session, **owner, evidence=repair)
        assert job.output_dir == named
    else:
        assert await _attach_artifacts(session, **owner, evidence=repair) is True
        assert job.output_dir == task_reference(repair.stored.snapshot_digest)
