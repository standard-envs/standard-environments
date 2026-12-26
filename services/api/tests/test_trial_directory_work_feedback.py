"""Directory declarations cannot multiply retained-file catalog work."""

import json
import logging
import shutil
from dataclasses import replace
from pathlib import Path, PurePosixPath
from uuid import uuid4

import pytest
from harbor.models.task.config import ArtifactConfig, TaskOS
from harbor.models.trial.artifact_manifest import PROVENANCE_VERSION
from harbor.trial.artifact_handler import ArtifactHandler

from ge_api.services import trial_artifacts as artifacts
from ge_api.services.run_outputs import (
    JobOutputReference,
    load_stored_tree,
    trial_slice,
)
from ge_core.adapters.local_storage import LocalFileStorage


class CountedName(str):
    """Count prefix comparisons and expanded-file set probes without timing."""

    def __new__(cls, value, work):
        """Keep the operation counter attached when the trial prefix is removed."""
        name = super().__new__(cls, value)
        name.work = work
        return name

    def startswith(self, prefix, *args):
        """Charge retained-file comparisons made by directory expansion."""
        self.work[0] += 1
        assert self.work[0] <= self.work[1], "directory expansion work exceeds bound"
        return super().startswith(prefix, *args)

    def removeprefix(self, prefix):
        """Preserve instrumentation on the relative retained-file name."""
        return CountedName(super().removeprefix(prefix), self.work)

    def __hash__(self):
        """Charge repeated indexed matches even if their files are already seen."""
        self.work[0] += 1
        assert self.work[0] <= self.work[1], "directory expansion work exceeds bound"
        return super().__hash__()


@pytest.mark.parametrize("shipped", [False, True])
@pytest.mark.parametrize("records", ["unmatched", "duplicate-overlap"])
@pytest.mark.parametrize("operation", ["list", "read"])
async def test_directory_manifest_expansion_work_is_bounded(
    tmp_path, monkeypatch, shipped, records, operation
):
    """Both read APIs process 12,000 declarations within one file-depth budget, over a
    run folder at its file cap (scaled to 50: a tenth outputs, the rest fillers)."""
    monkeypatch.setattr(artifacts, "MAX_RUN_FILES", 50)
    outputs = artifacts.MAX_RUN_FILES // 10
    trial = tmp_path / "job/trial"
    output = trial / "artifacts/output/nested"
    output.mkdir(parents=True)
    for index in range(outputs):
        (output / f"{index:04}.txt").write_text("safe output\n")
    fillers = trial / "other"
    fillers.mkdir()
    for index in range(artifacts.MAX_RUN_FILES - outputs - 2):
        (fillers / f"{index:04}.txt").touch()
    sibling = trial / "artifacts/output-other"
    sibling.mkdir()
    (sibling / "private.txt").write_text("undeclared sibling")
    destinations = (
        [f"artifacts/missing{index}" for index in range(12000)]
        if records == "unmatched"
        else ["artifacts/output", "artifacts/output/nested"] * 6000
    )
    declarations = [
        {"destination": destination, "type": "directory", "status": "ok"}
        for destination in destinations
    ]
    declarations += [
        {"destination": "artifacts/output", "type": "directory", "status": "ok"},
        {
            "destination": "artifacts/output/nested/0000.txt",
            "type": "file",
            "status": "ok",
        },
    ]
    payload = json.dumps(declarations, separators=(",", ":"))
    assert len(payload.encode()) <= artifacts.MAX_OUTPUT_MANIFEST_BYTES
    (trial / "artifacts/manifest.json").write_text(payload)
    tree = None
    if shipped:
        storage = LocalFileStorage(tmp_path / "cas")
        archive = await storage.put_dir_layered(trial.parent)
        tree = await load_stored_tree(JobOutputReference(None, storage, archive.digest))
    resolved = artifacts.ResolvedTrialArtifacts(
        uuid4(),
        PurePosixPath("trial") if shipped else trial,
        PurePosixPath(".") if shipped else trial.parent,
        "codex",
        tree=tree,
    )
    run_folder = artifacts._run_folder
    work = [0, artifacts.MAX_RUN_FILES * (artifacts._MAX_RUN_DEPTH + 3)]
    scans = []

    def counted_folder(current, **kwargs):
        """Instrument actual safe retained entries without replacing file discovery."""
        folder, cut = run_folder(current, **kwargs)
        scans.append(len(folder))
        return [
            (replace(entry, name=CountedName(entry.name, work)), stat)
            for entry, stat in folder
        ], cut

    monkeypatch.setattr(artifacts, "_run_folder", counted_folder)
    if operation == "list":
        rows = artifacts.list_artifacts(resolved)
        assert [row.name for row in rows] == [
            f"artifacts/output/nested/{index:04}.txt" for index in range(outputs)
        ]
    else:
        content = artifacts.read_artifact(resolved, "artifacts/output/nested/0000.txt")
        assert content is not None and content.text == "safe output\n"
    assert scans == [outputs]
    assert work[0] <= work[1]
    work[0] = 0
    assert (
        artifacts.read_artifact(resolved, "artifacts/output-other/private.txt") is None
    )


@pytest.mark.parametrize("shipped", [False, True])
async def test_directory_expansion_preserves_manifest_order_and_member_cap(
    tmp_path, monkeypatch, shipped
):
    """Overlaps deduplicate while declared-directory order and caps remain intact."""
    trial = tmp_path / "job/trial"
    output = trial / "artifacts/output"
    output.mkdir(parents=True)
    for name in ("a.txt", "b.txt", "c.txt"):
        (output / name).write_text(name)
    (trial / "artifacts/manifest.json").write_text(
        json.dumps(
            [
                {
                    "destination": "artifacts/output/c.txt",
                    "type": "file",
                    "status": "ok",
                },
                {
                    "destination": "artifacts/missing",
                    "type": "directory",
                    "status": "ok",
                },
                {
                    "destination": "artifacts/missing",
                    "type": "directory",
                    "status": "ok",
                },
                {
                    "destination": "artifacts/output",
                    "type": "directory",
                    "status": "ok",
                },
            ]
        )
    )
    tree = None
    if shipped:
        storage = LocalFileStorage(tmp_path / "cas")
        archive = await storage.put_dir_layered(trial.parent)
        tree = await load_stored_tree(JobOutputReference(None, storage, archive.digest))
    resolved = artifacts.ResolvedTrialArtifacts(
        uuid4(),
        PurePosixPath("trial") if shipped else trial,
        PurePosixPath(".") if shipped else trial.parent,
        "codex",
        tree=tree,
    )
    monkeypatch.setattr(artifacts, "MAX_OUTPUT_MEMBERS", 2)
    assert [row.name for row in artifacts.list_artifacts(resolved)] == [
        "artifacts/output/c.txt",
        "artifacts/output/a.txt",
    ]
    assert artifacts.read_artifact(resolved, "artifacts/output/b.txt") is None


@pytest.mark.parametrize("shipped", [False, True])
@pytest.mark.parametrize("operation", ["list", "read"])
async def test_directory_member_cap_excludes_only_root_manifest(
    tmp_path, monkeypatch, shipped, operation
):
    """Manifest metadata never displaces declared members at the output cap."""
    trial = tmp_path / "job/trial"
    output = trial / "artifacts/output"
    output.mkdir(parents=True)
    (output / "a.txt").write_text("first")
    (output / "manifest.json").write_text("user output")
    (trial / "artifacts/manifest.json").write_text(
        json.dumps(
            [{"destination": "artifacts/output", "type": "directory", "status": "ok"}]
        )
    )
    tree = None
    if shipped:
        storage = LocalFileStorage(tmp_path / "cas")
        archive = await storage.put_dir_layered(trial.parent)
        tree = await load_stored_tree(JobOutputReference(None, storage, archive.digest))
    resolved = artifacts.ResolvedTrialArtifacts(
        uuid4(),
        PurePosixPath("trial") if shipped else trial,
        PurePosixPath(".") if shipped else trial.parent,
        "codex",
        tree=tree,
    )
    monkeypatch.setattr(artifacts, "MAX_OUTPUT_MEMBERS", 2)
    if operation == "list":
        assert [row.name for row in artifacts.list_artifacts(resolved)] == [
            "artifacts/output/a.txt",
            "artifacts/output/manifest.json",
        ]
    else:
        assert (
            artifacts.read_artifact(resolved, "artifacts/output/manifest.json").text
            == "user output"
        )
    folder, _ = artifacts._run_folder(resolved)
    assert "trial/artifacts/manifest.json" in [row.name for row, _ in folder]


@pytest.mark.parametrize("shipped", [False, True])
@pytest.mark.parametrize("location", ["root", "sibling"])
@pytest.mark.parametrize("operation", ["list", "read"])
async def test_undeclared_artifacts_do_not_spend_directory_member_budget(
    tmp_path, monkeypatch, shipped, location, operation
):
    """Declared list/read results survive excess undeclared root or sibling files."""
    trial = tmp_path / "job/trial"
    output = trial / "artifacts/output"
    output.mkdir(parents=True)
    (output / "result.txt").write_text("declared result")
    filler = trial / "artifacts" if location == "root" else trial / "artifacts/aaa"
    filler.mkdir(exist_ok=True)
    for index in range(5):
        (filler / f"{index:04}.txt").write_text("undeclared")
    sibling = trial / "artifacts/output-other"
    sibling.mkdir()
    (sibling / "private.txt").write_text("undeclared sibling")
    (trial / "artifacts/manifest.json").write_text(
        json.dumps(
            [
                {
                    "destination": "artifacts/aaa",
                    "type": "directory",
                    "status": "error",
                },
                {"destination": "artifacts/aaa", "type": [], "status": "ok"},
                {
                    "destination": "artifacts/../aaa",
                    "type": "directory",
                    "status": "ok",
                },
                {
                    "destination": "artifacts/missing",
                    "type": "directory",
                    "status": "ok",
                },
                {
                    "destination": "artifacts/output",
                    "type": "directory",
                    "status": "ok",
                },
                {
                    "destination": "artifacts/output",
                    "type": "directory",
                    "status": "ok",
                },
            ]
        )
    )
    tree = None
    if shipped:
        storage = LocalFileStorage(tmp_path / "cas")
        archive = await storage.put_dir_layered(trial.parent)
        tree = await load_stored_tree(JobOutputReference(None, storage, archive.digest))
    resolved = artifacts.ResolvedTrialArtifacts(
        uuid4(),
        PurePosixPath("trial") if shipped else trial,
        PurePosixPath(".") if shipped else trial.parent,
        "codex",
        tree=tree,
    )
    monkeypatch.setattr(artifacts, "MAX_OUTPUT_MEMBERS", 3)
    if operation == "list":
        assert [row.name for row in artifacts.list_artifacts(resolved)] == [
            "artifacts/output/result.txt"
        ]
    else:
        content = artifacts.read_artifact(resolved, "artifacts/output/result.txt")
        assert content is not None and content.text == "declared result"
    assert (
        artifacts.read_artifact(resolved, "artifacts/output-other/private.txt") is None
    )
    relative = (filler / "0000.txt").relative_to(trial).as_posix()
    assert artifacts.read_artifact(resolved, relative) is None


@pytest.mark.parametrize("shipped", [False, True])
async def test_declared_member_quota_follows_manifest_not_discovery_order(
    tmp_path, monkeypatch, shipped
):
    """A later-sorted directory declared first survives other declared files."""
    trial = tmp_path / "job/trial"
    first = trial / "artifacts/a"
    first.mkdir(parents=True)
    for name in ("a.txt", "b.txt", "c.txt"):
        (first / name).write_text(name)
    later = trial / "artifacts/z"
    later.mkdir()
    (later / "result.txt").write_text("first declaration")
    (trial / "artifacts/manifest.json").write_text(
        json.dumps(
            [
                {"destination": "artifacts/z", "type": "directory", "status": "ok"},
                {"destination": "artifacts/a", "type": "directory", "status": "ok"},
            ]
        )
    )
    tree = None
    if shipped:
        storage = LocalFileStorage(tmp_path / "cas")
        archive = await storage.put_dir_layered(trial.parent)
        tree = await load_stored_tree(JobOutputReference(None, storage, archive.digest))
    resolved = artifacts.ResolvedTrialArtifacts(
        uuid4(),
        PurePosixPath("trial") if shipped else trial,
        PurePosixPath(".") if shipped else trial.parent,
        "codex",
        tree=tree,
    )
    monkeypatch.setattr(artifacts, "MAX_OUTPUT_MEMBERS", 2)
    assert [row.name for row in artifacts.list_artifacts(resolved)] == [
        "artifacts/z/result.txt",
        "artifacts/a/a.txt",
    ]
    assert artifacts.read_artifact(resolved, "artifacts/z/result.txt").text == (
        "first declaration"
    )
    assert artifacts.read_artifact(resolved, "artifacts/a/b.txt") is None


@pytest.mark.parametrize("shipped", [False, True])
@pytest.mark.parametrize("refusal", ["retained-view", "member-size"])
@pytest.mark.parametrize("kind", ["file", "directory"])
@pytest.mark.parametrize("operation", ["list", "read"])
async def test_refused_collected_outputs_do_not_spend_member_quota(
    tmp_path, monkeypatch, shipped, refusal, kind, operation
):
    """Successful collection does not let refused output files displace safe ones."""

    class CopyEnvironment:
        """Copy real fixture files through Harbor's collection interface."""

        os = TaskOS.LINUX

        async def service_is_dir(self, source, **kwargs):
            """Report the fixture source type to Harbor's collector."""
            return Path(source).is_dir()

        def is_path_mounted(self, environment_path, host_path):
            """A copying environment mounts nothing, as Harbor answers for one."""
            return False

        def writable_host_mount_paths(self):
            """No host path is writable through a mount the copy never made."""
            return []

        async def service_download_file(self, source_path, target_path, **kwargs):
            """Preserve fixture permissions through a successful file collection."""
            shutil.copy2(source_path, target_path)

        async def service_download_dir(self, source_dir, target_dir, **kwargs):
            """Collect fixture directories and preserve their member permissions."""
            shutil.copytree(source_dir, target_dir, dirs_exist_ok=True)

        async def service_download_dir_with_exclusions(
            self, source_dir, target_dir, exclude, **kwargs
        ):
            """Collect a directory without the dependency folders Harbor excludes."""
            shutil.copytree(
                source_dir,
                target_dir,
                ignore=shutil.ignore_patterns(*exclude),
                dirs_exist_ok=True,
            )

    job_id = uuid4()
    phase = tmp_path / "phase"
    trial = phase / "jobs" / str(job_id) / "trial"
    target = trial / "artifacts"
    target.mkdir(parents=True)
    sources = tmp_path / "sources"
    refused = sources / "refused"
    refused.mkdir(parents=True)
    for index in range(3):
        path = refused / f"{index}.txt"
        # `member-size` uses gzip bytes: past the cap text is served, not refused.
        path.write_bytes(b"x" * 4097 if refusal == "retained-view" else b"\x1f\x8bxxx")
        if refusal == "retained-view" and not shipped:
            path.chmod(0o666)
    configs = (
        [ArtifactConfig(source=str(refused), destination="refused")]
        if kind == "directory"
        else [
            ArtifactConfig(source=str(path), destination=f"refused/{path.name}")
            for path in sorted(refused.iterdir())
        ]
    )
    for index in range(3):
        safe = sources / f"safe{index}.txt"
        safe.write_text("safe")
        configs.append(ArtifactConfig(source=str(safe), destination=safe.name))
    handler = ArtifactHandler(artifacts=[], logger=logging.getLogger(__name__))
    records = [
        await handler._download_artifact(
            source_env=CopyEnvironment(),
            artifacts_dir=target,
            artifact=config,
            convention_source="/logs/artifacts",
            others=[other for other in configs if other is not config],
        )
        for config in configs
    ]
    assert all(record.status == "ok" for record in records)
    handler._write_manifest(target, [], records)
    # Harbor stamps every row it writes with a provenance version; readers take it.
    written = json.loads((target / "manifest.json").read_text())
    assert written
    assert all(row.get("provenance") == PROVENANCE_VERSION for row in written)
    tree = None
    if shipped:
        storage = LocalFileStorage(tmp_path / "cas")
        stored = await storage.put_dir_layered(phase)
        tree = await load_stored_tree(
            JobOutputReference(
                None,
                storage,
                stored.digest,
                select=trial_slice(
                    job_id, "trial", trace_file_cap=100000, output_file_cap=4096
                ),
            )
        )
    resolved = artifacts.ResolvedTrialArtifacts(
        uuid4(),
        PurePosixPath("jobs") / str(job_id) / "trial" if shipped else trial,
        PurePosixPath("jobs") / str(job_id) if shipped else trial.parent,
        "codex",
        tree=tree,
    )
    monkeypatch.setattr(artifacts, "MAX_OUTPUT_MEMBERS", 2)
    if refusal == "member-size":
        monkeypatch.setattr(artifacts, "MAX_OUTPUT_MEMBER_BYTES", 4)
    if operation == "list":
        rows = artifacts.list_artifacts(resolved)
        assert [row.name for row in rows if row.downloadable] == [
            "artifacts/safe0.txt",
            "artifacts/safe1.txt",
        ]
        # A file too large to serve is named, never served; an unsafe local one is not.
        unsafe = refusal == "retained-view" and not shipped
        assert sorted(row.name for row in rows if not row.downloadable) == (
            [] if unsafe else [f"artifacts/refused/{index}.txt" for index in range(3)]
        )
    else:
        assert artifacts.read_artifact(resolved, "artifacts/safe0.txt").text == "safe"
        assert artifacts.read_artifact(resolved, "artifacts/safe1.txt").text == "safe"
    assert artifacts.read_artifact(resolved, "artifacts/refused/0.txt") is None
    assert artifacts.read_artifact(resolved, "artifacts/safe2.txt") is None
