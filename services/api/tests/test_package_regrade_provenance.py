"""STA-1727: verify the original VM copy on no-Trial package grading retries."""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from harbor.publisher.packager import Packager
from sqlalchemy.ext.asyncio import AsyncSession
from test_team_ingest_and_rubrics import _MockIngestSession

from ge_api.db.tables import JobSubmission, RunGroup, RunnerHandle, Task, Trial
from ge_api.services import bundles, regrade, results
from ge_api.services.bundles import (
    PreparedBundle,
    authored_hashes,
    prepare_bundle,
    restored_package_digest,
)
from ge_api.services.regrade import (
    expected_source_task_digest,
    retained_agent_provenance,
    source_agent_provenance,
    source_package_copy,
)
from ge_api.services.run_group_retries import (
    GradingRegrade,
    SourceChangedDuringRead,
    _agent_failed,
    _checked_source_provenance,
    _operator_source_snapshots,
    _prefetch_source_provenance,
    _source_only_regrade_refusal,
    _source_provenance_state,
)
from ge_api.services.task_storage import TaskStorageUnreachable
from ge_cli_core.repo_manifest import restore_package
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import task_reference
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.gcp_batch.manifest import BatchPhase, CasLocation, PhaseManifest
from ge_core.gcp_batch.start_sh import START_SH_KEY, _restore, _write_members
from ge_core.harbor.batch_evidence import tree_digest
from ge_core.harbor.evidence import LOCAL_EVIDENCE_SUBDIR, LOCAL_JOBS_SUBDIR
from ge_core.harbor.launcher_inputs import FrozenLauncherInputs
from ge_core.harbor.regrade_policy import (
    SOURCE_AGENT_OUTCOME_UNAVAILABLE,
    SOURCE_AGENT_OUTCOME_UNKNOWN,
)
from ge_core.layer_manifest import digest_bytes, put_run_tree
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus
from ge_core.storage_stream import SMALL_OBJECT_BYTES

PACKAGE_TASK_TOML = """schema_version = "1.4"

[task]
name = "example/demo"

[verifier]
environment_mode = "separate"

[metadata.team]
name = "crew"

[[metadata.team.members]]
name = "lead"
cli = "claude"
model = "claude-opus-5-6"
reasoning = "high"

[[metadata.team.members]]
name = "agent1"
cli = "codex"
model = "gpt-6-terra"
reasoning = "high"
"""


def _write(path: Path, document: Any) -> None:
    """Write *document* as JSON at *path*, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")


async def _store_package(
    storage: LocalFileStorage,
    root: Path,
    *,
    name: str = "src",
    task_toml: str = PACKAGE_TASK_TOML,
    include_launcher: bool = True,
    extra_files: dict[str, str] | None = None,
) -> PreparedBundle:
    """Create and store a bundle through `prepare_bundle`."""
    src = root / name
    files = {
        "task.toml": task_toml,
        "instruction.md": "solve the task\n",
        "environment/Dockerfile": "FROM alpine:3.20\n",
        "tests/test.sh": "#!/bin/sh\necho 1 > /logs/verifier/reward.txt\n",
        **(
            {
                "team/launcher/start.sh": "#!/bin/sh\nexit 0\n",
                "team/launcher/task/.env.example": "KEY=\n",
            }
            if include_launcher
            else {}
        ),
        **(extra_files or {}),
    }
    for rel, text in files.items():
        path = src / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return await prepare_bundle(storage, src)


async def _vm_copy_digest(
    storage: LocalFileStorage,
    root: Path,
    archive_digest: str,
    config: dict[str, Any],
) -> str:
    """Materialise, restore, round-trip `PhaseManifest`, write members, and hash."""
    mat = root / f"mat-{uuid4().hex[:8]}"
    await storage.materialise_dir(archive_digest, mat)
    vm_content = root / f"vm-{uuid4().hex[:8]}" / "content"
    shutil.copytree(mat, vm_content)
    pkg = restore_package(vm_content)
    location = CasLocation(bucket="cas", project="p")
    manifest = PhaseManifest(
        job_id=uuid4(),
        phase=BatchPhase.AGENT,
        harbor_job_config=config,
        task_archive_digests=[archive_digest],
        task_cas=location,
        tree_cas=location,
    )
    loaded = PhaseManifest.model_validate_json(manifest.model_dump_json())
    members = (loaded.harbor_job_config.get(START_SH_KEY) or {}).get("members") or {}
    _write_members(pkg, members)
    content_hash, _ = Packager.compute_content_hash(pkg / "task")
    return f"sha256:{content_hash}"


async def _stage_agent_phase(
    storage: LocalFileStorage,
    root: Path,
    job_id: UUID,
    trial_id: UUID,
    lock_digest: str,
    *,
    extra_result: dict[str, Any] | None = None,
    second_trial_id: UUID | None = None,
) -> tuple[GcpBatchHandle, str, Path]:
    """Ship a Batch agent phase tree to local CAS."""
    agent_dir = root / f"agent-{job_id.hex[:8]}-{uuid4().hex[:4]}"
    finished = "2026-12-27T00:00:00Z"

    def write_trial(folder: str, tid: UUID) -> None:
        """Write one agent trial's `result.json` and `lock.json`."""
        trial_dir = agent_dir / LOCAL_JOBS_SUBDIR / str(job_id) / folder
        _write(
            trial_dir / "result.json",
            {
                "id": str(tid),
                "task_name": "example/demo",
                "trial_name": folder,
                "finished_at": finished,
                "agent_execution": {"finished_at": finished},
                "agent_result": {"n_input_tokens": 10, "n_output_tokens": 5},
                **(extra_result or {}),
            },
        )
        _write(
            trial_dir / "lock.json",
            {
                "schema_version": 2,
                "task": {"name": "example/demo", "digest": lock_digest},
            },
        )

    write_trial("demo__1", trial_id)
    if second_trial_id is not None:
        write_trial("demo__2", second_trial_id)
    shim = agent_dir / LOCAL_EVIDENCE_SUBDIR / ".harbor-state-1"
    shim.mkdir(parents=True)
    (shim / "hmac.key").write_bytes(b"k")
    (shim / "child-exit.json").write_text('{"code":0}', encoding="utf-8")
    shipped = await put_run_tree(storage, agent_dir)
    handle = GcpBatchHandle(
        job_id=job_id,
        project="p",
        region="us-east1",
        bucket="b",
        phase=BatchPhase.AGENT,
        agent=PhaseRecord(
            state="SUCCEEDED",
            harbor_status=RunStatus.SUCCEEDED.value,
            output_digest=shipped.digest,
        ),
    )
    return handle, f"cas:{shipped.digest}:{job_id}", agent_dir


def _build_regrade_tree(
    root: Path,
    agent_dir: Path,
    *,
    source_job_id: UUID,
    source_trial_id: UUID,
    grader_job_id: UUID,
    grader_trial_id: UUID,
    grader_digest: str,
    agent_lock_digest: str,
) -> Path:
    """Assemble a Batch grader-only replacement tree referencing *agent_dir*."""
    job_dir = root / f"regrade-{grader_job_id.hex[:8]}"
    shutil.copytree(agent_dir, job_dir / BatchPhase.AGENT.value)
    grader_phase = job_dir / BatchPhase.GRADER.value
    grader_out = grader_phase / LOCAL_JOBS_SUBDIR / str(grader_job_id)
    grader_trial = grader_out / "demo__grade1"
    finished = "2026-12-27T00:05:00Z"
    _write(grader_out / "result.json", {"id": str(uuid4()), "n_total_trials": 1})
    _write(
        grader_trial / "result.json",
        {
            "id": str(grader_trial_id),
            "task_name": "example/demo",
            "trial_name": "demo__grade1",
            "agent_info": {"name": "team-harness", "version": "1", "model_info": None},
            "finished_at": finished,
            "verifier": {"started_at": "2026-12-27T00:04:00Z"},
            "verifier_result": {"rewards": {"reward": 0.5}},
            "config": {
                "task": {"path": "/work/task"},
                "source_trial": {
                    "action": "regrade",
                    "type": "local",
                    "trial_id": str(source_trial_id),
                },
            },
            "reward_valid": True,
        },
    )
    _write(
        grader_trial / "lock.json",
        {
            "schema_version": 2,
            "task": {"name": "example/demo", "digest": grader_digest},
            "source_trial": {
                "action": "regrade",
                "type": "local",
                "trial_id": str(source_trial_id),
                "task": {"name": "example/demo", "digest": agent_lock_digest},
            },
        },
    )
    g_shim = grader_phase / LOCAL_EVIDENCE_SUBDIR / ".harbor-state-2"
    g_shim.mkdir(parents=True)
    (g_shim / "hmac.key").write_bytes(b"k")
    (g_shim / "child-exit.json").write_text('{"code":0}', encoding="utf-8")
    grader_handle = GcpBatchHandle(
        job_id=grader_job_id,
        project="p",
        region="us-east1",
        bucket="b",
        phase=BatchPhase.GRADER,
        regrade_source_job_id=source_job_id,
        agent=PhaseRecord(state="SUCCEEDED", harbor_status=RunStatus.SUCCEEDED.value),
        grader=PhaseRecord(
            state="SUCCEEDED",
            harbor_status=RunStatus.SUCCEEDED.value,
            output_digest=tree_digest(grader_phase),
        ),
    )
    (job_dir / "handle.json").write_text(
        grader_handle.model_dump_json(), encoding="utf-8"
    )
    return grader_out


@pytest.mark.parametrize(
    ("members", "extra_files"),
    [
        ({}, None),
        ({"agent1": {"model": "gpt-6.3-astra", "reasoning": None}}, None),
        (
            {"agent1": {"model": "gpt-6.3-astra"}},
            {
                "team/launcher/task/environment/helper.txt": "helper\n",
                "team/launcher/task/.gitignore": "*.tmp\n",
                "environment/ignored.tmp": "skip\n",
                "tests/.harborignore": "secret.txt\n",
                "tests/secret.txt": "hidden\n",
            },
        ),
    ],
    ids=["unmodified-start-sh", "picks-with-delete", "overrides-and-ignores"],
)
async def test_restored_package_digest_matches_disk_restore_and_harbor_packager(
    tmp_path: Path,
    members: dict[str, dict[str, Any]],
    extra_files: dict[str, str] | None,
) -> None:
    """In-memory `restored_package_digest` matches disk `restore_package`,
    `PhaseManifest` round-trip, `_write_members`, and Harbor's `Packager`."""
    storage = LocalFileStorage(tmp_path / "cas")
    prepared = await _store_package(storage, tmp_path, extra_files=extra_files)
    config = {
        "tasks": [{"path": task_reference(prepared.stored.digest)}],
        START_SH_KEY: {"args": [], **({"members": members} if members else {})},
    }
    vm_digest = await _vm_copy_digest(storage, tmp_path, prepared.stored.digest, config)
    spec = source_package_copy(prepared.digest, prepared.stored.digest, config)
    assert spec is not None and spec.valid
    rebuilt = await expected_source_task_digest(prepared.digest, spec, storage)
    assert rebuilt == vm_digest
    assert rebuilt != prepared.digest


def _native_inputs(task_id: UUID, archive: str) -> dict[str, Any]:
    """Freeze a named JSON roster edit with a typed, zero-valued option."""
    return {
        "task_id": str(task_id),
        "declaration": {
            "task_id": str(task_id),
            "archive_digest": archive,
            "inputs": [
                {
                    "path": "team/launcher/crew[1].json",
                    "mirrors": ["team/launcher/task/environment/crew.json"],
                    "rosters": [
                        {
                            "members": {
                                "agent1": {
                                    "name": "a",
                                    "fields": ["model", "num_retries"],
                                }
                            },
                        }
                    ],
                }
            ],
        },
        "members": {
            "agent1": {
                "harness": "openhands",
                "values": {"model": "picked", "num_retries": 0},
            }
        },
        "option_kinds": {"openhands": {"num_retries": "int"}},
    }


async def _ingest_copy(
    task_id: UUID, digest: str, archive: str, config: dict[str, Any]
) -> regrade.PackageCopySpec:
    """Read a source job through the ingest snapshot path."""
    row = SimpleNamespace(
        task_id=task_id, digest=digest, archive_digest=archive, harbor_job_config=config
    )
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: row))
    )
    identity = await results._read_source_task_identity(
        cast(AsyncSession, session), uuid4()
    )
    assert identity is not None and identity.package_copy is not None
    return identity.package_copy


@pytest.mark.parametrize("layout", ["source", "mirror", "ignored", "launcher", "large"])
async def test_native_copy_matches_disk_on_regrade(
    tmp_path: Path, layout: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compare the frozen source and its restored mirror to Harbor's on-disk hash."""
    task_id = uuid4()
    storage = LocalFileStorage(tmp_path / "cas")
    source = (
        "environment/crew[1].json"
        if layout == "source"
        else "team/launcher/crew[1].json"
    )
    directory = "tests" if layout == "ignored" else "environment"
    mirror = f"team/launcher/task/{directory}/crew.json"
    native = '{"a":{"model":"old","num_retries":3},"peer":{"model":"old"}}'
    if layout == "large":
        native = json.dumps({**json.loads(native), "context": "x" * SMALL_OBJECT_BYTES})
    files = {source: native, "team/launcher/crew1.json": "decoy"}
    files["team/launcher/unselected.json"] = '{"a":{"reasoning":"high"}}'
    if layout in ("mirror", "ignored", "large"):
        files[mirror] = native
    if layout == "ignored":
        files["team/launcher/task/tests/.harborignore"] = "crew.json\n"
    prepared = await _store_package(storage, tmp_path, extra_files=files)
    archive = prepared.stored.digest
    bundle = tmp_path / "stored"
    await storage.materialise_dir(archive, bundle)
    frozen = _native_inputs(task_id, archive)
    mapping = frozen["declaration"]["inputs"][0]
    mapping.update(path=source, mirrors=[mirror] if mirror in files else [])
    frozen["declaration"]["inputs"].append(
        {
            "path": "team/launcher/unselected.json",
            "rosters": [
                {"members": {"agent1": {"name": "a", "fields": ["reasoning"]}}}
            ],
        }
    )
    read = AsyncMock(wraps=storage.get_prefix)
    monkeypatch.setattr(storage, "get_prefix", read)
    ordinary = {"lead": {"reasoning": None}}
    launch: dict[str, Any] = {"args": [], "members": ordinary}
    config = {"tasks": [{"path": task_reference(archive)}], START_SH_KEY: launch}
    cache: regrade.PackageDigests = {}
    digests = []
    for label in ("original", "edited"):
        if label == "edited":
            launch["launcher_inputs"] = frozen
        package = _restore(
            bundle,
            tmp_path / label,
            tmp_path / f"jobs-{label}",
            archive,
            FrozenLauncherInputs.model_validate(frozen) if label == "edited" else None,
        )
        _write_members(package, ordinary)
        expected = json.loads(native)
        if label == "edited":
            expected["a"].update(model="picked", num_retries=0)
        actual = (
            package
            / ("task" if layout == "source" else ".")
            / source.removeprefix("team/launcher/")
        ).read_bytes()
        assert json.loads(actual) == expected
        if mirror in files:
            assert (package / "task" / directory / "crew.json").read_bytes() == actual
        digest = "sha256:" + Packager.compute_content_hash(package / "task")[0]
        spec = await _ingest_copy(task_id, prepared.digest, archive, config)
        assert (
            await expected_source_task_digest(
                prepared.digest, spec, storage, package_digests=cache
            )
            == digest
        )
        digests.append(digest)
    assert (digests[0] == digests[1]) is (layout in ("ignored", "launcher"))
    assert len(cache) == 2
    assert (bundle / source).read_text() == native
    reads = {call.args[0] for call in read.await_args_list}
    assert digest_bytes(native.encode()) in reads
    assert digest_bytes(files["team/launcher/unselected.json"].encode()) not in reads
    assert digest_bytes(b"decoy") not in reads
    if layout in ("mirror", "large"):
        job_id, trial_id = uuid4(), uuid4()
        handle, ref, _ = await _stage_agent_phase(
            storage, tmp_path, job_id, trial_id, digests[1]
        )
        job = JobSubmission(
            job_id=job_id,
            environment="gcpbatch",
            task_id=task_id,
            retained_output_ref=ref,
            harbor_job_config=config,
        )
        session = SimpleNamespace(
            scalars=AsyncMock(return_value=[]),
            get=AsyncMock(
                side_effect=[
                    RunnerHandle(
                        job_id=job_id,
                        provider="gcpbatch",
                        handle=handle.model_dump_json(),
                    ),
                    Task(
                        task_id=task_id, digest=prepared.digest, archive_digest=archive
                    ),
                ]
            ),
        )
        assert await source_agent_provenance(
            cast(AsyncSession, session), job, storage
        ) == {"outcome": "succeeded", "trial_id": str(trial_id)}


@pytest.mark.parametrize("stale", ["version", "declaration", "archive", "null"])
async def test_stale_native_identity_stays_unknown(
    stale: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unbound native edits cannot identify the retained source."""
    task_id = uuid4()
    archive = "sha256:" + "a" * 64
    digest = "sha256:" + "b" * 64
    frozen = _native_inputs(task_id, archive)
    if stale == "version":
        frozen["task_id"] = str(uuid4())
    elif stale == "declaration":
        frozen["declaration"]["task_id"] = str(uuid4())
    elif stale == "archive":
        frozen["declaration"]["archive_digest"] = digest
    config = {
        "tasks": [{"path": task_reference(archive)}],
        START_SH_KEY: {
            "args": [],
            "launcher_inputs": None if stale == "null" else frozen,
        },
    }
    spec = await _ingest_copy(task_id, digest, archive, config)
    storage = LocalFileStorage(tmp_path / "unused")
    read = AsyncMock(wraps=storage.get_prefix)
    monkeypatch.setattr(storage, "get_prefix", read)
    assert await expected_source_task_digest(digest, spec, storage) is None
    read.assert_not_awaited()


async def test_newly_inserted_member_keys_preserve_order_through_phase_manifest(
    tmp_path: Path,
) -> None:
    """Opposite insertion order of two new member keys yields distinct VM digests, and
    `PackageCopySpec` preserves exact key order through `PhaseManifest` JSON."""
    storage = LocalFileStorage(tmp_path / "cas")
    prepared = await _store_package(storage, tmp_path)
    order_a = {"agent1": {"b": "1", "aa": "2"}}
    order_b = {"agent1": {"aa": "2", "b": "1"}}
    config_a = {
        "tasks": [{"path": task_reference(prepared.stored.digest)}],
        START_SH_KEY: {"args": [], "members": order_a},
    }
    config_b = {
        "tasks": [{"path": task_reference(prepared.stored.digest)}],
        START_SH_KEY: {"args": [], "members": order_b},
    }
    vm_a = await _vm_copy_digest(storage, tmp_path, prepared.stored.digest, config_a)
    vm_b = await _vm_copy_digest(storage, tmp_path, prepared.stored.digest, config_b)
    assert vm_a != vm_b

    spec_a = source_package_copy(prepared.digest, prepared.stored.digest, config_a)
    spec_b = source_package_copy(prepared.digest, prepared.stored.digest, config_b)
    assert spec_a is not None and spec_b is not None
    assert spec_a != spec_b
    assert await expected_source_task_digest(prepared.digest, spec_a, storage) == vm_a
    assert await expected_source_task_digest(prepared.digest, spec_b, storage) == vm_b


async def test_restored_package_digest_rejects_bad_archive_while_authored_stays_legacy(
    tmp_path: Path,
) -> None:
    """Wrong version digest, missing `start.sh`, and duplicate overrides fail closed
    for `restored_package_digest` while legacy `authored_hashes` stays intact."""
    storage = LocalFileStorage(tmp_path / "cas")
    plain = await _store_package(
        storage, tmp_path, name="plain", include_launcher=False
    )
    assert (
        await restored_package_digest(
            storage, plain.stored.digest, expected_stored_digest=plain.digest
        )
        is None
    )

    pkg = await _store_package(storage, tmp_path, name="pkg")
    assert (
        await restored_package_digest(
            storage,
            pkg.stored.digest,
            expected_stored_digest="sha256:" + "0" * 64,
        )
        is None
    )

    dup = await _store_package(
        storage,
        tmp_path,
        name="dup",
        extra_files={"team/launcher/task/environment/Dockerfile": "FROM busybox\n"},
    )
    with pytest.raises(ValueError, match="duplicate launcher file"):
        await restored_package_digest(
            storage, dup.stored.digest, expected_stored_digest=dup.digest
        )
    spec = source_package_copy(
        dup.digest,
        dup.stored.digest,
        {
            "tasks": [{"path": task_reference(dup.stored.digest)}],
            START_SH_KEY: {"args": []},
        },
    )
    assert await expected_source_task_digest(dup.digest, spec, storage) is None
    # Legacy `_authored` still succeeds on a legacy package without raising.
    authored_digest, _ = await authored_hashes(storage, dup.stored.digest)
    assert authored_digest.startswith("sha256:")


@pytest.mark.parametrize(
    "members",
    [None, {"agent1": {"model": "gpt-6.3-astra", "reasoning": "max"}}],
    ids=["unmodified-package", "named-picks"],
)
async def test_source_agent_provenance_verifies_restored_start_sh_package_copy(
    tmp_path: Path, members: dict[str, dict[str, str]] | None
) -> None:
    """No-Trial `start_sh` packages verify against the rebuilt VM copy."""
    storage = LocalFileStorage(tmp_path / "cas")
    prepared = await _store_package(storage, tmp_path)
    config = {
        "tasks": [{"path": task_reference(prepared.stored.digest)}],
        "agents": [{"name": "team-harness"}],
        "n_attempts": 1,
        START_SH_KEY: {"args": [], **({"members": members} if members else {})},
    }
    vm_digest = await _vm_copy_digest(storage, tmp_path, prepared.stored.digest, config)
    job_id, trial_id, task_id = uuid4(), uuid4(), uuid4()
    handle, ref, _ = await _stage_agent_phase(
        storage, tmp_path, job_id, trial_id, vm_digest
    )
    source = JobSubmission(
        job_id=job_id,
        environment="gcpbatch",
        task_id=task_id,
        retained_output_ref=ref,
        harbor_job_config=config,
    )
    handle_row = RunnerHandle(
        job_id=job_id, provider="gcpbatch", handle=handle.model_dump_json()
    )
    task = Task(
        task_id=task_id,
        org="example",
        name="demo",
        version=1,
        digest=prepared.digest,
        archive_digest=prepared.stored.digest,
    )
    session = SimpleNamespace(
        scalars=AsyncMock(return_value=[]),
        get=AsyncMock(side_effect=[handle_row, task]),
    )

    provenance = await source_agent_provenance(
        cast(AsyncSession, session), source, storage
    )

    assert provenance == {"outcome": "succeeded", "trial_id": str(trial_id)}


async def test_first_and_repeated_no_trial_package_grading_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First no-Trial retry records verified provenance; repeat retry is admitted even
    on non-pre-start failure and copies that verified outcome."""
    storage = LocalFileStorage(tmp_path / "cas")
    prepared = await _store_package(storage, tmp_path)
    config = {
        "tasks": [{"path": task_reference(prepared.stored.digest)}],
        "agents": [{"name": "team-harness"}],
        "n_attempts": 1,
        START_SH_KEY: {
            "args": [],
            "members": {"agent1": {"model": "gpt-6.3-astra", "reasoning": "max"}},
        },
    }
    vm_digest = await _vm_copy_digest(storage, tmp_path, prepared.stored.digest, config)
    source_id, trial_id, task_id = uuid4(), uuid4(), uuid4()
    handle, ref, _ = await _stage_agent_phase(
        storage, tmp_path, source_id, trial_id, vm_digest
    )
    source = JobSubmission(
        job_id=source_id,
        environment="gcpbatch",
        task_id=task_id,
        failure_stage="grader",
        failure_reason="startup_timeout",
        retained_output_ref=ref,
        harbor_job_config=config,
    )
    task_row = SimpleNamespace(
        digest=prepared.digest, archive_digest=prepared.stored.digest
    )
    handle_row = SimpleNamespace(provider="gcpbatch", handle=handle.model_dump_json())

    async def execute(stmt: Any) -> Any:
        """Serve the pinned task and runner handle rows for prefetch/check."""
        text = str(stmt)
        if "FROM tasks" in text:
            return SimpleNamespace(one_or_none=lambda: task_row)
        if "FROM runner_handles" in text:
            return SimpleNamespace(one_or_none=lambda: handle_row)
        raise AssertionError(f"unexpected query: {text}")

    session = SimpleNamespace(
        scalars=AsyncMock(return_value=[source]),
        scalar=AsyncMock(return_value=False),
        execute=execute,
        close=AsyncMock(),
    )
    snapshots = await _prefetch_source_provenance(
        cast(AsyncSession, session), [source_id], storage
    )
    first_provenance = await _checked_source_provenance(
        cast(AsyncSession, session), source, storage, snapshots
    )
    assert first_provenance == {"outcome": "succeeded", "trial_id": str(trial_id)}

    # Second retry: first replacement failed with startup_timeout (non-pre-start).
    replacement1 = JobSubmission(
        job_id=uuid4(),
        environment="gcpbatch",
        task_id=task_id,
        failure_stage="grader",
        failure_reason="startup_timeout",
        source_agent_job_id=source_id,
        source_agent_provenance=first_provenance,
        retained_output_ref=ref,
        harbor_job_config={
            "tasks": [{"path": task_reference(prepared.stored.digest)}],
            "source_jobs": [{"action": "regrade", "type": "cas", "path": ref}],
        },
    )
    monkeypatch.setattr(
        "ge_api.services.run_group_retries.source_agent_trial_payloads",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        "ge_api.services.run_group_retries.recorded_source_failures",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        "ge_api.services.run_group_retries.source_job_trial_counts",
        AsyncMock(return_value={}),
    )
    refusal = await _source_only_regrade_refusal(
        cast(AsyncSession, SimpleNamespace()), replacement1, automatic=True
    )
    assert refusal is None
    repeat_provenance = await _checked_source_provenance(
        cast(AsyncSession, SimpleNamespace()), replacement1, storage, {}
    )
    assert repeat_provenance == first_provenance


@pytest.mark.parametrize("regrade_on_v2", [False, True], ids=["same-v1", "latest-v2"])
async def test_earlier_queued_unknown_package_replacement_scores_on_ingest_and_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, regrade_on_v2: bool
) -> None:
    """An already-queued replacement with unknown provenance scores on ingest and
    post-commit recheck, including when grading targets a newer version."""
    storage = LocalFileStorage(tmp_path / "cas")
    v1 = await _store_package(storage, tmp_path, name="v1")
    v2 = (
        await _store_package(
            storage,
            tmp_path,
            name="v2",
            extra_files={
                "tests/test.sh": "#!/bin/sh\necho 0.5 > /logs/verifier/reward.txt\n"
            },
        )
        if regrade_on_v2
        else v1
    )
    source_config = {
        "tasks": [{"path": task_reference(v1.stored.digest)}],
        "agents": [{"name": "team-harness"}],
        "n_attempts": 1,
        START_SH_KEY: {
            "args": [],
            "members": {"agent1": {"model": "gpt-6.3-astra", "reasoning": "max"}},
        },
    }
    vm_digest = await _vm_copy_digest(
        storage, tmp_path, v1.stored.digest, source_config
    )
    source_job_id, source_trial_id, grader_job_id, grader_trial_id = (
        uuid4() for _ in range(4)
    )
    v1_task_id, v2_task_id = uuid4(), (uuid4() if regrade_on_v2 else None)
    grader_task_id = v2_task_id or v1_task_id
    _, ref, agent_dir = await _stage_agent_phase(
        storage, tmp_path, source_job_id, source_trial_id, vm_digest
    )
    grader_out = _build_regrade_tree(
        tmp_path,
        agent_dir,
        source_job_id=source_job_id,
        source_trial_id=source_trial_id,
        grader_job_id=grader_job_id,
        grader_trial_id=grader_trial_id,
        grader_digest=v2.digest,
        agent_lock_digest=vm_digest,
    )

    source_job = JobSubmission(
        job_id=source_job_id,
        environment="gcpbatch",
        task_id=v1_task_id,
        retained_output_ref=ref,
        harbor_job_config=source_config,
    )
    grader_job = JobSubmission(
        job_id=grader_job_id,
        environment="gcpbatch",
        task_id=grader_task_id,
        source_agent_job_id=source_job_id,
        source_agent_provenance={"outcome": "unknown", "trial_id": None},
        retained_output_ref=ref,
        submitted_at=datetime(2026, 12, 27, tzinfo=UTC),
        harbor_job_config={
            "tasks": [{"path": task_reference(v2.stored.digest)}],
            "source_jobs": [{"action": "regrade", "type": "cas", "path": ref}],
        },
    )
    v1_task = Task(
        task_id=v1_task_id,
        org="example",
        name="demo",
        version=1,
        digest=v1.digest,
        archive_digest=v1.stored.digest,
    )
    v2_task = (
        Task(
            task_id=grader_task_id,
            org="example",
            name="demo",
            version=2,
            digest=v2.digest,
            archive_digest=v2.stored.digest,
        )
        if regrade_on_v2
        else v1_task
    )

    session = _MockIngestSession(job_submission=grader_job)
    base_execute, base_scalar, base_get = session.execute, session.scalar, session.get
    rechecks: list[Any] = []

    async def get(model: Any, ident: Any, **kwargs: Any) -> Any:
        """Return the synthetic source/grader job or task row by primary key."""
        if model is JobSubmission and ident == source_job_id:
            return source_job
        if model is JobSubmission and ident == grader_job_id:
            return grader_job
        if model is Task and ident == v1_task_id:
            return v1_task
        if model is Task and ident == grader_task_id:
            return v2_task
        return await base_get(model, ident, **kwargs)

    async def scalar(statement: Any) -> Any:
        """Resolve the grader task id for digest lookup queries."""
        if isinstance(statement, sa.TextClause) and "FROM tasks" in str(statement):
            return grader_task_id
        return await base_scalar(statement)

    async def execute(statement: Any, params: Any = None) -> Any:
        """Answer lineage, source-identity, archive, and credential queries."""
        text = str(statement)
        if (
            "job_submissions.retry_of_trial_id" in text
            and "job_submissions.source_agent_provenance" in text
            and "LEFT OUTER JOIN trials" in text
        ):
            row = SimpleNamespace(
                retry_of_trial_id=None,
                source_agent_job_id=source_job_id,
                source_agent_provenance=grader_job.source_agent_provenance,
                source_payload=None,
                source_job_id=None,
            )
            return SimpleNamespace(one_or_none=lambda: row)
        if (
            "job_submissions.retry_of_trial_id" in text
            and "job_submissions.source_agent_provenance" in text
        ):
            row = SimpleNamespace(
                retry_of_trial_id=None,
                source_agent_job_id=source_job_id,
                source_agent_provenance=grader_job.source_agent_provenance,
            )
            return SimpleNamespace(one_or_none=lambda: row)
        if (
            "job_submissions.task_id" in text
            and "tasks.archive_digest" in text
            and "job_submissions.harbor_job_config" in text
        ):
            row = SimpleNamespace(
                task_id=source_job.task_id,
                digest=v1_task.digest,
                archive_digest=v1_task.archive_digest,
                harbor_job_config=source_job.harbor_job_config,
            )
            return SimpleNamespace(one_or_none=lambda: row)
        if "tasks.archive_digest" in text and "tasks.digest" in text:
            return SimpleNamespace(
                all=lambda: [(v2_task.archive_digest, v2_task.digest)]
            )
        if "evaluation_credentials" in text and "role" in text and "provider" in text:
            return SimpleNamespace(
                all=lambda: [],
                tuples=lambda: SimpleNamespace(
                    one_or_none=lambda: None, all=lambda: []
                ),
            )
        return await base_execute(statement, params)

    monkeypatch.setattr(session, "get", get)
    monkeypatch.setattr(session, "scalar", scalar)
    monkeypatch.setattr(session, "execute", execute)
    monkeypatch.setattr(results, "ask_recheck", lambda _s, cb: rechecks.append(cb))
    monkeypatch.setattr(
        results, "source_agent_trial_payloads", AsyncMock(return_value={})
    )
    monkeypatch.setattr(results, "source_job_trial_counts", AsyncMock(return_value={}))
    for name in ("_intern_agent", "_intern_model", "notify_leaderboard_pages"):
        monkeypatch.setattr(results, name, AsyncMock(return_value=None))
    for name in ("project_retained_job_metrics", "record_trial_serving_providers"):
        monkeypatch.setattr(results, name, AsyncMock())
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        results, "_agent_route_of", AsyncMock(return_value=(None, False))
    )

    summary = await results.ingest_job_result(
        cast(AsyncSession, session),
        grader_job_id,
        {"id": str(uuid4()), "n_total_trials": 1},
        credential_source=CredentialSource.OWNER_KEYS,
        output_dir=grader_out,
        task_storage=storage,
    )

    assert summary.n_trials == 1
    stored = session.trials[grader_trial_id]
    assert stored["task_id"] == grader_task_id
    assert "_ge_attempt_failure" not in stored["harbor_payload"]
    reward_rows = {row["dimension"]: row for row in session.rewards[grader_trial_id]}
    assert reward_rows["reward"]["status"] == "scored"
    assert reward_rows["reward"]["value"] == 0.5
    assert len(rechecks) == 1

    # Post-commit recheck runs without storage and keeps the score while identity holds.
    failed_mock = AsyncMock()
    monkeypatch.setattr(results, "fail_stored_attempt", failed_mock)
    no_storage = AsyncMock(side_effect=AssertionError("recheck must not read storage"))
    monkeypatch.setattr(results, "expected_source_task_digest", no_storage)
    monkeypatch.setattr(regrade, "restored_package_digest", no_storage)
    monkeypatch.setattr(bundles, "restored_package_digest", no_storage)
    recheck_trial = Trial(
        trial_id=grader_trial_id,
        job_id=grader_job_id,
        submitted_by=None,
        harbor_payload={},
    )
    recheck_session = SimpleNamespace(
        get=AsyncMock(return_value=recheck_trial),
        execute=execute,
    )
    await rechecks[0](cast(AsyncSession, recheck_session))
    failed_mock.assert_not_awaited()

    # If the source row changed to ordinary after commit, post-commit recheck fails it.
    mutated_row = SimpleNamespace(
        task_id=source_job.task_id,
        digest=v1_task.digest,
        archive_digest=v1_task.archive_digest,
        harbor_job_config={"tasks": source_config["tasks"]},
    )

    async def mutated_execute(statement: Any, params: Any = None) -> Any:
        """Return the mutated ordinary source row during post-commit recheck."""
        text = str(statement)
        if (
            "job_submissions.task_id" in text
            and "tasks.archive_digest" in text
            and "job_submissions.harbor_job_config" in text
        ):
            return SimpleNamespace(one_or_none=lambda: mutated_row)
        return await execute(statement, params)

    monkeypatch.setattr(
        results, "inherited_from_source", AsyncMock(side_effect=lambda _s, f, **_: f)
    )
    monkeypatch.setattr(results, "ask_demotion", lambda _s, _j: None)
    mutated_session = SimpleNamespace(
        get=AsyncMock(return_value=recheck_trial),
        execute=mutated_execute,
    )
    await rechecks[0](cast(AsyncSession, mutated_session))
    failed_mock.assert_awaited_once()
    assert failed_mock.await_args is not None
    assert failed_mock.await_args.args[2].code == SOURCE_AGENT_OUTCOME_UNKNOWN


@pytest.mark.parametrize(
    "mutate",
    [
        lambda row: SimpleNamespace(**{**row.__dict__, "task_id": uuid4()}),
        lambda row: SimpleNamespace(**{**row.__dict__, "digest": "sha256:" + "9" * 64}),
        lambda row: SimpleNamespace(
            **{**row.__dict__, "archive_digest": "sha256:" + "8" * 64}
        ),
        lambda row: SimpleNamespace(
            **{
                **row.__dict__,
                "harbor_job_config": {
                    **row.harbor_job_config,
                    "tasks": [{"path": task_reference("sha256:" + "7" * 64)}],
                },
            }
        ),
        lambda row: SimpleNamespace(
            **{
                **row.__dict__,
                "harbor_job_config": {
                    **row.harbor_job_config,
                    START_SH_KEY: {
                        "args": [],
                        "members": {"agent1": {"b": "2", "aa": "2"}},
                    },
                },
            }
        ),
        lambda row: SimpleNamespace(
            **{
                **row.__dict__,
                "harbor_job_config": {
                    **row.harbor_job_config,
                    START_SH_KEY: {
                        "args": [],
                        "members": {"agent1": {"aa": "2", "b": "1"}},
                    },
                },
            }
        ),
        lambda row: SimpleNamespace(
            **{
                **row.__dict__,
                "harbor_job_config": {"tasks": row.harbor_job_config["tasks"]},
            }
        ),
        lambda _row: None,
    ],
    ids=[
        "task-id-changed",
        "task-digest-changed",
        "archive-changed",
        "task-ref-changed",
        "member-value-changed",
        "member-order-flipped",
        "package-changed-to-ordinary",
        "source-missing",
    ],
)
async def test_ingest_and_recheck_refuse_stale_snapshot_on_any_identity_change(
    monkeypatch: pytest.MonkeyPatch, mutate: Any
) -> None:
    """Once source identity changes (including package -> ordinary or key order),
    `_regrade_source_failure` refuses the snapshot without touching storage."""
    source_id, task_id = uuid4(), uuid4()
    pub_digest = "sha256:" + "a" * 64
    archive_digest = "sha256:" + "b" * 64
    vm_digest = "sha256:" + "c" * 64
    base_row = SimpleNamespace(
        task_id=task_id,
        digest=pub_digest,
        archive_digest=archive_digest,
        harbor_job_config={
            "tasks": [{"path": task_reference(archive_digest)}],
            START_SH_KEY: {"args": [], "members": {"agent1": {"b": "1", "aa": "2"}}},
        },
    )
    identity = results._SourceTaskIdentity(
        task_id=task_id,
        task_digest=pub_digest,
        package_copy=source_package_copy(
            pub_digest, archive_digest, base_row.harbor_job_config
        ),
    )
    snapshot = results._SourceTaskSnapshot(identity=identity, expected_digest=vm_digest)
    changed_row = mutate(base_row)
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: changed_row))
    )
    monkeypatch.setattr(
        results, "source_agent_trial_payloads", AsyncMock(return_value={})
    )
    monkeypatch.setattr(results, "source_job_trial_counts", AsyncMock(return_value={}))
    no_storage = AsyncMock(
        side_effect=AssertionError("must not read storage under lock")
    )
    monkeypatch.setattr(results, "expected_source_task_digest", no_storage)
    monkeypatch.setattr(regrade, "restored_package_digest", no_storage)
    agent = results._SourceAgentEvidence(
        record={
            "finished_at": "2026-12-27T00:00:00Z",
            "agent_execution": {"finished_at": "2026-12-27T00:00:00Z"},
            "agent_result": {"n_input_tokens": 10, "n_output_tokens": 5},
        },
        # Even if lock matches old vm_digest or pub_digest, stale snapshot fails.
        lock_digest=vm_digest,
        batch_tree=True,
    )
    failure = await results._regrade_source_failure(
        cast(AsyncSession, session),
        retry_of_trial_id=None,
        source_agent_job_id=source_id,
        provenance={"outcome": "unknown", "trial_id": None},
        source_payload=None,
        agent=agent,
        trial_result={"step_results": []},
        reward_errors=None,
        scored_error=False,
        source_task_snapshot=snapshot,
    )
    assert failure is not None and failure.code == SOURCE_AGENT_OUTCOME_UNKNOWN


async def test_ordinary_job_keeps_fresh_db_read_and_fails_closed_if_changed_to_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ordinary jobs read fresh `Task.digest` without storage; if an ordinary job turns
    into a `start_sh` job with no precomputed snapshot, it fails closed."""
    source_id, task_id = uuid4(), uuid4()
    pub_digest = "sha256:" + "d" * 64
    archive_digest = "sha256:" + "e" * 64
    monkeypatch.setattr(
        results, "source_agent_trial_payloads", AsyncMock(return_value={})
    )
    monkeypatch.setattr(results, "source_job_trial_counts", AsyncMock(return_value={}))
    no_storage = AsyncMock(
        side_effect=AssertionError("ordinary path must not read storage")
    )
    monkeypatch.setattr(results, "expected_source_task_digest", no_storage)
    monkeypatch.setattr(regrade, "restored_package_digest", no_storage)
    agent = results._SourceAgentEvidence(
        record={
            "finished_at": "2026-12-27T00:00:00Z",
            "agent_execution": {"finished_at": "2026-12-27T00:00:00Z"},
            "agent_result": {"n_input_tokens": 10, "n_output_tokens": 5},
        },
        lock_digest=pub_digest,
        batch_tree=True,
    )

    ordinary_row = SimpleNamespace(
        task_id=task_id,
        digest=pub_digest,
        archive_digest=archive_digest,
        harbor_job_config={"tasks": [{"path": task_reference(archive_digest)}]},
    )
    ordinary_session = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(one_or_none=lambda: ordinary_row)
        )
    )
    assert (
        await results._regrade_source_failure(
            cast(AsyncSession, ordinary_session),
            retry_of_trial_id=None,
            source_agent_job_id=source_id,
            provenance=None,
            source_payload=None,
            agent=agent,
            trial_result={"step_results": []},
            reward_errors=None,
            scored_error=False,
        )
        is None
    )

    # Now DB shows a `start_sh` package job while no snapshot was precomputed.
    package_row = SimpleNamespace(
        task_id=task_id,
        digest=pub_digest,
        archive_digest=archive_digest,
        harbor_job_config={
            "tasks": [{"path": task_reference(archive_digest)}],
            START_SH_KEY: {"args": []},
        },
    )
    package_session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: package_row))
    )
    failure = await results._regrade_source_failure(
        cast(AsyncSession, package_session),
        retry_of_trial_id=None,
        source_agent_job_id=source_id,
        provenance=None,
        source_payload=None,
        agent=agent,
        trial_result={"step_results": []},
        reward_errors=None,
        scored_error=False,
    )
    assert failure is not None and failure.code == SOURCE_AGENT_OUTCOME_UNKNOWN


@pytest.mark.parametrize(
    "change_kind",
    [
        "native-added",
        "archive-changed",
        "task-ref-changed",
        "member-value-changed",
        "member-order-flipped",
        "package-to-ordinary",
        "ordinary-to-package",
    ],
)
async def test_retry_lock_snapshot_check_rejects_package_identity_changes(
    change_kind: str,
) -> None:
    """Changing archive, task ref, member values/order, or package/ordinary mode
    between prefetch and lock raises `SourceChangedDuringRead`."""
    job_id, task_id = uuid4(), uuid4()
    pub_digest = "sha256:" + "a" * 64
    archive_a = "sha256:" + "b" * 64
    archive_b = "sha256:" + "c" * 64
    handle = GcpBatchHandle(
        job_id=job_id,
        project="p",
        region="us-east1",
        bucket="b",
        agent=PhaseRecord(output_digest="out-1"),
    )
    base_config = {
        "tasks": [{"path": task_reference(archive_a)}],
        START_SH_KEY: {"args": [], "members": {"agent1": {"b": "1", "aa": "2"}}},
    }
    ordinary_config = {"tasks": [{"path": task_reference(archive_a)}]}
    before_config = (
        ordinary_config if change_kind == "ordinary-to-package" else base_config
    )
    after_config = {
        "native-added": {
            **base_config,
            START_SH_KEY: {
                **base_config[START_SH_KEY],
                "launcher_inputs": _native_inputs(task_id, archive_a),
            },
        },
        "archive-changed": base_config,
        "task-ref-changed": {
            **base_config,
            "tasks": [{"path": task_reference(archive_b)}],
        },
        "member-value-changed": {
            **base_config,
            START_SH_KEY: {"args": [], "members": {"agent1": {"b": "9", "aa": "2"}}},
        },
        "member-order-flipped": {
            **base_config,
            START_SH_KEY: {"args": [], "members": {"agent1": {"aa": "2", "b": "1"}}},
        },
        "package-to-ordinary": ordinary_config,
        "ordinary-to-package": base_config,
    }[change_kind]
    after_archive = archive_b if change_kind == "archive-changed" else archive_a

    def make_session(archive: str) -> AsyncSession:
        """Build a mock session serving *archive* and the source handle."""
        task_row = SimpleNamespace(digest=pub_digest, archive_digest=archive)
        handle_row = SimpleNamespace(
            provider="gcpbatch", handle=handle.model_dump_json()
        )

        async def execute(stmt: Any) -> Any:
            """Serve the task row or runner handle for `_source_provenance_state`."""
            if "FROM tasks" in str(stmt):
                return SimpleNamespace(one_or_none=lambda: task_row)
            return SimpleNamespace(one_or_none=lambda: handle_row)

        return cast(
            AsyncSession,
            SimpleNamespace(execute=execute, scalar=AsyncMock(return_value=False)),
        )

    before_source = JobSubmission(
        job_id=job_id,
        environment="gcpbatch",
        task_id=task_id,
        retained_output_ref=f"cas:out-1:{job_id}",
        harbor_job_config=before_config,
    )
    after_source = JobSubmission(
        job_id=job_id,
        environment="gcpbatch",
        task_id=task_id,
        retained_output_ref=f"cas:out-1:{job_id}",
        harbor_job_config=after_config,
    )
    before_state = await _source_provenance_state(
        make_session(archive_a), before_source
    )
    from ge_api.services.run_group_retries import _SourceProvenanceSnapshot

    snapshots = {
        job_id: _SourceProvenanceSnapshot(
            before_state, {"outcome": "succeeded", "trial_id": str(uuid4())}
        )
    }
    with pytest.raises(SourceChangedDuringRead):
        await _checked_source_provenance(
            make_session(after_archive), after_source, cast(Any, object()), snapshots
        )


@pytest.mark.parametrize(
    "bad_case",
    [
        "missing-task",
        "null-archive",
        "empty-tasks",
        "two-tasks",
        "mismatched-ref",
        "non-mapping-start-sh",
        "malformed-members-list",
        "malformed-members-nan",
        "omitted-picks",
        "wrong-picks",
    ],
)
async def test_absent_or_mismatched_package_inputs_stay_unknown(
    tmp_path: Path, bad_case: str
) -> None:
    """Missing, mismatched, or malformed package inputs never verify as succeeded."""
    storage = LocalFileStorage(tmp_path / "cas")
    prepared = await _store_package(storage, tmp_path)
    actual_config = {
        "tasks": [{"path": task_reference(prepared.stored.digest)}],
        START_SH_KEY: {"args": [], "members": {"agent1": {"model": "gpt-6.3-astra"}}},
    }
    vm_digest = await _vm_copy_digest(
        storage, tmp_path, prepared.stored.digest, actual_config
    )
    job_id, trial_id, task_id = uuid4(), uuid4(), uuid4()
    handle, ref, _ = await _stage_agent_phase(
        storage, tmp_path, job_id, trial_id, vm_digest
    )
    other_archive = "sha256:" + "1" * 64
    config_by_case: dict[str, dict[str, Any]] = {
        "missing-task": actual_config,
        "null-archive": actual_config,
        "empty-tasks": {"tasks": [], START_SH_KEY: actual_config[START_SH_KEY]},
        "two-tasks": {
            "tasks": [
                {"path": task_reference(prepared.stored.digest)},
                {"path": task_reference(other_archive)},
            ],
            START_SH_KEY: actual_config[START_SH_KEY],
        },
        "mismatched-ref": {
            "tasks": [{"path": task_reference(other_archive)}],
            START_SH_KEY: actual_config[START_SH_KEY],
        },
        "non-mapping-start-sh": {
            "tasks": [{"path": task_reference(prepared.stored.digest)}],
            START_SH_KEY: "not-a-dict",
        },
        "malformed-members-list": {
            "tasks": [{"path": task_reference(prepared.stored.digest)}],
            START_SH_KEY: {"args": [], "members": ["agent1"]},
        },
        "malformed-members-nan": {
            "tasks": [{"path": task_reference(prepared.stored.digest)}],
            START_SH_KEY: {"args": [], "members": {"agent1": {"t": float("nan")}}},
        },
        "omitted-picks": {
            "tasks": [{"path": task_reference(prepared.stored.digest)}],
            START_SH_KEY: {"args": []},
        },
        "wrong-picks": {
            "tasks": [{"path": task_reference(prepared.stored.digest)}],
            START_SH_KEY: {"args": [], "members": {"agent1": {"model": "other-model"}}},
        },
    }
    task = (
        None
        if bad_case == "missing-task"
        else Task(
            task_id=task_id,
            org="example",
            name="demo",
            version=1,
            digest=prepared.digest,
            archive_digest=None
            if bad_case == "null-archive"
            else prepared.stored.digest,
        )
    )
    source = JobSubmission(
        job_id=job_id,
        environment="gcpbatch",
        task_id=None if bad_case == "missing-task" else task_id,
        retained_output_ref=ref,
        harbor_job_config=config_by_case[bad_case],
    )
    handle_row = RunnerHandle(
        job_id=job_id, provider="gcpbatch", handle=handle.model_dump_json()
    )
    session = SimpleNamespace(
        scalars=AsyncMock(return_value=[]),
        get=AsyncMock(side_effect=[handle_row] + ([task] if source.task_id else [])),
    )

    provenance = await source_agent_provenance(
        cast(AsyncSession, session), source, storage
    )
    assert provenance == {"outcome": "unknown", "trial_id": None}


async def test_ambiguous_failed_launcher_mutated_ordinary_and_outage_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ambiguous trials and further launcher edits stay unknown with pre-start fallback;
    failed agents stay refused, outages propagate, and ordinary jobs skip rebuild."""
    storage = LocalFileStorage(tmp_path / "cas")
    prepared = await _store_package(storage, tmp_path)
    config = {
        "tasks": [{"path": task_reference(prepared.stored.digest)}],
        START_SH_KEY: {"args": [], "members": {"agent1": {"model": "gpt-6.3-astra"}}},
    }
    vm_digest = await _vm_copy_digest(storage, tmp_path, prepared.stored.digest, config)
    spec = source_package_copy(prepared.digest, prepared.stored.digest, config)
    assert spec is not None and spec.valid

    # 1. Ambiguous: two retained trial files in the agent phase.
    amb_job, t1, t2 = uuid4(), uuid4(), uuid4()
    amb_handle, amb_ref, _ = await _stage_agent_phase(
        storage, tmp_path, amb_job, t1, vm_digest, second_trial_id=t2
    )
    assert await retained_agent_provenance(
        amb_job,
        amb_ref,
        ("gcpbatch", amb_handle.model_dump_json()),
        prepared.digest,
        storage,
        package_copy=spec,
    ) == {"outcome": "unknown", "trial_id": None}

    # 2. Failed agent phase stays refused as failed.
    fail_job, fail_trial = uuid4(), uuid4()
    fail_handle, fail_ref, _ = await _stage_agent_phase(
        storage,
        tmp_path,
        fail_job,
        fail_trial,
        vm_digest,
        extra_result={
            "exception_info": {
                "exception_type": "NonZeroAgentExitCodeError",
                "exception_message": "exit 1",
            }
        },
    )
    failed_prov = await retained_agent_provenance(
        fail_job,
        fail_ref,
        ("gcpbatch", fail_handle.model_dump_json()),
        prepared.digest,
        storage,
        package_copy=spec,
    )
    assert failed_prov == {"outcome": "failed", "trial_id": str(fail_trial)}
    assert _agent_failed(failed_prov) is True

    # 3. Launcher mutated tree further -> unknown, preserving pre-start fallback.
    mut_job, mut_trial = uuid4(), uuid4()
    mut_handle, mut_ref, _ = await _stage_agent_phase(
        storage, tmp_path, mut_job, mut_trial, "sha256:" + "f" * 64
    )
    mut_prov = await retained_agent_provenance(
        mut_job,
        mut_ref,
        ("gcpbatch", mut_handle.model_dump_json()),
        prepared.digest,
        storage,
        package_copy=spec,
    )
    assert mut_prov == {"outcome": "unknown", "trial_id": None}

    monkeypatch.setattr(
        "ge_api.services.run_group_retries.source_agent_trial_payloads",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        "ge_api.services.run_group_retries.source_job_trial_counts",
        AsyncMock(return_value={}),
    )
    for reason, expected_refusal in (
        ("capacity_unavailable", None),
        ("startup_timeout", SOURCE_AGENT_OUTCOME_UNAVAILABLE),
    ):
        original = JobSubmission(
            job_id=mut_job,
            status=RunStatus.FAILED,
            failure_stage="grader",
            failure_reason=reason,
            retained_output_ref=mut_ref,
        )
        rep = JobSubmission(
            job_id=uuid4(),
            source_agent_job_id=mut_job,
            source_agent_provenance=mut_prov,
            retained_output_ref=mut_ref,
        )
        refusal = await _source_only_regrade_refusal(
            cast(
                AsyncSession, SimpleNamespace(scalar=AsyncMock(return_value=original))
            ),
            rep,
            automatic=True,
        )
        assert refusal == expected_refusal

    # 4. Storage transient outage reading stored archive raises TaskStorageUnreachable.
    monkeypatch.setattr(
        storage, "is_transient", lambda exc: isinstance(exc, ConnectionError)
    )
    monkeypatch.setattr(
        regrade,
        "restored_package_digest",
        AsyncMock(side_effect=ConnectionError("storage down")),
    )
    with pytest.raises(TaskStorageUnreachable):
        await retained_agent_provenance(
            mut_job,
            mut_ref,
            ("gcpbatch", mut_handle.model_dump_json()),
            prepared.digest,
            storage,
            package_copy=spec,
        )

    # 5. Ordinary job checks Task.digest without calling restored_package_digest.
    ord_job, ord_trial = uuid4(), uuid4()
    ord_handle, ord_ref, _ = await _stage_agent_phase(
        storage, tmp_path, ord_job, ord_trial, prepared.digest
    )
    assert source_package_copy(prepared.digest, prepared.stored.digest, {}) is None
    assert await retained_agent_provenance(
        ord_job,
        ord_ref,
        ("gcpbatch", ord_handle.model_dump_json()),
        prepared.digest,
        storage,
        package_copy=None,
    ) == {"outcome": "succeeded", "trial_id": str(ord_trial)}


async def test_concurrent_package_digests_preserve_order_and_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Identical copies share a rebuild, but key order, version and storage matter."""
    storage = LocalFileStorage(tmp_path / "cas")
    prepared = await _store_package(storage, tmp_path)
    archive = prepared.stored.digest
    configs = [
        {
            "tasks": [{"path": task_reference(archive)}],
            START_SH_KEY: {"args": [], "members": {"agent1": fields}},
        }
        for fields in ({"b": "1", "aa": "2"}, {"aa": "2", "b": "1"}, {"model": "m"})
    ]
    a, b, c = [source_package_copy(prepared.digest, archive, cfg) for cfg in configs]
    expected = [
        await _vm_copy_digest(storage, tmp_path, archive, cfg) for cfg in configs
    ]
    assert len(set(expected)) == 3
    rebuild = AsyncMock(wraps=restored_package_digest)
    monkeypatch.setattr(regrade, "restored_package_digest", rebuild)
    other = LocalFileStorage(tmp_path / "other")
    read = expected_source_task_digest
    values = await asyncio.gather(
        read(prepared.digest, a, storage),
        read(prepared.digest, a, storage),
        read(prepared.digest, b, storage),
        read(prepared.digest, c, storage),
        read(prepared.digest, a, other),
        read(expected[0], a, storage),
    )
    assert values == [expected[0], *expected, None, None]
    assert rebuild.await_count == 5
    assert await read(prepared.digest, a, storage) == expected[0]
    assert rebuild.await_count == 6


async def test_package_digest_rejoins_after_cancellation_and_retries_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled waiter leaves active work available, and failures expire."""
    storage = LocalFileStorage(tmp_path / "cas")
    prepared = await _store_package(storage, tmp_path)
    archive = prepared.stored.digest
    config = {"tasks": [{"path": task_reference(archive)}], START_SH_KEY: {"args": []}}
    spec = source_package_copy(prepared.digest, archive, config)
    expected = await _vm_copy_digest(storage, tmp_path, archive, config)
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args: Any, **kwargs: Any) -> str | None:
        """Pause the underlying read until the first waiter has cancelled."""
        started.set()
        await release.wait()
        return await restored_package_digest(*args, **kwargs)

    async def read() -> str | None:
        """Request the same package copy."""
        return await expected_source_task_digest(prepared.digest, spec, storage)

    rebuild = AsyncMock(side_effect=delayed)
    monkeypatch.setattr(regrade, "restored_package_digest", rebuild)
    async with asyncio.timeout(1):
        waiter = asyncio.create_task(read())
        await started.wait()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()
        assert await read() == expected
    assert rebuild.await_count == 1
    monkeypatch.setattr(
        storage, "is_transient", lambda exc: isinstance(exc, ConnectionError)
    )
    rebuild.side_effect = ConnectionError()
    errors = await asyncio.gather(read(), read(), return_exceptions=True)
    assert all(isinstance(item, TaskStorageUnreachable) for item in errors)
    assert rebuild.await_count == 2
    rebuild.side_effect = ValueError()
    assert await asyncio.gather(read(), read()) == [None, None]
    assert rebuild.await_count == 3
    rebuild.side_effect = delayed
    assert await read() == expected
    assert rebuild.await_count == 4


@pytest.mark.parametrize("operator", [False, True])
async def test_regrade_prefetch_shares_digest_but_checks_each_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operator: bool
) -> None:
    """Share the copy digest across retries while checking each trial separately."""
    storage = LocalFileStorage(tmp_path / "cas")
    prepared = await _store_package(storage, tmp_path)
    archive = prepared.stored.digest
    group = RunGroup(group_id=uuid4(), submitted_by="owner", owner_only=True)
    task = SimpleNamespace(digest=prepared.digest, archive_digest=archive)
    sources, rows = [], []
    expected = {}
    task_id = uuid4()
    for model in ("m-a", "m-a", "m-b"):
        config = {
            "tasks": [{"path": task_reference(archive)}],
            "agents": [{"name": "team-harness"}],
            "n_attempts": 1,
            START_SH_KEY: {"args": [], "members": {"agent1": {"model": model}}},
        }
        digest = await _vm_copy_digest(storage, tmp_path, archive, config)
        job_id, trial_id = uuid4(), uuid4()
        handle, ref, _ = await _stage_agent_phase(
            storage, tmp_path, job_id, trial_id, digest
        )
        sources.append(
            JobSubmission(
                job_id=job_id,
                task_id=task_id,
                environment="gcpbatch",
                failure_stage="grader",
                failure_reason="startup_timeout",
                retained_output_ref=ref,
                harbor_job_config=config,
            )
        )
        rows.extend(
            [
                task,
                SimpleNamespace(provider="gcpbatch", handle=handle.model_dump_json()),
            ]
        )
        expected[job_id] = {"outcome": "succeeded", "trial_id": str(trial_id)}

    async def press(*, replay: bool = False, limit: int = 3) -> None:
        """Read the selected jobs in a new session."""
        session = AsyncMock(spec=AsyncSession)
        session.scalars.return_value = sources
        session.scalar.return_value = replay
        session.get.return_value = group
        session.execute.side_effect = [
            SimpleNamespace(one_or_none=lambda row=row: row) for row in rows
        ]
        if operator:
            snapshots, budget = await _operator_source_snapshots(
                session,
                group.group_id,
                Principal(user_id="owner", role=Role.CONTRIBUTOR),
                idempotency_key="same-key",
                reason_codes=None,
                max_replacements=limit,
                may_spend_owner_keys=True,
                job_ids=None,
                regrade=GradingRegrade(
                    meter=cast(Any, SimpleNamespace()),
                    storage=storage,
                    estimated_tokens_per_trial=1,
                    blended_usd_per_million_tokens=1.0,
                    may_spend_owner_keys=True,
                    lane_refusal=lambda lane: None,
                ),
            )
            if replay:
                assert (snapshots, budget) == ({}, None)
                session.scalars.assert_not_called()
                return
        else:
            snapshots = await _prefetch_source_provenance(
                session, list(expected), storage
            )
        assert {job: snapshot.outcome for job, snapshot in snapshots.items()} == dict(
            list(expected.items())[:limit]
        )

    monkeypatch.setattr(
        "ge_api.services.run_group_retries._regrade_source_slot_counts",
        AsyncMock(return_value=dict.fromkeys(expected, 1)),
    )
    rebuild = AsyncMock(wraps=restored_package_digest)
    monkeypatch.setattr(regrade, "restored_package_digest", rebuild)
    await press()
    assert rebuild.await_count == 2
    if operator:
        await press(replay=True)
        assert rebuild.await_count == 2
    await press()
    assert rebuild.await_count == 4
    if operator:
        await asyncio.gather(press(limit=1), press(limit=1))
        assert rebuild.await_count == 5
