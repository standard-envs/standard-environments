"""The in-VM runner against a directory-backed bucket and a fake `harbor`."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import textwrap
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from manifest_rows import convention_row, copy_row

from ge_cli_core.harbor.pin import running_harbor_commit
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import bundle_path, skill_reference
from ge_core.gcp_batch.manifest import (
    SECRET_ENV_NAME,
    SOURCE_PATH_PLACEHOLDER,
    TASK_PATH_SCHEME,
    BatchPhase,
    CasLocation,
    PhaseDone,
    PhaseManifest,
    SecretPayload,
    done_object,
    manifest_object,
    usage_object,
)
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.gcp_batch.runner import (
    _DOCKER_INFO_FORMAT,
    PhaseSetupError,
    _load_secret_from_env,
    resolve_job_config,
    run_phase,
)
from ge_core.gcp_batch.usage import PhaseUsage, UsageSampler
from ge_core.harbor.evidence import LOCAL_JOBS_SUBDIR
from ge_core.layer_manifest import put_run_tree
from ge_core.models.credential import CredentialMaterial
from ge_core.models.market import CredentialSource
from ge_core.ports.gateway_route import GatewayProtocol, GatewayRuntime
from ge_core.ports.runner import RunStatus

TASK_TOML = """schema_version = "1.4"

[task]
name = "ge/batch-probe"
version = "1.0.0"
description = "probe"
authors = []
keywords = []

[metadata]

[verifier]
environment_mode = "separate"
"""


def _fake_harbor(
    tmp_path: Path,
    *,
    exit_code: int = 0,
    trial_exception: str | None = None,
    agent_ran: bool = True,
    manifest_rows: list[dict[str, object]] | None = None,
) -> Path:
    """Writes a Harbor job dir under `jobs_dir/job_name`: *trial_exception* in its
    `exception_info`, no `agent_result` unless *agent_ran*, and *manifest_rows*."""
    agent_result = {"n_input_tokens": 10, "n_output_tokens": 2} if agent_ran else None
    exception = (
        {
            "exception_type": trial_exception,
            "exception_message": "verifier exceeded its timeout",
            "exception_traceback": "Traceback (most recent call last): ...",
            "occurred_at": "2026-11-01T23:41:22Z",
        }
        if trial_exception
        else None
    )
    script = tmp_path / "fake-harbor.py"
    script.write_text(
        textwrap.dedent(
            f"""\
            import json, os, pathlib, sys, yaml
            args = sys.argv[1:]
            config_path = pathlib.Path(args[args.index("-c") + 1])
            config = yaml.safe_load(config_path.read_text())
            job_dir = pathlib.Path(config["jobs_dir"]) / config["job_name"]
            for n in range(1, int(config.get("n_attempts") or 1) + 1):
                trial = job_dir / f"trial-{{n}}"
                (trial / "agent").mkdir(parents=True)
                (trial / "artifacts").mkdir()
                rows = {manifest_rows!r}
                if rows is not None:
                    (trial / "artifacts" / "manifest.json").write_text(json.dumps(rows))
                trial_id = f"00000000-0000-0000-0000-{{n:012d}}"
                (trial / "result.json").write_text(
                    json.dumps({{"id": trial_id, "exception_info": {exception!r},
                                "agent_result": {agent_result!r}}})
                )
                lock = {{"environment": {{"docker_image": "example/img:1"}}}}
                (trial / "lock.json").write_text(json.dumps(lock))
            result = {{"id": config["job_name"], "config": config}}
            (job_dir / "result.json").write_text(json.dumps(result))
            prefixes = ("OPENAI", "ANTHROPIC", "GE_BATCH")
            seen = {{k: v for k, v in os.environ.items() if k.startswith(prefixes)}}
            (job_dir / "seen-env.json").write_text(json.dumps(seen))
            agent_env = (config.get("agents") or [{{}}])[0].get("env") or {{}}
            (job_dir / "agent-env.json").write_text(json.dumps(sorted(agent_env)))
            raise SystemExit({exit_code})
            """
        )
    )
    binary = tmp_path / "harbor"
    binary.write_text(f'#!/bin/sh\nexec {sys.executable} {script} "$@"\n')
    binary.chmod(0o755)
    return binary


def _task_bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "task"
    (bundle / "environment").mkdir(parents=True)
    (bundle / "tests").mkdir()
    (bundle / "task.toml").write_text(TASK_TOML)
    (bundle / "instruction.md").write_text("do the thing\n")
    return bundle


def _stores(
    task_cas: LocalFileStorage, trees: LocalFileStorage
) -> Callable[[CasLocation], LocalFileStorage]:
    """`task_cas_for` over the two local stores, by the bucket a manifest names."""
    stores = {"task-cas": task_cas, "tree-cas": trees}
    return lambda location: stores[location.bucket]


async def _stage_agent_output(
    tmp_path: Path,
    trees: LocalFileStorage,
    agent_manifest: PhaseManifest,
    *,
    n_attempts: int = 1,
    manifest_rows: list[dict[str, object]] | None = None,
) -> str:
    """Write a job directory shaped like Harbor's and pack it via `put_run_tree`
    (the production function `run_phase` calls after `BatchPhase.AGENT`)."""
    # `_fake_harbor` generates a standalone CLI script; `test_phase_runs_fake_harbor_
    # packs_tree_and_writes_done` still covers that CLI -> `put_run_tree` path.
    job_dir = tmp_path / f"staged-{agent_manifest.job_id}"
    harbor_job = job_dir / LOCAL_JOBS_SUBDIR / str(agent_manifest.job_id)
    harbor_job.mkdir(parents=True)
    for n in range(1, n_attempts + 1):
        trial = harbor_job / f"trial-{n}"
        (trial / "agent").mkdir(parents=True)
        (trial / "artifacts").mkdir()
        if manifest_rows is not None:
            (trial / "artifacts" / "manifest.json").write_text(
                json.dumps(manifest_rows)
            )
        (trial / "result.json").write_text(
            json.dumps(
                {
                    "id": f"00000000-0000-0000-0000-{n:012d}",
                    "exception_info": None,
                    "agent_result": {"n_input_tokens": 10, "n_output_tokens": 2},
                }
            )
        )
        (trial / "lock.json").write_text(
            json.dumps({"environment": {"docker_image": "example/img:1"}})
        )
    (harbor_job / "result.json").write_text(
        json.dumps(
            {
                "id": str(agent_manifest.job_id),
                "config": {
                    **agent_manifest.harbor_job_config,
                    "n_attempts": n_attempts,
                },
            }
        )
    )
    return (await put_run_tree(trees, job_dir)).digest


async def _stage(
    tmp_path: Path, *, phase: BatchPhase, source_digest: str | None = None
) -> tuple[LocalNamedObjectStore, LocalFileStorage, LocalFileStorage, PhaseManifest]:
    task_cas = LocalFileStorage(tmp_path / "task-cas")
    trees = LocalFileStorage(tmp_path / "tree-cas")
    named = LocalNamedObjectStore(tmp_path / "named")
    stored = await task_cas.put_dir_layered(_task_bundle(tmp_path))
    config: dict = {
        "tasks": [{"path": f"{TASK_PATH_SCHEME}{stored.digest}"}],
        "agents": [{"name": "oracle"}],
        "n_attempts": 1,
    }
    if phase is BatchPhase.AGENT:
        config["verifier"] = {"disable": True}
    else:
        config["source_jobs"] = [
            {"action": "regrade", "type": "local", "path": SOURCE_PATH_PLACEHOLDER}
        ]
    manifest = PhaseManifest(
        job_id=uuid4(),
        phase=phase,
        harbor_job_config=config,
        task_archive_digests=[stored.digest],
        task_cas=CasLocation(bucket="task-cas", project="p"),
        tree_cas=CasLocation(bucket="tree-cas", project="p"),
        source_output_digest=source_digest,
        extra_env={"REWARDKIT_JUDGE": "codex"},
    )
    await named.write(
        manifest_object(manifest.job_id, phase), manifest.model_dump_json().encode()
    )
    return named, trees, task_cas, manifest


@pytest.mark.parametrize("phase", [BatchPhase.AGENT, BatchPhase.GRADER])
async def test_source_manifest_replacement_is_refused_before_staging(tmp_path, phase):
    from test_image_sources import source_task

    from ge_core.harbor.image_sources import ImageSourceError

    named, trees, task_cas, manifest = await _stage(tmp_path, phase=phase)
    stored = await task_cas.put_dir_layered(source_task(tmp_path / "source-task"))
    manifest.task_archive_digests = [stored.digest]
    manifest.images = {
        "alpine:3.22": "registry.example/foreign/image@sha256:" + "b" * 64
    }
    await named.write(
        manifest_object(manifest.job_id, phase), manifest.model_dump_json().encode()
    )

    def forbidden_stage(images):
        raise AssertionError("unapproved images must not reach Docker")

    with pytest.raises(ImageSourceError, match="task approval"):
        await run_phase(
            job_id=manifest.job_id,
            phase=phase,
            named=named,
            task_cas_for=_stores(task_cas, trees),
            work=tmp_path / "work",
            secret=None,
            stage=forbidden_stage,
        )


@pytest.mark.parametrize("protocol", [1, 2, 3])
async def test_agent_phase_runs_harbor_and_reports_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protocol
) -> None:
    harbor = _fake_harbor(tmp_path)
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    manifest.source_build_protocol = protocol
    remote = "us-east1-docker.pkg.dev/p/ge/ge-minimal@sha256:" + "d" * 64
    manifest = manifest.model_copy(update={"images": {"ge-minimal:0.1.0": remote}})
    await named.write(
        manifest_object(manifest.job_id, BatchPhase.AGENT),
        manifest.model_dump_json().encode(),
    )
    staged: list[dict[str, str]] = []
    secret = SecretPayload(
        credential=CredentialMaterial(
            env={"OPENAI_API_KEY": "sk-byo"}, source=CredentialSource.BYO_API_KEY
        )
    )
    done = await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work",
        secret=secret,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        collect_image_digests=lambda _dir, _refs, **_kw: {
            "example/img:1": "sha256:abc"
        },
        stage=staged.append,
    )
    assert staged == [{"ge-minimal:0.1.0": remote}]
    assert done.status is RunStatus.SUCCEEDED
    assert done.harbor_exit_code == 0
    assert done.image_digests == {"example/img:1": "sha256:abc"}
    # The Harbor the VM ran, which ingest stamps on the trials this phase graded.
    assert done.harbor_commit == running_harbor_commit()
    assert done.harbor_commit is not None
    persisted = PhaseDone.model_validate_json(
        await named.read(done_object(manifest.job_id, BatchPhase.AGENT))
    )
    assert persisted == done

    # The whole runner job dir round-trips through the batch CAS.
    restored = tmp_path / "restored"
    await trees.materialise_dir(done.output_digest, restored)
    job_out = restored / "jobs" / str(manifest.job_id)
    result = json.loads((job_out / "result.json").read_text())
    assert result["config"]["verifier"]["disable"] is True
    assert result["config"]["environment"]["type"] == "docker"
    assert result["config"]["tasks"][0]["path"] == str(
        bundle_path(tmp_path / "work" / "bundles", manifest.task_archive_digests[0])
    )
    # The BYO key reached the agent role through the channel, not the ambient env.
    assert json.loads((job_out / "agent-env.json").read_text()) == ["OPENAI_API_KEY"]
    seen = json.loads((job_out / "seen-env.json").read_text())
    assert "OPENAI_API_KEY" not in seen
    assert SECRET_ENV_NAME not in seen
    # No secret material survives in the shipped tree, but the shim's private
    # state does: it is the receipt the worker re-checks.
    assert not any(p.name.endswith("-channel.json") for p in restored.rglob("*"))
    assert not (restored / "secrets").exists()
    assert any(p.name == "hmac.key" for p in (restored / "evidence").rglob("*"))


async def test_grader_phase_materialises_agent_output_as_regrade_source(
    tmp_path: Path,
) -> None:
    harbor = _fake_harbor(tmp_path)
    # Stage an agent output tree via `put_run_tree`, the writer `run_phase` calls.
    named, trees, task_cas, agent_manifest = await _stage(
        tmp_path, phase=BatchPhase.AGENT
    )
    source_output_digest = await _stage_agent_output(tmp_path, trees, agent_manifest)
    grader_manifest = PhaseManifest(
        job_id=agent_manifest.job_id,
        phase=BatchPhase.GRADER,
        harbor_job_config={
            "tasks": list(agent_manifest.harbor_job_config["tasks"]),
            "source_jobs": [
                {"action": "regrade", "type": "local", "path": SOURCE_PATH_PLACEHOLDER}
            ],
        },
        task_archive_digests=agent_manifest.task_archive_digests,
        task_cas=agent_manifest.task_cas,
        tree_cas=agent_manifest.tree_cas,
        source_output_digest=source_output_digest,
    )
    await named.write(
        manifest_object(grader_manifest.job_id, BatchPhase.GRADER),
        grader_manifest.model_dump_json().encode(),
    )
    done = await run_phase(
        job_id=grader_manifest.job_id,
        phase=BatchPhase.GRADER,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work-grader",
        # The same per-job payload the agent phase received: the grader must
        # drop the agent credential rather than fail its launch on it.
        secret=SecretPayload(
            credential=CredentialMaterial(
                env={"OPENAI_API_KEY": "sk-byo"}, source=CredentialSource.BYO_API_KEY
            ),
            judge_credential=CredentialMaterial(
                env={"ANTHROPIC_API_KEY": "sk-judge"},
                source=CredentialSource.BYO_API_KEY,
            ),
        ),
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        collect_image_digests=lambda _dir, _refs, **_kw: {},
    )
    assert done.status is RunStatus.SUCCEEDED
    restored = tmp_path / "restored"
    await trees.materialise_dir(done.output_digest, restored)
    result = json.loads(
        (restored / "jobs" / str(grader_manifest.job_id) / "result.json").read_text()
    )
    source_path = Path(result["config"]["source_jobs"][0]["path"])
    assert source_path == tmp_path / "work-grader" / "source" / "jobs" / str(
        grader_manifest.job_id
    )
    assert (source_path / "result.json").is_file()


async def test_grader_regrade_resolves_a_foreign_job_id_source(
    tmp_path: Path,
) -> None:
    """182 finding #1: `source_job_id` must steer `resolve_job_config` and
    `run_phase` to the job that archived the tree, not this job's own id
    (Macroscope PR 244 review)."""
    harbor = _fake_harbor(tmp_path)
    named, trees, task_cas, agent_manifest = await _stage(
        tmp_path, phase=BatchPhase.AGENT
    )
    source_output_digest = await _stage_agent_output(tmp_path, trees, agent_manifest)
    # A regrade replacement job: a fresh id, distinct from the one whose
    # CAS tree actually archived the retained output.
    grader_manifest = PhaseManifest(
        job_id=uuid4(),
        phase=BatchPhase.GRADER,
        harbor_job_config={
            "tasks": list(agent_manifest.harbor_job_config["tasks"]),
            "source_jobs": [
                {"action": "regrade", "type": "local", "path": SOURCE_PATH_PLACEHOLDER}
            ],
        },
        task_archive_digests=agent_manifest.task_archive_digests,
        task_cas=agent_manifest.task_cas,
        tree_cas=agent_manifest.tree_cas,
        source_output_digest=source_output_digest,
        source_job_id=agent_manifest.job_id,
    )
    await named.write(
        manifest_object(grader_manifest.job_id, BatchPhase.GRADER),
        grader_manifest.model_dump_json().encode(),
    )
    done = await run_phase(
        job_id=grader_manifest.job_id,
        phase=BatchPhase.GRADER,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work-grader",
        secret=SecretPayload(
            judge_credential=CredentialMaterial(
                env={"ANTHROPIC_API_KEY": "sk-judge"},
                source=CredentialSource.BYO_API_KEY,
            ),
        ),
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        collect_image_digests=lambda _dir, _refs, **_kw: {},
    )
    assert done.status is RunStatus.SUCCEEDED
    restored = tmp_path / "restored"
    await trees.materialise_dir(done.output_digest, restored)
    result = json.loads(
        (restored / "jobs" / str(grader_manifest.job_id) / "result.json").read_text()
    )
    # The resolved source path names the *agent* job's id, not the
    # regrade replacement's own -- that is the id the archived tree uses.
    source_path = Path(result["config"]["source_jobs"][0]["path"])
    assert source_path == tmp_path / "work-grader" / "source" / "jobs" / str(
        agent_manifest.job_id
    )
    assert (source_path / "result.json").is_file()


async def test_grader_regrade_of_one_trial_sees_only_that_trial(
    tmp_path: Path,
) -> None:
    """A trial-level regrade of a run that packed two attempts hands Harbor a
    source holding only the named trial, so its sibling is never rescored."""
    harbor = _fake_harbor(tmp_path)
    named, trees, task_cas, agent_manifest = await _stage(
        tmp_path, phase=BatchPhase.AGENT
    )
    agent_manifest = agent_manifest.model_copy(
        update={
            "harbor_job_config": {**agent_manifest.harbor_job_config, "n_attempts": 2}
        }
    )
    await named.write(
        manifest_object(agent_manifest.job_id, BatchPhase.AGENT),
        agent_manifest.model_dump_json().encode(),
    )
    source_output_digest = await _stage_agent_output(
        tmp_path, trees, agent_manifest, n_attempts=2
    )
    grader_manifest = PhaseManifest(
        job_id=uuid4(),
        phase=BatchPhase.GRADER,
        harbor_job_config={
            "tasks": list(agent_manifest.harbor_job_config["tasks"]),
            "source_jobs": [
                {"action": "regrade", "type": "local", "path": SOURCE_PATH_PLACEHOLDER}
            ],
        },
        task_archive_digests=agent_manifest.task_archive_digests,
        task_cas=agent_manifest.task_cas,
        tree_cas=agent_manifest.tree_cas,
        source_output_digest=source_output_digest,
        source_job_id=agent_manifest.job_id,
        source_trial_name="trial-2",
    )
    await named.write(
        manifest_object(grader_manifest.job_id, BatchPhase.GRADER),
        grader_manifest.model_dump_json().encode(),
    )
    done = await run_phase(
        job_id=grader_manifest.job_id,
        phase=BatchPhase.GRADER,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work-grader",
        secret=SecretPayload(
            judge_credential=CredentialMaterial(
                env={"ANTHROPIC_API_KEY": "sk-judge"},
                source=CredentialSource.BYO_API_KEY,
            ),
        ),
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        collect_image_digests=lambda _dir, _refs, **_kw: {},
    )
    assert done.status is RunStatus.SUCCEEDED
    restored = tmp_path / "restored"
    await trees.materialise_dir(done.output_digest, restored)
    result = json.loads(
        (restored / "jobs" / str(grader_manifest.job_id) / "result.json").read_text()
    )
    source_path = Path(result["config"]["source_jobs"][0]["path"])
    archived = tmp_path / "work-grader" / "source" / "jobs" / str(agent_manifest.job_id)
    assert sorted(p.name for p in archived.iterdir() if p.is_dir()) == [
        "trial-1",
        "trial-2",
    ]
    assert sorted(p.name for p in source_path.iterdir()) == ["trial-2"]
    assert (source_path / "trial-2").resolve() == (archived / "trial-2").resolve()


async def test_harbor_failure_is_reported_not_raised(tmp_path: Path) -> None:
    harbor = _fake_harbor(tmp_path, exit_code=3)
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    done = await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        collect_image_digests=lambda _dir, _refs, **_kw: {},
    )
    assert done.status is RunStatus.FAILED
    assert done.harbor_exit_code == 3
    assert await named.exists(done_object(manifest.job_id, BatchPhase.AGENT))


@pytest.mark.parametrize(("agent_ran", "without"), [(True, 0), (False, 1)])
async def test_usage_counts_the_trials_that_recorded_no_agent_output(
    tmp_path: Path, agent_ran: bool, without: int
) -> None:
    """A task image that never built leaves a trial with no agent output, and usage.json
    counts it beside the trials; the adapter decides from both whether a grader runs."""
    harbor = _fake_harbor(
        tmp_path, trial_exception="TaskImageBuildError", agent_ran=agent_ran
    )
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    done = await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        collect_image_digests=lambda _dir, _refs, **_kw: {},
        usage=_Sampled(),
    )
    assert done.status is RunStatus.SUCCEEDED
    usage = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest.job_id, BatchPhase.AGENT))
    )
    assert (usage.trials, usage.trials_without_agent_output) == (1, without)


@pytest.mark.parametrize(
    ("statuses", "failed"),
    [(["ok"], 0), (["failed"], 1), (["failed", "ok"], 0), (["ok", "failed"], 1)],
)
async def test_usage_counts_the_trials_whose_artifact_collection_failed(
    tmp_path: Path, statuses: list[str], failed: int
) -> None:
    """A failed collection (a full boot disk, trial 3a9217b9) leaves Harbor's phase
    succeeded; usage.json counts the trial by each destination's latest row."""
    harbor = _fake_harbor(
        tmp_path,
        manifest_rows=[convention_row(), *(copy_row(status) for status in statuses)],
    )
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    done = await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        collect_image_digests=lambda _dir, _refs, **_kw: {},
        usage=_Sampled(),
    )
    assert done.status is RunStatus.SUCCEEDED
    usage = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest.job_id, BatchPhase.AGENT))
    )
    assert (usage.trials, usage.trials_with_failed_collection) == (1, failed)


async def test_a_grader_phase_does_not_count_failed_collections(tmp_path: Path) -> None:
    """Only the agent phase's transition reads the count, so a grader phase never walks
    its trials' manifests for it, even when one records a failed copy."""
    rows = [convention_row(), copy_row("failed")]
    harbor = _fake_harbor(tmp_path, manifest_rows=rows)
    named, trees, task_cas, agent = await _stage(tmp_path, phase=BatchPhase.AGENT)
    source_output_digest = await _stage_agent_output(
        tmp_path, trees, agent, manifest_rows=rows
    )
    grader = PhaseManifest(
        job_id=agent.job_id,
        phase=BatchPhase.GRADER,
        harbor_job_config={
            "tasks": list(agent.harbor_job_config["tasks"]),
            "source_jobs": [
                {"action": "regrade", "type": "local", "path": SOURCE_PATH_PLACEHOLDER}
            ],
        },
        task_archive_digests=agent.task_archive_digests,
        task_cas=agent.task_cas,
        tree_cas=agent.tree_cas,
        source_output_digest=source_output_digest,
    )
    await named.write(
        manifest_object(grader.job_id, BatchPhase.GRADER),
        grader.model_dump_json().encode(),
    )
    done = await run_phase(
        job_id=grader.job_id,
        phase=BatchPhase.GRADER,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work-grader",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        collect_image_digests=lambda _dir, _refs, **_kw: {},
        usage=_Sampled(),
    )
    assert done.status is RunStatus.SUCCEEDED
    usage = PhaseUsage.model_validate_json(
        await named.read(usage_object(grader.job_id, BatchPhase.GRADER))
    )
    assert (usage.trials, usage.trials_with_failed_collection) == (1, 0)


async def test_grader_without_source_digest_is_a_setup_error(tmp_path: Path) -> None:
    harbor = _fake_harbor(tmp_path)
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.GRADER)
    with pytest.raises(PhaseSetupError):
        await run_phase(
            job_id=manifest.job_id,
            phase=BatchPhase.GRADER,
            named=named,
            task_cas_for=_stores(task_cas, trees),
            work=tmp_path / "work",
            secret=None,
            harbor_bin=str(harbor),
            poll_seconds=0.05,
        )
    assert not await named.exists(done_object(manifest.job_id, BatchPhase.GRADER))


def test_resolve_job_config_refuses_undeclared_digest() -> None:
    manifest = PhaseManifest(
        job_id=uuid4(),
        phase=BatchPhase.AGENT,
        harbor_job_config={"tasks": [{"path": f"{TASK_PATH_SCHEME}sha256:{'0' * 64}"}]},
        task_archive_digests=[],
        task_cas=CasLocation(bucket="b", project="p"),
    )
    with pytest.raises(PhaseSetupError):
        resolve_job_config(manifest, bundle_root=Path("/b"), source_root=Path("/s"))


def test_secret_payload_is_popped_from_the_environment() -> None:
    env = {
        SECRET_ENV_NAME: SecretPayload(litellm_key="lk").model_dump_json(),
        "PATH": "/bin",
    }
    payload = _load_secret_from_env(env)
    assert payload is not None and payload.litellm_key == "lk"
    assert SECRET_ENV_NAME not in env
    assert "lk" not in repr(payload)


def test_a_mismatched_secret_payload_fails_without_echoing_values() -> None:
    """Live 2026-09-03: a stale runner image logged part of a gateway key via the
    pydantic error; the failure now names the fields only."""
    raw = '{"litellm_key": "lk-secret", "future_field": {"key": "sk-live"}}'
    env = {SECRET_ENV_NAME: raw}
    with pytest.raises(PhaseSetupError) as info:
        _load_secret_from_env(env)
    text = str(info.value)
    assert "future_field" in text and "RUNNER_IMAGE" in text
    assert "sk-live" not in text and "lk-secret" not in text
    assert SECRET_ENV_NAME not in env


@pytest.mark.parametrize(
    ("protocol", "key_env"),
    [
        (GatewayProtocol.OPENAI_COMPATIBLE, "OPENAI_API_KEY"),
        (GatewayProtocol.ANTHROPIC_COMPATIBLE, "ANTHROPIC_API_KEY"),
    ],
)
def test_gateway_runtime_round_trips_as_one_typed_secret(
    protocol: GatewayProtocol, key_env: str
) -> None:
    canary = "gateway-secret-canary"
    encoded = SecretPayload(
        gateway_runtime=GatewayRuntime(
            key=canary, base_url="https://gateway.example", protocol=protocol
        )
    ).model_dump_json()

    payload = SecretPayload.model_validate_json(encoded)

    assert payload.gateway_runtime is not None
    assert payload.gateway_runtime.as_env()[key_env] == canary
    assert canary not in repr(payload)


def test_secret_payload_round_trips_the_context_length() -> None:
    """The window the worker set on the runtime reaches the runner unchanged."""
    encoded = SecretPayload(
        gateway_runtime=GatewayRuntime(
            key="gateway-secret-canary",
            base_url="https://gateway.example",
            context_length=128_000,
        )
    ).model_dump_json()

    payload = SecretPayload.model_validate_json(encoded)

    assert payload.gateway_runtime is not None
    assert payload.gateway_runtime.context_length == 128_000


def test_secret_payload_from_before_the_field_still_loads() -> None:
    """The JSON `GcpBatchRunner` wrote before the runtime carried a context length."""
    encoded = (
        '{"credential":null,"judge_credential":null,"litellm_key":null,'
        '"gateway_runtime":{"key":"gateway-secret-canary",'
        '"base_url":"https://gateway.example","protocol":"openai_compatible"}}'
    )

    payload = SecretPayload.model_validate_json(encoded)

    assert payload.gateway_runtime is not None
    assert payload.gateway_runtime.context_length is None
    assert payload.gateway_runtime.as_env()["OPENAI_API_KEY"] == "gateway-secret-canary"


@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_stop_event_cancels_a_running_phase(
    tmp_path: Path, monkeypatch, cleanup_fails
) -> None:
    if cleanup_fails:

        async def broken_cleanup(state):
            raise RuntimeError("cleanup unavailable")

        monkeypatch.setattr(
            "ge_core.gcp_batch.runner.cleanup_image_builds", broken_cleanup
        )
    script = tmp_path / "slow-harbor.py"
    script.write_text("import time\ntime.sleep(60)\n")
    harbor = tmp_path / "harbor"
    harbor.write_text(f'#!/bin/sh\nexec {sys.executable} {script} "$@"\n')
    harbor.chmod(0o755)
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    stop = asyncio.Event()

    async def _trip() -> None:
        await asyncio.sleep(0.5)
        stop.set()

    asyncio.get_running_loop().create_task(_trip())
    done = await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        stop=stop,
        collect_image_digests=lambda _dir, _refs, **_kw: {},
    )
    assert done.status is RunStatus.CANCELLED
    if cleanup_fails:
        assert "cleanup unavailable" in done.error


def test_stage_images_pulls_then_tags_under_the_local_name(tmp_path: Path) -> None:
    from ge_core.gcp_batch.runner import stage_images

    log = tmp_path / "docker.log"
    fake = tmp_path / "docker"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    fake.chmod(0o755)
    remote = "us-east1-docker.pkg.dev/p/ge/ge-minimal@sha256:" + "a" * 64
    stage_images({"ge-minimal:0.1.0": remote}, docker=str(fake))
    assert log.read_text().splitlines() == [
        f"info --format {_DOCKER_INFO_FORMAT}",
        f"pull {remote}",
        f"tag {remote} ge-minimal:0.1.0",
    ]


def test_stage_images_never_tags_onto_a_digest_reference(tmp_path: Path) -> None:
    """`docker tag` refuses a digest target (job 10807b35): such a local name is the
    pulled registry reference and is not tagged."""
    from ge_core.gcp_batch.runner import stage_images

    log = tmp_path / "docker.log"
    fake = tmp_path / "docker"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    fake.chmod(0o755)
    digest = "sha256:" + "b" * 64
    remote = f"us-east1-docker.pkg.dev/p/ge/mcp-atlas-env@{digest}"
    stage_images({f"mcp-atlas-env:0.2.0@{digest}": remote}, docker=str(fake))
    assert log.read_text().splitlines() == [
        f"info --format {_DOCKER_INFO_FORMAT}",
        f"pull {remote}",
    ]


_CONTAINERD_INFO = '[["driver-type","io.containerd.snapshotter.v1"]]\tlinux/x86_64'
_LAYER_A, _LAYER_B, _LAYER_C = "1a2b3c4d5e6f", "2b3c4d5e6f70", "3c4d5e6f7081"
_PULL_DIGEST = "sha256:" + "d" * 64


def _fake_docker(
    tmp_path: Path, *, info: str | None, pull: list[str], pull_exit: int = 0
) -> tuple[Path, Path]:
    """A `docker` whose `info` prints *info* (exit 1 when None) and whose `pull` prints
    *pull* on stdout, an error line on stderr when it fails, then exits *pull_exit*."""
    log = tmp_path / "docker.log"
    fake = tmp_path / "docker"
    (tmp_path / "info.txt").write_text(info or "")
    (tmp_path / "pull.txt").write_text("".join(f"{line}\n" for line in pull))
    fake.write_text(
        textwrap.dedent(f"""\
            #!/bin/sh
            echo "$@" >> {log}
            case "$1" in
              info) [ -s {tmp_path}/info.txt ] || exit 1; cat {tmp_path}/info.txt;;
              pull) cat {tmp_path}/pull.txt; [ {pull_exit} = 0 ] || echo boom >&2
                    exit {pull_exit};;
            esac
            """)
    )
    fake.chmod(0o755)
    return fake, log


def _qa_pull(remote: str) -> list[str]:
    """Non-TTY `docker pull` lines shaped like QA-STA-988-STORE's containerd output."""
    return [
        f"{_PULL_DIGEST}: Pulling from p/ge/sidecar",
        f"{_LAYER_A}: Already exists",
        f"{_LAYER_B}: Pulling fs layer",
        f"{_LAYER_C}: Pulling fs layer",
        f"{_LAYER_B}: Download complete",
        f"{_LAYER_C}: Download complete",
        f"{_LAYER_B}: Pull complete",
        f"{_LAYER_C}: Pull complete",
        f"Digest: {_PULL_DIGEST}",
        f"Status: Downloaded newer image for {remote}",
        remote,
    ]


_REMOTE = f"us-east1-docker.pkg.dev/p/ge/sidecar@{_PULL_DIGEST}"


def _docker_calls(remote: str, *, tag: str | None, info: bool = True) -> list[str]:
    """The exact ordered docker calls `stage_images` makes for one image: `info`, the
    pull and, when *tag* is given, the tag onto that local name."""
    calls = [f"info --format {_DOCKER_INFO_FORMAT}"] if info else []
    calls.append(f"pull {remote}")
    return [*calls, f"tag {remote} {tag}"] if tag else calls


def test_stage_images_returns_fetched_and_cached_layers_on_the_containerd_store(
    tmp_path: Path,
) -> None:
    """QA-STA-988-STORE: on the containerd store `Download complete` is a fetched layer
    and `Already exists` a cached one; the pull runs without `--quiet`."""
    from ge_core.gcp_batch.registry import PullEvidence
    from ge_core.gcp_batch.runner import stage_images

    fake, log = _fake_docker(tmp_path, info=_CONTAINERD_INFO, pull=_qa_pull(_REMOTE))
    pulls = stage_images({"sidecar:1": _REMOTE}, docker=str(fake))
    assert pulls == [
        PullEvidence(
            reference=_REMOTE,
            platform="linux/amd64",
            manifest_digest=_PULL_DIGEST,
            layers=frozenset({_LAYER_B, _LAYER_C}),
        )
    ]
    assert log.read_text().splitlines() == _docker_calls(_REMOTE, tag="sidecar:1")


def test_stage_images_reads_an_up_to_date_pull_as_a_verified_zero(
    tmp_path: Path,
) -> None:
    """A repeat pull prints no layer and `Image is up to date`: cached, zero layers."""
    from ge_core.gcp_batch.runner import stage_images

    lines = [
        f"{_PULL_DIGEST}: Pulling from p/ge/sidecar",
        f"Digest: {_PULL_DIGEST}",
        f"Status: Image is up to date for {_REMOTE}",
        _REMOTE,
    ]
    fake, _ = _fake_docker(tmp_path, info=_CONTAINERD_INFO, pull=lines)
    pulls = stage_images({"sidecar:1": _REMOTE}, docker=str(fake))
    assert pulls is not None
    [pull] = pulls
    assert pull is not None and pull.layers == frozenset()


@pytest.mark.parametrize(
    "lines",
    [
        # One line the pinned CLI's statuses do not name.
        [*_qa_pull(_REMOTE)[:-1], "What's next: try something", _REMOTE],
        [f"{_LAYER_B}: Unpacking", *_qa_pull(_REMOTE)],
        # `Pull complete` alone can describe a cached layer on containerd.
        [f"{_LAYER_B}: Pull complete", f"Digest: {_PULL_DIGEST}", _REMOTE],
        # A layer both fetched and cached, and a pull naming no layer or up-to-date.
        [f"{_LAYER_A}: Already exists", f"{_LAYER_A}: Download complete", _REMOTE],
        [f"Digest: {_PULL_DIGEST}", f"Status: Downloaded newer image for {_REMOTE}"],
        [f"Digest: {_PULL_DIGEST}", f"Digest: sha256:{'e' * 64}", _REMOTE],
        # Contradictory outcomes: up to date and downloaded, or up to date with a fetch.
        [f"Status: Image is up to date for {_REMOTE}",
         f"Status: Downloaded newer image for {_REMOTE}", _REMOTE],
        [f"{_LAYER_B}: Download complete",
         f"Status: Image is up to date for {_REMOTE}", _REMOTE],
    ],
    ids=["unknown-line", "unknown-status", "pull-complete-only", "both", "no-layer",
         "two-digests", "up-to-date-and-newer", "up-to-date-with-download"],
)  # fmt: skip
def test_stage_images_withholds_an_ambiguous_pull(
    tmp_path: Path, lines: list[str]
) -> None:
    """Any line or layer outcome the parser cannot place withholds that pull (None),
    never a fetched or cached claim, while the image is still staged."""
    from ge_core.gcp_batch.runner import stage_images

    fake, log = _fake_docker(tmp_path, info=_CONTAINERD_INFO, pull=lines)
    assert stage_images({"sidecar:1": _REMOTE}, docker=str(fake)) == [None]
    assert log.read_text().splitlines() == _docker_calls(_REMOTE, tag="sidecar:1")


@pytest.mark.parametrize(
    "info",
    [
        None,  # `docker info` exits nonzero
        "not json\tlinux/amd64",
        '[["Backing Filesystem","extfs"]]\tlinux/amd64',  # classic overlay2 store
        '[["driver-type","io.containerd.snapshotter.v1"]]\tlinux/',
    ],
    ids=["nonzero", "malformed", "overlay2", "blank-arch"],
)
def test_stage_images_has_no_evidence_off_the_verified_store(
    tmp_path: Path, info: str | None
) -> None:
    """Only the containerd store's statuses were verified on Batch; any other store or
    an unreadable `docker info` yields no evidence and still stages every image."""
    from ge_core.gcp_batch.runner import stage_images

    fake, log = _fake_docker(tmp_path, info=info, pull=_qa_pull(_REMOTE))
    assert stage_images({"sidecar:1": _REMOTE}, docker=str(fake)) is None
    assert log.read_text().splitlines() == _docker_calls(_REMOTE, tag="sidecar:1")


def test_stage_images_has_no_evidence_when_docker_info_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hung `docker info` is no evidence, never a failed phase."""
    from ge_core.gcp_batch import runner

    real_run = subprocess.run

    def hung_info(args, **kwargs):
        """Time out only the `docker info` call."""
        if args[1] == "info":
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        return real_run(args, **kwargs)

    monkeypatch.setattr(runner.subprocess, "run", hung_info)
    fake, log = _fake_docker(tmp_path, info=_CONTAINERD_INFO, pull=_qa_pull(_REMOTE))
    assert runner.stage_images({"sidecar:1": _REMOTE}, docker=str(fake)) is None
    # The hung `info` never reached the fake; the pull and tag still ran.
    expected = _docker_calls(_REMOTE, tag="sidecar:1", info=False)
    assert log.read_text().splitlines() == expected


def test_stage_images_fails_a_pull_after_a_completed_layer_as_before(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """A pull that fetched one layer and then failed still raises `CalledProcessError`,
    and its stderr still reaches the VM log rather than the parser."""
    from ge_core.gcp_batch.runner import stage_images

    lines = [f"{_LAYER_B}: Pulling fs layer", f"{_LAYER_B}: Download complete"]
    fake, log = _fake_docker(tmp_path, info=_CONTAINERD_INFO, pull=lines, pull_exit=1)
    with pytest.raises(subprocess.CalledProcessError) as raised:
        stage_images({"sidecar:1": _REMOTE}, docker=str(fake))
    assert raised.value.returncode == 1
    assert "boom" in capfd.readouterr().err
    assert log.read_text().splitlines() == _docker_calls(_REMOTE, tag=None)


def test_stage_images_kills_a_pull_past_its_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pull keeps its one-shot deadline: past it the pull is killed and
    `TimeoutExpired` raised, as `subprocess.run(timeout=...)` did."""
    from ge_core.gcp_batch import runner

    monkeypatch.setattr(runner, "_PULL_TIMEOUT_SECONDS", 0.2)
    fake = tmp_path / "docker"
    fake.write_text(
        "#!/bin/sh\n"
        f"[ \"$1\" = info ] && {{ printf '%s\\n' '{_CONTAINERD_INFO}'; exit 0; }}\n"
        "exec sleep 30\n"
    )
    fake.chmod(0o755)
    with pytest.raises(subprocess.TimeoutExpired):
        runner.stage_images({"sidecar:1": _REMOTE}, docker=str(fake))


async def test_batch_passes_digest_aliases_to_harbor_pinning(tmp_path, monkeypatch):
    """The task's digest alias resolves to the staged registry digest in Harbor."""
    harbor = _fake_harbor(tmp_path)
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    digest = "sha256:" + "a" * 64
    alias = f"env:0.2.0@{digest}"
    remote = f"us-east1-docker.pkg.dev/p/ge/env@{digest}"
    manifest.images = {alias: remote}
    await named.write(
        manifest_object(manifest.job_id, manifest.phase),
        manifest.model_dump_json().encode(),
    )
    monkeypatch.setattr(
        "ge_core.adapters.local_runner.stage_local_images", lambda *args, **kwargs: []
    )
    done = await run_phase(
        job_id=manifest.job_id,
        phase=manifest.phase,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        collect_image_digests=lambda _dir, _refs, **_kw: {},
        stage=lambda _images: None,
    )
    assert done.status is RunStatus.SUCCEEDED
    restored = tmp_path / "restored"
    await trees.materialise_dir(done.output_digest, restored)
    result = json.loads(
        (restored / "jobs" / str(manifest.job_id) / "result.json").read_text()
    )
    environment = result["config"]["environment"]
    assert (
        environment["import_path"]
        == "ge_core.harbor.pinned_environment:PinnedDockerEnvironment"
    )
    assert environment["kwargs"]["frozen_images"] == {alias: remote}


async def test_batch_rejects_a_digest_alias_with_no_target_digest_before_staging(
    tmp_path,
):
    """An injected stage cannot let an unpinned target reach Harbor's overlay."""
    from pydantic import ValidationError

    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    alias = f"org/image@sha256:{'a' * 64}"
    remote = "us-east1-docker.pkg.dev/p/ge/env:1"
    manifest.images = {alias: remote}
    await named.write(
        manifest_object(manifest.job_id, manifest.phase),
        manifest.model_dump_json().encode(),
    )

    def fail_if_staged(_images):
        """Stop the baseline before it can start Harbor."""
        raise AssertionError("staging reached")

    with pytest.raises(ValidationError, match="digest"):
        await run_phase(
            job_id=manifest.job_id,
            phase=manifest.phase,
            named=named,
            task_cas_for=_stores(task_cas, trees),
            work=tmp_path / "work",
            secret=None,
            stage=fail_if_staged,
        )


@pytest.mark.parametrize("tag", ["", ":0.2.0"])
async def test_batch_receipt_records_digest_alias_using_staged_reference(
    tmp_path, monkeypatch, tag
):
    """An untaggable digest alias keeps its image ID in the phase receipt."""
    harbor = _fake_harbor(tmp_path)
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    digest = "sha256:" + "a" * 64
    alias = f"env{tag}@{digest}"
    remote = f"us-east1-docker.pkg.dev/p/ge/env@{digest}"
    image_id = "sha256:" + "b" * 64
    manifest.images = {alias: remote}
    await named.write(
        manifest_object(manifest.job_id, manifest.phase),
        manifest.model_dump_json().encode(),
    )
    monkeypatch.setattr(
        "ge_core.adapters.local_runner.stage_local_images", lambda *args, **kwargs: []
    )
    real_run = subprocess.run
    inspected = []

    def docker_inspect(argv, **kwargs):
        """Only the registry digest is present in the fake daemon."""
        if argv[:3] == ["docker", "image", "inspect"]:
            inspected.append(argv[-1])
            if argv[-1] == remote:
                return subprocess.CompletedProcess(argv, 0, image_id + "\n", "")
            return subprocess.CompletedProcess(argv, 1, "", "no such image")
        return real_run(argv, **kwargs)

    monkeypatch.setattr("ge_core.gcp_batch.runner.subprocess.run", docker_inspect)
    done = await run_phase(
        job_id=manifest.job_id,
        phase=manifest.phase,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        stage=lambda _images: None,
    )
    assert done.image_digests[alias] == image_id
    assert remote in inspected
    assert alias not in inspected
    persisted = PhaseDone.model_validate_json(
        await named.read(done_object(manifest.job_id, manifest.phase))
    )
    assert persisted.image_digests[alias] == image_id


@pytest.mark.parametrize("exit_code", [0, 3])
async def test_source_cleanup_failure_retains_evidence_and_fails_phase(
    tmp_path, monkeypatch, exit_code
):
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)

    async def broken_cleanup(state):
        raise RuntimeError("builder is still live")

    monkeypatch.setattr("ge_core.gcp_batch.runner.cleanup_image_builds", broken_cleanup)
    done = await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work",
        secret=None,
        harbor_bin=str(_fake_harbor(tmp_path, exit_code=exit_code)),
        poll_seconds=0.05,
        collect_image_digests=lambda *_, **_kw: {},
        stage=lambda _: None,
    )
    assert done.harbor_exit_code == exit_code
    if exit_code:
        assert "3" in done.error
    assert done.status is RunStatus.FAILED
    assert "builder is still live" in done.error
    assert done.output_digest.startswith("sha256:")
    assert await named.exists(done_object(manifest.job_id, BatchPhase.AGENT))


@pytest.mark.parametrize("phase", [BatchPhase.AGENT, BatchPhase.GRADER])
@pytest.mark.parametrize("protocol", [1, 2])
async def test_legacy_protocol_source_is_refused_before_staging(
    tmp_path, phase, protocol
):
    from test_image_sources import source_task

    named, trees, task_cas, manifest = await _stage(tmp_path, phase=phase)
    stored = await task_cas.put_dir_layered(source_task(tmp_path / "source-task"))
    manifest.task_archive_digests = [stored.digest]
    manifest.source_build_protocol = protocol
    await named.write(
        manifest_object(manifest.job_id, phase), manifest.model_dump_json().encode()
    )
    with pytest.raises(PhaseSetupError, match="requires source-build protocol 3"):
        await run_phase(
            job_id=manifest.job_id,
            phase=phase,
            named=named,
            task_cas_for=_stores(task_cas, trees),
            work=tmp_path / "work",
            secret=None,
            stage=lambda _: pytest.fail("legacy source reached staging"),
        )


async def _overlay_manifest(
    tmp_path: Path, *, declared: bool
) -> tuple[LocalNamedObjectStore, LocalFileStorage, LocalFileStorage, PhaseManifest]:
    """An agent manifest whose agent names one folder of a stored skill overlay."""
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    overlay = tmp_path / "overlay" / "review-security"
    overlay.mkdir(parents=True)
    (overlay / "SKILL.md").write_text("# Security reviewer, edited\n")
    stored = await task_cas.put_dir_layered(tmp_path / "overlay")
    config = dict(manifest.harbor_job_config)
    config["agents"] = [
        {
            "name": "oracle",
            "skills": [skill_reference(stored.digest, "review-security")],
        }
    ]
    manifest = manifest.model_copy(
        update={
            "harbor_job_config": config,
            "skill_overlay_digests": [stored.digest] if declared else [],
        }
    )
    await named.write(
        manifest_object(manifest.job_id, BatchPhase.AGENT),
        manifest.model_dump_json().encode(),
    )
    return named, trees, task_cas, manifest


async def test_a_skill_overlay_is_written_to_disk_and_handed_to_harbor(
    tmp_path: Path,
) -> None:
    """Skill overlays (2026-10-08): the agent's overlay entry reaches Harbor as the
    folder the VM materialised, holding the uploaded files."""
    named, trees, task_cas, manifest = await _overlay_manifest(tmp_path, declared=True)
    done = await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work",
        secret=None,
        harbor_bin=str(_fake_harbor(tmp_path)),
        poll_seconds=0.05,
        collect_image_digests=lambda _dir, _refs, **_kw: {},
        stage=lambda _images: None,
    )

    restored = tmp_path / "restored"
    await trees.materialise_dir(done.output_digest, restored)
    result = json.loads(
        (restored / "jobs" / str(manifest.job_id) / "result.json").read_text()
    )
    folder = (
        bundle_path(tmp_path / "work" / "bundles", manifest.skill_overlay_digests[0])
        / "review-security"
    )
    assert result["config"]["agents"][0]["skills"] == [str(folder)]
    assert (folder / "SKILL.md").read_text() == "# Security reviewer, edited\n"


async def test_a_skill_overlay_the_manifest_does_not_declare_is_refused(
    tmp_path: Path,
) -> None:
    """Only overlays the control plane declared are fetched, as for task digests."""
    named, trees, task_cas, manifest = await _overlay_manifest(tmp_path, declared=False)

    with pytest.raises(PhaseSetupError, match="undeclared skill overlay"):
        await run_phase(
            job_id=manifest.job_id,
            phase=BatchPhase.AGENT,
            named=named,
            task_cas_for=_stores(task_cas, trees),
            work=tmp_path / "work",
            secret=None,
            harbor_bin=str(_fake_harbor(tmp_path)),
            poll_seconds=0.05,
            collect_image_digests=lambda _dir, _refs, **_kw: {},
            stage=lambda _images: None,
        )


def test_runner_fetches_role_payload_from_version_reference(monkeypatch):
    """The trusted runner fetches secrets without Batch expanding them into argv."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    from google.cloud import secretmanager

    version = "projects/p/secrets/job/versions/latest"
    read = Mock(
        return_value=SimpleNamespace(
            payload=SimpleNamespace(
                data=SecretPayload(litellm_key="private-canary")
                .model_dump_json()
                .encode()
            )
        )
    )
    close = Mock()
    monkeypatch.setattr(
        secretmanager,
        "SecretManagerServiceClient",
        lambda: SimpleNamespace(
            access_secret_version=read, transport=SimpleNamespace(close=close)
        ),
    )
    env = {"GE_BATCH_SECRET_VERSION": version, "PATH": "/bin"}
    payload = _load_secret_from_env(env)
    assert payload is not None and payload.litellm_key == "private-canary"
    assert env == {"PATH": "/bin"}
    read.assert_called_once_with(name=version)
    close.assert_called_once_with()


async def test_a_manifest_naming_no_tree_cas_is_refused(tmp_path: Path) -> None:
    """#710: trees live only in the shared CAS, so a manifest that names none is
    refused before Harbor runs, never sent to the batch bucket."""
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    manifest = manifest.model_copy(update={"tree_cas": None})
    await named.write(
        manifest_object(manifest.job_id, BatchPhase.AGENT),
        manifest.model_dump_json().encode(),
    )
    with pytest.raises(PhaseSetupError, match="no shared CAS"):
        await run_phase(
            job_id=manifest.job_id,
            phase=BatchPhase.AGENT,
            named=named,
            task_cas_for=_stores(task_cas, trees),
            work=tmp_path / "work",
            secret=None,
            stage=lambda _: pytest.fail("a tree-less manifest reached staging"),
        )


async def _run_disk_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, used: list, usage=None
):
    """One agent phase whose boot disk reads *used* GiB in turn, of 56 GiB."""
    from collections import namedtuple

    disk = namedtuple("disk", "total used free")
    readings = iter(used)
    monkeypatch.setattr(
        "ge_core.gcp_batch.runner.shutil.disk_usage",
        lambda _path: disk(56 * 1024**3, next(readings) * 1024**3, 0),
    )
    harbor = _fake_harbor(tmp_path)
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        stage=lambda _images: None,
        usage=usage,
    )
    return named, manifest


async def test_a_phase_ships_its_disk_use_from_before_image_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Six grader jobs filled 50-56 GB; Codex on #1295: a reading taken after the build
    cleanup misses the peak, so one is taken before it too, and ships in the job dir."""
    await _run_disk_phase(tmp_path, monkeypatch, [12, 52, 40])
    [written] = (tmp_path / "work").rglob("disk.json")
    assert json.loads(written.read_text()) == {
        "used_gib": {"staged": 12, "before_cleanup": 52, "finished": 40},
        "total_gib": 56,
    }


async def test_a_phase_done_json_stays_readable_by_the_previous_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of #1295: the deployed `PhaseDone` forbids unknown keys, so a done.json
    with a field it lacks strands the phase on a worker without the deploy."""
    deployed = {
        "schema_version", "job_id", "phase", "status", "harbor_exit_code", "error",
        "output_digest", "started_at", "finished_at", "runner_image", "image_digests",
        "harbor_commit",
    }  # fmt: skip
    named, manifest = await _run_disk_phase(tmp_path, monkeypatch, [12, 52, 40])
    written = await named.read(done_object(manifest.job_id, BatchPhase.AGENT))
    assert set(json.loads(written)) <= deployed


class _Sampled:
    """A sampler that saw one 3 GiB, 1.5-core trial, one out-of-memory kill and a
    54 GiB disk peak."""

    def __init__(self) -> None:
        """Not yet started."""
        self.started = False

    def start(self) -> None:
        """Harbor was submitted."""
        self.started = True

    async def stop(self):
        """The peaks, as `UsageSampler.stop` returns them."""
        from ge_core.gcp_batch.usage import PhaseUsage

        return PhaseUsage(
            trial_memory_peak_mib=3072,
            trial_cpu_peak_cores=1.5,
            oom_kills=1,
            disk_peak_gib=54,
            samples=4,
        )


async def test_a_phase_writes_what_it_used_beside_done_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sampler's peaks and the disk's highest reading go to usage.json, which the
    worker reads when it sees done.json."""
    from ge_core.gcp_batch.manifest import usage_object
    from ge_core.gcp_batch.usage import PhaseUsage

    sampler = _Sampled()
    named, manifest = await _run_disk_phase(
        tmp_path, monkeypatch, [12, 52, 40], usage=sampler
    )
    assert sampler.started
    usage = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest.job_id, BatchPhase.AGENT))
    )
    assert (usage.trial_memory_peak_mib, usage.trial_cpu_peak_cores) == (3072, 1.5)
    assert (usage.oom_kills, usage.disk_used_gib, usage.disk_total_gib) == (1, 52, 56)
    assert usage.disk_peak_gib == 54
    await named.read(done_object(manifest.job_id, BatchPhase.AGENT))


def test_main_samples_the_disk_holding_its_work_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The VM's runner reads its disk peak on `--work`, the boot disk's work dir, so
    the peak the worker sizes the next disk from is that disk's."""
    from types import SimpleNamespace

    from ge_core.gcp_batch import runner
    from ge_core.gcp_batch import usage as usage_module

    read: list[Path] = []
    peaks: list[PhaseUsage] = []
    monkeypatch.setattr(runner, "_load_secret_from_env", lambda _environ: None)
    monkeypatch.setattr(
        "ge_core.gcp_batch.objects.GcsNamedObjectStore", lambda *_a, **_k: object()
    )

    def disk_usage(path: Path) -> SimpleNamespace:
        """A disk with 30 GiB in use, noting which path was read."""
        read.append(Path(path))
        return SimpleNamespace(used=30 * 1024**3)

    monkeypatch.setattr(usage_module.shutil, "disk_usage", disk_usage)

    async def fake_run_phase(*, usage, **_kwargs) -> SimpleNamespace:
        """Stop the sampler `main` built, as `run_phase` does at the phase's end."""
        peaks.append(await usage.stop())
        return SimpleNamespace(phase="agent", status="succeeded", output_digest="")

    monkeypatch.setattr(runner, "run_phase", fake_run_phase)
    code = runner.main(
        [
            "--phase=agent",
            f"--job-id={uuid4()}",
            "--bucket=batch",
            "--project=p",
            f"--work={tmp_path}",
        ]
    )

    assert code == 0
    assert read == [tmp_path]
    assert peaks[0].disk_peak_gib == 30


async def test_a_phase_without_a_sampler_writes_no_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing sampled, nothing written: the worker then records no measurement."""
    from ge_core.gcp_batch.manifest import usage_object
    from ge_core.gcp_batch.objects import NamedObjectMissing

    named, manifest = await _run_disk_phase(tmp_path, monkeypatch, [12, 52, 40])
    with pytest.raises(NamedObjectMissing):
        await named.read(usage_object(manifest.job_id, BatchPhase.AGENT))


async def test_a_graders_lowered_limits_reach_harbor_and_its_usage(
    tmp_path: Path,
) -> None:
    """A grader job's env limits reach Harbor's environment and usage.json, with its
    verifier timeouts; the sampler is watching before Harbor is submitted."""
    from ge_core.gcp_batch.manifest import ContainerLimits, usage_object
    from ge_core.gcp_batch.runner import container_limits
    from ge_core.gcp_batch.usage import PhaseUsage
    from ge_core.harbor.guarded_environment import (
        CONTAINER_CPUS_ENV,
        CONTAINER_MEMORY_ENV,
    )

    harbor = _fake_harbor(tmp_path, trial_exception="VerifierTimeoutError")
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    sampler = _Sampled()
    watched_first: list[bool] = []

    async def before_submit() -> None:
        """Record whether the sampler started before Harbor is submitted."""
        watched_first.append(sampler.started)

    limits = container_limits({CONTAINER_CPUS_ENV: "2", CONTAINER_MEMORY_ENV: "6144"})
    assert limits == ContainerLimits(cpus=2, memory_mib=6144)
    assert container_limits({}) is None
    done = await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        stage=lambda _images: None,
        before_submit=before_submit,
        usage=sampler,
        limits=limits,
    )
    assert watched_first == [True]
    restored = tmp_path / "restored"
    await trees.materialise_dir(done.output_digest, restored)
    seen = json.loads(
        (restored / "jobs" / str(manifest.job_id) / "seen-env.json").read_text()
    )
    assert (seen[CONTAINER_CPUS_ENV], seen[CONTAINER_MEMORY_ENV]) == ("2", "6144")
    usage = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest.job_id, BatchPhase.AGENT))
    )
    assert (usage.limit_cpus, usage.limit_memory_mib) == (2, 6144)
    assert usage.verifier_timeouts == 1


@pytest.mark.parametrize(
    ("text", "resolved"),
    [
        ("${A:-x}|${A-x}|${A:+x}|${A+x}|${A:?x}|${A?x}|${A}|$A", "x|x||||||"),
        ("${E:-x}|${E-x}|${E:+x}|${E+x}|${E:?x}|${E?x}|${E}|$E", "x|||x||||"),
        ("${S:-x}|${S-x}|${S:+x}|${S+x}|${S:?x}|${S?x}|${S}|$S", "s|s|x|x|s|s|s|s"),
        ("${A:-${E:-${S}}}/${S:+${A:-y}}", "s/y"),
        ("a ${A:-b ${S} c", "a ${A:-b s c"),
        ("${A${S}} ${1:-x} ${} $1 $", "${A${S}} ${1:-x} ${} $1 $"),
        ("$$S $${S} $$$S ${A:-$$S}} }", "$S ${S} $s $S} }"),
        ("${A:-${RAW}} $RAW", "${S} ${S}"),
        ("${A\n}", ""),
    ],
)
def test_compose_interpolation_forms(text: str, resolved: str) -> None:
    """Each operator on an unset, an empty and a set name, nesting, and text that is
    no variable, which stays as written."""
    from ge_core.gcp_batch.runner import _resolve_compose_image_interpolation

    env = {"E": "", "S": "s", "RAW": "${S}"}
    assert _resolve_compose_image_interpolation(text, env) == resolved


def test_a_caller_hears_each_name_compose_would_look_up() -> None:
    """A word that is used is read too; one that is not, `$$` and other text are not."""
    from ge_core.gcp_batch.runner import _resolve_compose_image_interpolation

    heard: list[tuple[str, str | None]] = []
    text = "$A ${B} ${C:-${D?say}} ${S:-${NO}} ${E+${NO}} ${S+$F} $${NO} ${1}"

    _resolve_compose_image_interpolation(
        text, {"S": "s"}, lambda name, op: heard.append((name, op))
    )

    assert heard == [
        ("A", None),
        ("B", None),
        ("C", ":-"),
        ("D", "?"),
        ("S", ":-"),
        ("E", "+"),
        ("S", "+"),
        ("F", None),
    ]


def test_unclosed_braces_resolve_in_one_pass() -> None:
    """An uploaded Compose file sets this text's length, so reads grow with it only."""
    from ge_core.gcp_batch.runner import _resolve_compose_image_interpolation

    class Counted(str):
        """Text that counts how often one of its characters is read."""

        reads = 0

        def __getitem__(self, key: Any) -> str:
            """Count the read."""
            Counted.reads += 1
            return super().__getitem__(key)

        def replace(self, *args: Any) -> Counted:
            """Stay counted through the walk's own `$$` step."""
            return Counted(super().replace(*args))

    text = Counted("${A-" * 500)

    assert _resolve_compose_image_interpolation(text, {}) == text
    assert Counted.reads < 10 * len(text)


def test_task_direct_ar_targets_interpolation_roles_and_policies(
    tmp_path: Path,
) -> None:
    """Discover direct AR pins with single-pass interpolation and role scoping."""
    from ge_core.gcp_batch.runner import (
        _active_direct_ar_roles,
        _canonical_platform,
        _compose_interpolation_env,
        _norm_platform,
        _resolve_compose_image_interpolation,
        _task_direct_ar_refs,
        _task_direct_ar_targets,
    )
    from ge_core.models.credential import CredentialKind, CredentialProvider, env_for
    from ge_core.models.sandbox_images import CENTRAL_REGISTRY_PLATFORM

    assert _canonical_platform("linux/x86_64") == "linux/amd64"
    assert _canonical_platform("linux/arm64/v8") == "linux/arm64"
    assert _canonical_platform("linux/arm/v6") == "linux/arm/v6"
    assert _canonical_platform("linux/amd64/") is None
    assert _canonical_platform("") is None
    assert _canonical_platform(None) is None
    assert _norm_platform(None) == CENTRAL_REGISTRY_PLATFORM
    assert _norm_platform("linux/aarch64/v8") == "linux/arm64"

    # Arbitrary nesting depth (15 levels > old 8-pass cap) without re-interpolating env.
    nested = "linux/arm64"
    for i in range(15):
        nested = f"${{UNSET_{i}:-{nested}}}"
    assert _resolve_compose_image_interpolation(nested, {}) == "linux/arm64"
    assert (
        _resolve_compose_image_interpolation(
            "$LITERAL_VAL $$ ${SET:+alt} ${EMPTY:-fallback}",
            {"LITERAL_VAL": "${SHOULD_NOT_EXPAND}", "SET": "ok", "EMPTY": ""},
        )
        == "${SHOULD_NOT_EXPAND} $ alt fallback"
    )

    east_ref = "us-east1-docker.pkg.dev/p/r/env@sha256:" + "1" * 64
    west_ref = "us-west1-docker.pkg.dev/p/r/svc@sha256:" + "2" * 64
    vol_ref = "us-central1-docker.pkg.dev/p/r/vol@sha256:" + "3" * 64
    ver_ref = "europe-west1-docker.pkg.dev/p/r/ver@sha256:" + "4" * 64
    ignored_yml = "asia-east1-docker.pkg.dev/p/r/yml@sha256:" + "5" * 64
    short_sha = "us-east1-docker.pkg.dev/p/r/bad@sha256:abcd"
    spoof_host = "attacker.example?x=-docker.pkg.dev/p/r/spoof@sha256:" + "6" * 64

    (tmp_path / "task.toml").write_text(
        f'[environment]\ndocker_image = "{east_ref}"\n'
        '[environment.env]\nIMG_KEYSET = "${IMG_OVERRIDE:-' + west_ref + '}"\n'
        'API_TOKEN = "${RAW_TOK}"\n'
        '[verifier]\nenvironment_mode = "separate"\n'
        '[verifier.environment]\ndocker_image = "' + ver_ref + '"\n',
        encoding="utf-8",
    )
    (tmp_path / "environment").mkdir()
    (tmp_path / "environment" / "docker-compose.yaml").write_text(
        "services:\n"
        "  app:\n"
        "    image: ${IMG_KEYSET}\n"
        f"    platform: {nested}\n"
        "    volumes:\n"
        f"      - {{type: image, source: {vol_ref}}}\n"
        "  cred_check:\n"
        "    image: ${API_TOKEN}\n"
        "  built:\n"
        f"    image: {ignored_yml}\n"
        "    build: .\n"
        "  never_pull:\n"
        f"    image: {ignored_yml}\n"
        "    pull_policy: ${POL:-never}\n"
        "  profiled:\n"
        f"    image: {ignored_yml}\n"
        "    profiles: [debug]\n"
        "  bad_refs:\n"
        f"    image: {short_sha}\n"
        "  spoof:\n"
        f"    image: {spoof_host}\n",
        encoding="utf-8",
    )
    (tmp_path / "environment" / "docker-compose.yml").write_text(
        f"services:\n  unused:\n    image: {ignored_yml}\n", encoding="utf-8"
    )

    leaked_cred_ref = f"{ignored_yml}\n" + "sk-ant-api03-" + "A9x_Kd3" * 8
    assert _task_direct_ar_targets(tmp_path, env={"RAW_TOK": leaked_cred_ref}) == {
        (east_ref, None),
        (west_ref, "linux/arm64"),
        (vol_ref, None),
        (ver_ref, None),
    }
    assert _task_direct_ar_refs(tmp_path) == {east_ref, west_ref, vol_ref, ver_ref}
    assert _task_direct_ar_targets(tmp_path, volumes_only=True) == {(vol_ref, None)}
    assert _task_direct_ar_targets(tmp_path, verifier_disabled=True) == {
        (east_ref, None),
        (west_ref, "linux/arm64"),
        (vol_ref, None),
    }
    assert _task_direct_ar_targets(tmp_path, phase=BatchPhase.GRADER) == {
        (ver_ref, None)
    }
    assert _active_direct_ar_roles(
        {"steps": [{"name": "s1", "verifier": {"environment_mode": "separate"}}]},
        phase=BatchPhase.GRADER,
        verifier_disabled=False,
    ) == (False, True)

    manifest = PhaseManifest(
        job_id=uuid4(),
        phase=BatchPhase.AGENT,
        task_cas=CasLocation(bucket="cas", project="proj"),
        tree_cas=CasLocation(bucket="cas", project="proj"),
        task_archive_digests=[],
        harbor_job_config={"agents": [{"name": "claude-code"}], "tasks": []},
        extra_env={"REWARDKIT_JUDGE": "openai"},
    )
    secret = SecretPayload(
        credential=env_for(
            CredentialProvider.ANTHROPIC, CredentialKind.API_KEY, "sk-ant-agent-only"
        ),
        judge_credential=env_for(
            CredentialProvider.OPENAI, CredentialKind.API_KEY, "sk-openai-judge-secret"
        ),
    )
    interp_env = _compose_interpolation_env(
        manifest,
        secret,
        base_env={
            "PATH": "/usr/bin",
            "GE_RUNNER_IMAGE": "us-east1-docker.pkg.dev/p/r/runner@sha256:9",
        },
    )
    assert "GE_RUNNER_IMAGE" not in interp_env
    assert "ANTHROPIC_API_KEY" not in interp_env
    assert interp_env["REWARDKIT_JUDGE"] == "openai"
    assert interp_env["OPENAI_API_KEY"] == "1"


def test_host_owned_trial_files_and_image_digests_reject_untrusted_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Confined host readers reject nested agent files, symlinks, and foreign UIDs."""
    import os

    from ge_core.gcp_batch import runner as runner_mod
    from ge_core.gcp_batch.runner import (
        _host_owned_trial_files,
        _lock_ar_refs,
        _read_host_owned_evidence_text,
        image_digests,
    )

    assert not hasattr(runner_mod, "_cap_bytes_by_region")

    job_id = uuid4()
    job_dir = tmp_path / "job"
    trial_dir = job_dir / "jobs" / str(job_id) / "t1"
    (trial_dir / "agent").mkdir(parents=True)
    forged = "asia-east1-docker.pkg.dev/p/r/forged@sha256:" + "f" * 64
    real = "us-west1-docker.pkg.dev/p/r/real@sha256:" + "e" * 64
    (trial_dir / "agent" / "lock.json").write_text(
        json.dumps({"environment": {"image": forged}}), encoding="utf-8"
    )
    outside_lock = tmp_path / "outside.json"
    outside_lock.write_text(
        json.dumps({"environment": {"image": forged}}), encoding="utf-8"
    )
    t2 = job_dir / "jobs" / str(job_id) / "t2"
    t2.mkdir(parents=True)
    (t2 / "lock.json").symlink_to(outside_lock)
    outside_dir = tmp_path / "outside-trial"
    outside_dir.mkdir()
    (outside_dir / "lock.json").write_text(
        json.dumps({"environment": {"image": forged}}), encoding="utf-8"
    )
    (job_dir / "jobs" / str(job_id) / "t3-link").symlink_to(outside_dir)

    assert _host_owned_trial_files(job_dir, "lock.json", job_id=job_id)[1] == []
    assert _lock_ar_refs(job_dir, job_id=job_id) == set()

    real_lock = trial_dir / "lock.json"
    real_lock.write_text(json.dumps({"environment": {"image": real}}), encoding="utf-8")
    assert _lock_ar_refs(job_dir, job_id=job_id) == {real}

    seen_refs: list[str] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        """Record inspected refs from hardened image_digests."""
        seen_refs.append(cmd[-1])
        return subprocess.CompletedProcess(cmd, 0, stdout="sha256:inspected\n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert image_digests(job_dir, job_id=job_id) == {real: "sha256:inspected"}
    assert seen_refs == [real]

    real_fstat = os.fstat

    def foreign_fstat(fd: int) -> os.stat_result:
        """Simulate a file or directory fd owned by another UID."""
        st = real_fstat(fd)
        return os.stat_result(
            (
                st.st_mode,
                st.st_ino,
                st.st_dev,
                st.st_nlink,
                st.st_uid + 1,
                st.st_gid,
                st.st_size,
                st.st_atime,
                st.st_mtime,
                st.st_ctime,
            )
        )

    monkeypatch.setattr(os, "fstat", foreign_fstat)
    assert _read_host_owned_evidence_text(real_lock, root=job_dir) is None
    assert _lock_ar_refs(job_dir, job_id=job_id) == set()
    monkeypatch.setattr(os, "fstat", real_fstat)


async def test_source_build_pull_plan_sta1006_reconciliation_and_resolver_integration(
    tmp_path: Path,
) -> None:
    """Reconcile BuildKit pull_candidates per STA-1006 with observed_layer_bytes."""
    import hashlib

    import httpx

    from ge_core.gcp_batch.registry import (
        ObservedLayerBytes,
        PullEvidence,
        RegistryImageResolver,
    )
    from ge_core.gcp_batch.runner import (
        SourceBuildStoreEvidence,
        _source_build_pull_plan,
    )

    layer_d = "sha256:" + "d" * 64
    layer_e = "sha256:" + "e" * 64
    layer_f = "sha256:" + "f" * 64

    def _hash_json(obj: dict[str, object]) -> tuple[str, bytes]:
        """Serialize *obj* and return `(sha256_digest, payload_bytes)`."""
        body = json.dumps(obj, sort_keys=True).encode("utf-8")
        return f"sha256:{hashlib.sha256(body).hexdigest()}", body

    blobs: dict[str, bytes] = {}
    manifests: dict[str, bytes] = {}

    def _register_image(
        host: str, repo: str, label: str, layers: list[tuple[str, int]]
    ) -> str:
        """Register hashed direct manifest + config in mock transport and return ref."""
        cfg_dig, cfg_body = _hash_json(
            {"os": "linux", "architecture": "amd64", "label": label}
        )
        blobs[f"{host}/{repo}@{cfg_dig}"] = cfg_body
        mf_dig, mf_body = _hash_json(
            {
                "config": {"digest": cfg_dig, "size": len(cfg_body)},
                "layers": [{"digest": d, "size": s} for d, s in layers],
            }
        )
        manifests[f"{host}/{repo}@{mf_dig}"] = mf_body
        return f"{host}/{repo}@{mf_dig}"

    ref_a = _register_image(
        "us-east1-docker.pkg.dev",
        "project/repo/base",
        "a",
        [(layer_d, 11_800_000), (layer_e, 107)],
    )
    ref_a2 = _register_image(
        "us-east1-docker.pkg.dev",
        "project/repo/other",
        "a2",
        [(layer_d, 11_800_000)],
    )
    ref_b = _register_image(
        "us-west1-docker.pkg.dev",
        "project/repo/base",
        "b",
        [(layer_d, 11_800_000), (layer_f, 203)],
    )
    ref_non_ar = "docker.io/library/base@sha256:" + "9" * 64
    approved = {ref_a, ref_a2, ref_b, ref_non_ar}

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve pinned manifests and config blobs by host/path@digest."""
        host = request.url.host
        parts = request.url.path.strip("/").split("/")
        # /v2/<repo...>/<kind>/<digest>
        kind, dig = parts[-2], parts[-1]
        repo = "/".join(parts[1:-2])
        key = f"{host}/{repo}@{dig}"
        store = manifests if kind == "manifests" else blobs
        if key in store:
            return httpx.Response(200, content=store[key])
        return httpx.Response(404)

    async def _token() -> str:
        """Return a dummy AR token for mock transport."""
        return "tok"

    resolver = RegistryImageResolver(
        token=_token, http=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )

    def _write_events(name: str, rows: list[object]) -> tuple[Path, UUID]:
        """Write JSONL *rows* into a fresh host-owned trial root."""
        jid = uuid4()
        jdir = tmp_path / name
        tdir = jdir / "jobs" / str(jid) / "trial-1"
        tdir.mkdir(parents=True)
        lines = [r if isinstance(r, str) else json.dumps(r) for r in rows]
        (tdir / "image-build-environment.jsonl").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
        return jdir, jid

    # 1. Mixed unresolved East A + West B on D with confirmed E (107) and F (203).
    jdir, jid = _write_events(
        "mixed-ab",
        [
            {
                "role": "environment",
                "builder": "b-mixed",
                "recipe": "environment/main",
                "command": ["buildx", "build", "--builder"],
                "pull_candidates": [
                    {
                        "step": "5",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    },
                    {
                        "step": "6",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_b,
                        "platform": "linux/amd64",
                        "observations": ["ingest", "commit"],
                        "delivery": "confirmed",
                    },
                    {
                        "step": "5",
                        "digest": layer_e,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    },
                    {
                        "step": "6",
                        "digest": layer_f,
                        "source": "remote",
                        "reference": ref_b,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    },
                ],
            }
        ],
    )
    (store,) = _source_build_pull_plan(jdir, approved, job_id=jid)
    assert isinstance(store, SourceBuildStoreEvidence)
    assert store.builder == "b-mixed"
    assert layer_d in store.withheld
    assert store.incomplete is True
    resolved = await resolver.observed_layer_bytes(store.pulls)
    assert resolved == ObservedLayerBytes(
        by_region={"us-east1": 107, "us-west1": 203}, withheld=frozenset()
    )

    # 2. Same-region A vs A2 collision on D stays withheld (no location collapse).
    jdir, jid = _write_events(
        "same-region",
        [
            {
                "role": "environment",
                "builder": "b-same-reg",
                "recipe": "environment/main",
                "command": ["buildx", "build", "--builder"],
                "pull_candidates": [
                    {
                        "step": "5",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    },
                    {
                        "step": "6",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_a2,
                        "platform": "linux/amd64",
                        "observations": ["ingest"],
                        "delivery": "unknown",
                    },
                    {
                        "step": "5",
                        "digest": layer_e,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    },
                ],
            }
        ],
    )
    (store,) = _source_build_pull_plan(jdir, approved, job_id=jid)
    assert layer_d in store.withheld
    resolved = await resolver.observed_layer_bytes(store.pulls)
    assert resolved == ObservedLayerBytes(
        by_region={"us-east1": 107}, withheld=frozenset()
    )

    # 3. Local OCI L or non-AR N competing with A on D keeps E=107 and withholds D.
    for tag, comp_source, comp_ref, comp_plat in [
        ("local-oci", "local_oci", None, None),
        ("non-ar", "remote", ref_non_ar, "linux/amd64"),
    ]:
        jdir, jid = _write_events(
            f"comp-{tag}",
            [
                {
                    "role": "environment",
                    "builder": f"b-{tag}",
                    "recipe": "environment/main",
                    "command": ["buildx", "build", "--builder"],
                    "pull_candidates": [
                        {
                            "step": "5",
                            "digest": layer_d,
                            "source": "remote",
                            "reference": ref_a,
                            "platform": "linux/amd64",
                            "observations": ["zero", "ingest", "commit"],
                            "delivery": "confirmed",
                        },
                        {
                            "step": "7",
                            "digest": layer_d,
                            "source": comp_source,
                            "reference": comp_ref,
                            "platform": comp_plat,
                            "observations": ["zero", "commit"],
                            "delivery": "unknown",
                        },
                        {
                            "step": "5",
                            "digest": layer_e,
                            "source": "remote",
                            "reference": ref_a,
                            "platform": "linux/amd64",
                            "observations": ["zero", "ingest", "commit"],
                            "delivery": "confirmed",
                        },
                    ],
                }
            ],
        )
        (store,) = _source_build_pull_plan(jdir, approved, job_id=jid)
        assert layer_d in store.withheld
        resolved = await resolver.observed_layer_bytes(store.pulls)
        assert resolved == ObservedLayerBytes(
            by_region={"us-east1": 107}, withheld=frozenset()
        )

    # 4. R1 proves A/D, R2 reuses under swapped role / B -> counted once (11,800,000).
    jdir, jid = _write_events(
        "r1-r2-reuse",
        [
            {
                "role": "environment",
                "builder": "b-reuse",
                "recipe": "environment/r1",
                "command": ["buildx", "build", "--builder"],
                "pull_candidates": [
                    {
                        "step": "6",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    }
                ],
            },
            {
                "role": "tests",
                "builder": "b-reuse",
                "recipe": "tests/r2",
                "command": ["buildx", "build", "--builder"],
                "pull_candidates": [
                    {
                        "step": "6",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_b,
                        "platform": "linux/amd64",
                        "observations": ["commit"],
                        "delivery": "unknown",
                    }
                ],
            },
        ],
    )
    (store,) = _source_build_pull_plan(jdir, approved, job_id=jid)
    assert store.withheld == frozenset()
    assert store.incomplete is False
    resolved = await resolver.observed_layer_bytes(store.pulls)
    assert resolved == ObservedLayerBytes(
        by_region={"us-east1": 11_800_000}, withheld=frozenset()
    )

    # 5. Two independent stores each fetching A/D -> 11,800,000 in each store.
    jdir, jid = _write_events(
        "two-stores",
        [
            {
                "role": "environment",
                "builder": "b-one",
                "recipe": "environment/main",
                "command": ["buildx", "build", "--builder"],
                "pull_candidates": [
                    {
                        "step": "6",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    }
                ],
            },
            {
                "role": "tests",
                "builder": "b-two",
                "recipe": "tests/main",
                "command": ["buildx", "build", "--builder"],
                "pull_candidates": [
                    {
                        "step": "6",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    }
                ],
            },
        ],
    )
    stores = _source_build_pull_plan(jdir, approved, job_id=jid)
    assert [s.builder for s in stores] == ["b-one", "b-two"]
    for s in stores:
        assert await resolver.observed_layer_bytes(s.pulls) == ObservedLayerBytes(
            by_region={"us-east1": 11_800_000}, withheld=frozenset()
        )

    # 6. Plain-progress delivery="unknown", lone commit, missing history, bad builder.
    jdir, jid = _write_events(
        "unverified",
        [
            "{truncated json",
            {
                "role": "environment",
                "builder": "b-after-corrupt",
                "recipe": "environment/main",
                "command": ["buildx", "build", "--builder"],
                "pull_candidates": [
                    {
                        "step": "6",
                        "digest": layer_e,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    }
                ],
            },
        ],
    )
    (store,) = _source_build_pull_plan(jdir, approved, job_id=jid)
    assert store.pulls is None
    assert store.incomplete is True
    assert layer_e in store.withheld
    assert await resolver.observed_layer_bytes(store.pulls) is None

    jdir, jid = _write_events(
        "plain-unknown-and-conflict",
        [
            {
                "role": "environment",
                "status": "building",
                "recipe": "environment/main",
                "image": "b-expected:environment-main",
            },
            {
                "role": "environment",
                "builder": "b-conflicting",
                "recipe": "environment/main",
                "command": ["buildx", "build", "--builder"],
                "pull_candidates": [
                    {
                        "step": "6",
                        "digest": layer_e,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    }
                ],
            },
            {
                "role": "environment",
                "builder": "b-plain",
                "recipe": "environment/other",
                "command": ["buildx", "build", "--builder"],
                "pull_candidates": [
                    {
                        "step": "6",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "unknown",
                    },
                    {
                        "step": "7",
                        "digest": layer_e,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["commit"],
                        "delivery": "confirmed",
                    },
                    {
                        "step": "8",
                        "digest": layer_f,
                        "source": "remote",
                        "reference": ref_b,
                        "platform": "linux/amd64/",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    },
                ],
            },
        ],
    )
    stores = _source_build_pull_plan(jdir, approved, job_id=jid)
    assert len(stores) == 2
    assert all(s.pulls is None and s.incomplete is True for s in stores)

    # 7. Confirmed cache hit (verified zero) vs empty pull_candidates (unknown).
    jdir, jid = _write_events(
        "cached-vs-empty",
        [
            {
                "role": "environment",
                "builder": "b-cached",
                "recipe": "environment/main",
                "command": ["buildx", "build", "--builder"],
                "pull_candidates": [
                    {
                        "step": "1",
                        "digest": None,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": [],
                        "delivery": "cached",
                    }
                ],
            },
            {
                "role": "environment",
                "builder": "b-empty",
                "recipe": "environment/other",
                "command": ["buildx", "build", "--builder"],
                "pull_candidates": [],
            },
        ],
    )
    cached_store, empty_store = _source_build_pull_plan(jdir, approved, job_id=jid)
    assert cached_store.incomplete is False
    assert cached_store.withheld == frozenset()
    assert cached_store.pulls == (
        PullEvidence(
            reference=ref_a,
            platform="linux/amd64",
            manifest_digest=None,
            layers=frozenset(),
        ),
    )
    assert await resolver.observed_layer_bytes(
        cached_store.pulls
    ) == ObservedLayerBytes(by_region={}, withheld=frozenset())
    assert empty_store.pulls is None
    assert empty_store.incomplete is True
    assert await resolver.observed_layer_bytes(empty_store.pulls) is None

    # 8. Same-source retry qualifies once; cross-source prior claim poisons D.
    jdir, jid = _write_events(
        "retries",
        [
            {
                "role": "environment",
                "builder": "b-same-retry",
                "recipe": "environment/r1",
                "command": ["buildx", "build", "--builder"],
                "pull_candidates": [
                    {
                        "step": "5",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest"],
                        "delivery": "unknown",
                    }
                ],
            },
            {
                "role": "environment",
                "builder": "b-same-retry",
                "recipe": "environment/r2",
                "command": ["buildx", "build", "--builder"],
                "pull_candidates": [
                    {
                        "step": "5",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["ingest", "commit"],
                        "delivery": "confirmed",
                    }
                ],
            },
            {
                "role": "environment",
                "builder": "b-cross-retry",
                "recipe": "environment/r1",
                "command": ["buildx", "build", "--builder"],
                "pull_candidates": [
                    {
                        "step": "5",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_b,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest"],
                        "delivery": "unknown",
                    }
                ],
            },
            {
                "role": "environment",
                "builder": "b-cross-retry",
                "recipe": "environment/r2",
                "command": ["buildx", "build", "--builder"],
                "pull_candidates": [
                    {
                        "step": "5",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["ingest", "commit"],
                        "delivery": "confirmed",
                    }
                ],
            },
        ],
    )
    same_retry, cross_retry = _source_build_pull_plan(jdir, approved, job_id=jid)
    assert same_retry.incomplete is False
    assert same_retry.withheld == frozenset()
    assert await resolver.observed_layer_bytes(same_retry.pulls) == ObservedLayerBytes(
        by_region={"us-east1": 11_800_000}, withheld=frozenset()
    )
    assert cross_retry.pulls is None
    assert layer_d in cross_retry.withheld
    assert cross_retry.incomplete is True

    # 9. Valid host-owned record survives beside symlink, agent imitation, trailing EOF.
    jid = uuid4()
    jdir = tmp_path / "beside-untrusted"
    t1 = jdir / "jobs" / str(jid) / "trial-1"
    (t1 / "agent").mkdir(parents=True)
    (t1 / "agent" / "image-build-environment.jsonl").write_text(
        json.dumps(
            {
                "role": "environment",
                "builder": "b-forged",
                "recipe": "environment/main",
                "command": ["buildx", "build", "--builder"],
                "pull_candidates": [
                    {
                        "step": "1",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    }
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    outside = tmp_path / "outside-build.jsonl"
    outside.write_text(
        (t1 / "agent" / "image-build-environment.jsonl").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    t2 = jdir / "jobs" / str(jid) / "trial-2"
    t2.mkdir(parents=True)
    (t2 / "image-build-environment.jsonl").symlink_to(outside)
    (t1 / "image-build-environment.jsonl").write_text(
        json.dumps(
            {
                "role": "environment",
                "builder": "b-valid",
                "recipe": "environment/main",
                "command": ["buildx", "build", "--builder"],
                "pull_candidates": [
                    {
                        "step": "5",
                        "digest": layer_e,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    },
                    {
                        "step": "6",
                        "digest": "sha256:short",
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    },
                ],
            }
        )
        + "\n{truncated-trailing-row\n",
        encoding="utf-8",
    )
    (store,) = _source_build_pull_plan(jdir, approved, job_id=jid)
    assert store.builder == "b-valid"
    assert store.incomplete is True
    assert await resolver.observed_layer_bytes(store.pulls) == ObservedLayerBytes(
        by_region={"us-east1": 107}, withheld=frozenset()
    )


def test_task_direct_ar_targets_rejects_symlinked_task_files(tmp_path: Path) -> None:
    """Direct AR target discovery refuses symlinked task.toml and Compose files."""
    from ge_core.gcp_batch.runner import _task_direct_ar_targets

    foreign_ref = "us-west1-docker.pkg.dev/p/r/foreign@sha256:" + "2" * 64
    outside_compose = tmp_path / "outside-compose.yaml"
    outside_compose.write_text(
        f"services:\n  x:\n    image: {foreign_ref}\n", encoding="utf-8"
    )
    outside_toml = tmp_path / "outside-task.toml"
    outside_toml.write_text(
        f'[environment]\ndocker_image = "{foreign_ref}"\n', encoding="utf-8"
    )
    sym_task = tmp_path / "sym-task"
    (sym_task / "environment").mkdir(parents=True)
    (sym_task / "task.toml").symlink_to(outside_toml)
    (sym_task / "environment" / "docker-compose.yaml").symlink_to(outside_compose)
    assert _task_direct_ar_targets(sym_task) == set()


async def test_run_phase_confines_default_image_digests_to_current_job_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default run_phase image_digests scans only this job_id under jobs/."""
    own_ref = "us-east1-docker.pkg.dev/p/r/own@sha256:" + "1" * 64
    foreign_ref = "us-west1-docker.pkg.dev/p/r/foreign@sha256:" + "2" * 64
    harbor = _fake_harbor(tmp_path)
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    work = tmp_path / "work"
    other_job_id = uuid4()

    async def before_submit() -> None:
        """Seed a foreign job's lock.json beside this job's lock.json under jobs/."""
        base_jobs = work / "runner" / str(manifest.job_id) / "jobs"
        own_trial = base_jobs / str(manifest.job_id) / "t1"
        own_trial.mkdir(parents=True, exist_ok=True)
        (own_trial / "lock.json").write_text(
            json.dumps({"environment": {"image": own_ref}}), encoding="utf-8"
        )
        other_trial = base_jobs / str(other_job_id) / "t1"
        other_trial.mkdir(parents=True, exist_ok=True)
        (other_trial / "lock.json").write_text(
            json.dumps({"environment": {"image": foreign_ref}}), encoding="utf-8"
        )

    inspected: list[str] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        """Record docker image inspect calls while allowing other commands."""
        if cmd[:3] == ["docker", "image", "inspect"]:
            inspected.append(cmd[-1])
            return subprocess.CompletedProcess(cmd, 0, stdout="sha256:ok\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    done = await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work,
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        stage=lambda _images: None,
        before_submit=before_submit,
    )
    assert own_ref in done.image_digests
    assert foreign_ref not in done.image_digests
    assert foreign_ref not in inspected

    seen_job_ids: list[UUID | None] = []

    def custom_collector(
        _dir: Path, _refs: Iterable[str] = (), *, job_id: UUID | None = None
    ) -> dict[str, str]:
        """Verify run_phase passes job_id to any custom collector hook."""
        seen_job_ids.append(job_id)
        return {}

    await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work-hook",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        stage=lambda _images: None,
        collect_image_digests=custom_collector,
    )
    assert seen_job_ids == [manifest.job_id]


def test_task_direct_ar_targets_ignores_undeclared_step_compose_files(
    tmp_path: Path,
) -> None:
    """Direct AR discovery skips undeclared steps/* and gates AGENT verifier roles."""
    from ge_core.gcp_batch.runner import _task_direct_ar_targets

    env_ref = "us-east1-docker.pkg.dev/p/r/env@sha256:" + "1" * 64
    declared_ref = "us-west1-docker.pkg.dev/p/r/step-s1@sha256:" + "2" * 64
    undeclared_ref = "asia-east1-docker.pkg.dev/p/r/undeclared@sha256:" + "3" * 64

    # 1. No declared steps: undeclared steps/*/tests/docker-compose.yaml is ignored.
    no_steps = tmp_path / "no-steps"
    (no_steps / "steps" / "stray" / "tests").mkdir(parents=True)
    (no_steps / "task.toml").write_text(
        f'[environment]\ndocker_image = "{env_ref}"\n', encoding="utf-8"
    )
    (no_steps / "steps" / "stray" / "tests" / "docker-compose.yaml").write_text(
        f"services:\n  v:\n    image: {undeclared_ref}\n", encoding="utf-8"
    )
    assert _task_direct_ar_targets(no_steps) == {(env_ref, None)}

    # 2. Malformed steps list (step_compose_files -> None): undeclared dir ignored.
    bad_steps = tmp_path / "bad-steps"
    (bad_steps / "steps" / "stray" / "tests").mkdir(parents=True)
    (bad_steps / "task.toml").write_text(
        f'steps = "not-a-list"\n[environment]\ndocker_image = "{env_ref}"\n',
        encoding="utf-8",
    )
    (bad_steps / "steps" / "stray" / "tests" / "docker-compose.yaml").write_text(
        f"services:\n  v:\n    image: {undeclared_ref}\n", encoding="utf-8"
    )
    assert _task_direct_ar_targets(bad_steps) == {(env_ref, None)}

    # 3. Declared step s1 included, undeclared stray excluded; AGENT gates on
    # verifier_disabled (graded-in-place keeps verifier, two-phase excludes it).
    with_steps = tmp_path / "with-steps"
    (with_steps / "steps" / "s1" / "tests").mkdir(parents=True)
    (with_steps / "steps" / "stray" / "tests").mkdir(parents=True)
    (with_steps / "task.toml").write_text(
        f'[environment]\ndocker_image = "{env_ref}"\n'
        '[[steps]]\nname = "s1"\n[steps.verifier]\nenvironment_mode = "separate"\n',
        encoding="utf-8",
    )
    (with_steps / "steps" / "s1" / "tests" / "docker-compose.yaml").write_text(
        f"services:\n  v:\n    image: {declared_ref}\n", encoding="utf-8"
    )
    (with_steps / "steps" / "stray" / "tests" / "docker-compose.yaml").write_text(
        f"services:\n  v:\n    image: {undeclared_ref}\n", encoding="utf-8"
    )
    assert _task_direct_ar_targets(
        with_steps, phase=BatchPhase.AGENT, verifier_disabled=False
    ) == {(env_ref, None), (declared_ref, None)}
    assert _task_direct_ar_targets(
        with_steps, phase=BatchPhase.AGENT, verifier_disabled=True
    ) == {(env_ref, None)}


async def test_source_build_pull_plan_reconciles_later_ingested_claims(
    tmp_path: Path,
) -> None:
    """Later ingested claims from competing suppliers withhold proven digests."""
    import hashlib

    import httpx

    from ge_core.gcp_batch.registry import ObservedLayerBytes, RegistryImageResolver
    from ge_core.gcp_batch.runner import _source_build_pull_plan

    layer_d = "sha256:" + "d" * 64
    layer_e = "sha256:" + "e" * 64
    layer_f = "sha256:" + "f" * 64

    def _hash_json(obj: dict[str, object]) -> tuple[str, bytes]:
        """Serialize *obj* and return `(sha256_digest, payload_bytes)`."""
        body = json.dumps(obj, sort_keys=True).encode("utf-8")
        return f"sha256:{hashlib.sha256(body).hexdigest()}", body

    blobs: dict[str, bytes] = {}
    manifests: dict[str, bytes] = {}

    def _register(
        host: str, repo: str, label: str, layers: list[tuple[str, int]]
    ) -> str:
        """Register hashed manifest + config in mock transport and return ref."""
        cfg_dig, cfg_body = _hash_json(
            {"os": "linux", "architecture": "amd64", "label": label}
        )
        blobs[f"{host}/{repo}@{cfg_dig}"] = cfg_body
        mf_dig, mf_body = _hash_json(
            {
                "config": {"digest": cfg_dig, "size": len(cfg_body)},
                "layers": [{"digest": d, "size": s} for d, s in layers],
            }
        )
        manifests[f"{host}/{repo}@{mf_dig}"] = mf_body
        return f"{host}/{repo}@{mf_dig}"

    ref_a = _register(
        "us-east1-docker.pkg.dev",
        "project/repo/a",
        "a",
        [(layer_d, 11_800_000), (layer_e, 107)],
    )
    ref_a2 = _register(
        "us-east1-docker.pkg.dev",
        "project/repo/a2",
        "a2",
        [(layer_d, 11_800_000)],
    )
    ref_b = _register(
        "us-west1-docker.pkg.dev",
        "project/repo/b",
        "b",
        [(layer_d, 11_800_000), (layer_f, 203)],
    )
    approved = {ref_a, ref_a2, ref_b}

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve pinned manifests and config blobs by host/path@digest."""
        parts = request.url.path.strip("/").split("/")
        kind, dig = parts[-2], parts[-1]
        key = f"{request.url.host}/{'/'.join(parts[1:-2])}@{dig}"
        store = manifests if kind == "manifests" else blobs
        return (
            httpx.Response(200, content=store[key])
            if key in store
            else httpx.Response(404)
        )

    async def _token() -> str:
        """Return a dummy AR token for mock transport."""
        return "tok"

    resolver = RegistryImageResolver(
        token=_token, http=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )

    def _write_rows(name: str, rows: list[dict[str, object]]) -> tuple[Path, UUID]:
        """Write JSONL *rows* into a fresh host-owned trial root."""
        jid = uuid4()
        jdir = tmp_path / name
        tdir = jdir / "jobs" / str(jid) / "trial-1"
        tdir.mkdir(parents=True)
        (tdir / "image-build-environment.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
        )
        return jdir, jid

    def _cmd(
        builder: str, recipe: str, candidates: list[dict[str, object]]
    ) -> dict[str, object]:
        """Build one host-owned `buildx build` JSONL event."""
        return {
            "role": "environment",
            "builder": builder,
            "recipe": recipe,
            "command": ["buildx", "build", "--builder"],
            "pull_candidates": candidates,
        }

    # 1. R1 confirms A/D + A/E; R2 ingests B/D + B/F -> D withheld, E/F kept.
    jdir, jid = _write_rows(
        "later-ingest-conflict",
        [
            _cmd(
                "b-conflict",
                "environment/r1",
                [
                    {
                        "step": "5",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    },
                    {
                        "step": "5",
                        "digest": layer_e,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    },
                ],
            ),
            _cmd(
                "b-conflict",
                "environment/r2",
                [
                    {
                        "step": "6",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_b,
                        "platform": "linux/amd64",
                        "observations": ["ingest"],
                        "delivery": "unknown",
                    },
                    {
                        "step": "6",
                        "digest": layer_f,
                        "source": "remote",
                        "reference": ref_b,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    },
                ],
            ),
            # A third command re-confirming A/D cannot un-withhold D.
            _cmd(
                "b-conflict",
                "environment/r3",
                [
                    {
                        "step": "7",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    }
                ],
            ),
        ],
    )
    (store,) = _source_build_pull_plan(jdir, approved, job_id=jid)
    assert layer_d in store.withheld
    assert store.incomplete is True
    assert await resolver.observed_layer_bytes(store.pulls) == ObservedLayerBytes(
        by_region={"us-east1": 107, "us-west1": 203}, withheld=frozenset()
    )

    # 2. Same-region A2/D, local_oci ingest, and malformed observations withhold D.
    for tag, r2_row in [
        (
            "same-region-a2",
            {
                "step": "6",
                "digest": layer_d,
                "source": "remote",
                "reference": ref_a2,
                "platform": "linux/amd64",
                "observations": ["zero", "ingest", "commit"],
                "delivery": "confirmed",
            },
        ),
        (
            "local-oci",
            {
                "step": "6",
                "digest": layer_d,
                "source": "local_oci",
                "reference": None,
                "platform": None,
                "observations": ["ingest"],
                "delivery": "unknown",
            },
        ),
        (
            "malformed-obs",
            {
                "step": "6",
                "digest": layer_d,
                "source": "remote",
                "reference": ref_b,
                "platform": "linux/amd64",
                "observations": "bad",
                "delivery": "unknown",
            },
        ),
    ]:
        jdir, jid = _write_rows(
            f"later-{tag}",
            [
                _cmd(
                    f"b-{tag}",
                    "environment/r1",
                    [
                        {
                            "step": "5",
                            "digest": layer_d,
                            "source": "remote",
                            "reference": ref_a,
                            "platform": "linux/amd64",
                            "observations": ["zero", "ingest", "commit"],
                            "delivery": "confirmed",
                        }
                    ],
                ),
                _cmd(f"b-{tag}", "environment/r2", [r2_row]),
            ],
        )
        (store,) = _source_build_pull_plan(jdir, approved, job_id=jid)
        assert store.pulls is None
        assert layer_d in store.withheld
        assert store.incomplete is True

    # 3. Later same-supplier ingest keeps D counted once (no false withholding).
    jdir, jid = _write_rows(
        "later-same-supplier",
        [
            _cmd(
                "b-same",
                "environment/r1",
                [
                    {
                        "step": "5",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    }
                ],
            ),
            _cmd(
                "b-same",
                "environment/r2",
                [
                    {
                        "step": "6",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    }
                ],
            ),
        ],
    )
    (store,) = _source_build_pull_plan(jdir, approved, job_id=jid)
    assert store.withheld == frozenset()
    assert store.incomplete is False
    assert await resolver.observed_layer_bytes(store.pulls) == ObservedLayerBytes(
        by_region={"us-east1": 11_800_000}, withheld=frozenset()
    )

    # 4. Concurrent A/D ingest + B/D row in later command withholds D.
    jdir, jid = _write_rows(
        "later-concurrent",
        [
            _cmd(
                "b-conc",
                "environment/r1",
                [
                    {
                        "step": "5",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["zero", "ingest", "commit"],
                        "delivery": "confirmed",
                    }
                ],
            ),
            _cmd(
                "b-conc",
                "environment/r2",
                [
                    {
                        "step": "6",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_a,
                        "platform": "linux/amd64",
                        "observations": ["ingest", "commit"],
                        "delivery": "confirmed",
                    },
                    {
                        "step": "7",
                        "digest": layer_d,
                        "source": "remote",
                        "reference": ref_b,
                        "platform": "linux/amd64",
                        "observations": ["commit"],
                        "delivery": "unknown",
                    },
                ],
            ),
        ],
    )
    (store,) = _source_build_pull_plan(jdir, approved, job_id=jid)
    assert store.pulls is None
    assert layer_d in store.withheld
    assert store.incomplete is True


def test_task_direct_ar_targets_preserves_service_channel_precedence(
    tmp_path: Path,
) -> None:
    """Service-channel env wins over [environment.env], matching runtime."""
    from ge_core.adapters.local_runner import (
        compose_interpolation_env,
        compose_interpolation_layers,
    )
    from ge_core.gcp_batch.runner import (
        _compose_interpolation_layers,
        _task_direct_ar_refs,
        _task_direct_ar_targets,
    )
    from ge_core.models.credential import CredentialKind, CredentialProvider, env_for
    from ge_core.ports.runner import JobSpec

    judge_ref = "us-east1-docker.pkg.dev/p/r/judge@sha256:" + "a" * 64
    mirror_ref = "us-west1-docker.pkg.dev/p/r/mirror@sha256:" + "b" * 64

    (tmp_path / "task.toml").write_text(
        '[environment.env]\nOPENAI_API_KEY = ""\nMIRROR = "${OPENAI_API_KEY}"\n',
        encoding="utf-8",
    )
    (tmp_path / "environment").mkdir()
    (tmp_path / "environment" / "docker-compose.yaml").write_text(
        "services:\n"
        "  sim:\n"
        f"    image: ${{OPENAI_API_KEY:+{judge_ref}}}\n"
        "  sibling:\n"
        f"    image: ${{MIRROR:+{mirror_ref}}}\n",
        encoding="utf-8",
    )

    manifest = PhaseManifest(
        job_id=uuid4(),
        phase=BatchPhase.AGENT,
        task_cas=CasLocation(bucket="cas", project="proj"),
        tree_cas=CasLocation(bucket="cas", project="proj"),
        task_archive_digests=[],
        harbor_job_config={"agents": [{"name": "claude-code"}], "tasks": []},
    )
    secret = SecretPayload(
        judge_credential=env_for(
            CredentialProvider.OPENAI, CredentialKind.API_KEY, "sk-judge-secret"
        ),
    )
    child_env, service_env = _compose_interpolation_layers(
        manifest, secret, base_env={}
    )
    assert "OPENAI_API_KEY" not in child_env
    assert service_env.get("OPENAI_API_KEY") == "1"
    # Backwards-compatible flat helper still returns {**child, **service}.
    spec = JobSpec(
        job_id=manifest.job_id,
        harbor_job_config=manifest.harbor_job_config,
        judge_credential=secret.judge_credential,
    )
    assert compose_interpolation_layers(
        spec, assume_egress_kernel_support=True, base_env={}
    ) == (child_env, service_env)
    assert compose_interpolation_env(
        spec, assume_egress_kernel_support=True, base_env={}
    ) == {**child_env, **service_env}

    assert _task_direct_ar_targets(
        tmp_path, env=child_env, service_env=service_env
    ) == {(judge_ref, None)}
    assert _task_direct_ar_refs(tmp_path, env=child_env, service_env=service_env) == {
        judge_ref
    }


def test_task_direct_ar_targets_keeps_a_host_value_over_the_tasks(
    tmp_path: Path,
) -> None:
    """Harbor 0.32 hands Compose the host's value of a name `[environment.env]` sets."""
    from ge_core.gcp_batch.runner import _task_direct_ar_refs

    host_ref = "us-east1-docker.pkg.dev/p/r/host@sha256:" + "a" * 64
    task_ref = "us-west1-docker.pkg.dev/p/r/task@sha256:" + "b" * 64
    (tmp_path / "task.toml").write_text(
        f'[environment.env]\nSHARED = "{task_ref}"\n',
        encoding="utf-8",
    )
    (tmp_path / "environment").mkdir()
    (tmp_path / "environment" / "docker-compose.yaml").write_text(
        "services:\n  sim:\n    image: ${SHARED}\n", encoding="utf-8"
    )

    assert _task_direct_ar_refs(tmp_path, env={"SHARED": host_ref}) == {host_ref}
    assert _task_direct_ar_refs(tmp_path, env={}) == {task_ref}


def test_task_direct_ar_targets_follows_executed_build_roles(
    tmp_path: Path,
) -> None:
    """Verifier discovery follows executed_build_roles under host confinement."""
    from ge_core.gcp_batch.runner import _task_direct_ar_targets

    env_ref = "us-east1-docker.pkg.dev/p/r/env@sha256:" + "1" * 64
    root_ver_ref = "europe-west1-docker.pkg.dev/p/r/root-ver@sha256:" + "2" * 64
    root_img_ref = "europe-west1-docker.pkg.dev/p/r/root-img@sha256:" + "3" * 64
    shared_step_ref = "asia-east1-docker.pkg.dev/p/r/shared-step@sha256:" + "4" * 64
    sep_step_ref = "us-west1-docker.pkg.dev/p/r/sep-step@sha256:" + "5" * 64
    sym_ref = "us-central1-docker.pkg.dev/p/r/sym@sha256:" + "6" * 64

    # (a) Default shared (no [verifier]) and explicit shared verifiers ignore tests/.
    for slug, ver_section in (
        ("default-shared", ""),
        (
            "explicit-shared",
            '[verifier]\nenvironment_mode = "shared"\n'
            f'[verifier.environment]\ndocker_image = "{root_img_ref}"\n',
        ),
    ):
        root = tmp_path / slug
        (root / "tests").mkdir(parents=True)
        (root / "task.toml").write_text(
            f'[environment]\ndocker_image = "{env_ref}"\n{ver_section}',
            encoding="utf-8",
        )
        (root / "tests" / "docker-compose.yaml").write_text(
            f"services:\n  v:\n    image: {root_ver_ref}\n", encoding="utf-8"
        )
        assert _task_direct_ar_targets(root) == {(env_ref, None)}

    # (b) Multi-step task ignores a declared step whose verifier is shared.
    shared_step = tmp_path / "shared-step"
    (shared_step / "steps" / "s_shared" / "tests").mkdir(parents=True)
    (shared_step / "task.toml").write_text(
        f'[environment]\ndocker_image = "{env_ref}"\n'
        '[verifier]\nenvironment_mode = "shared"\n'
        '[[steps]]\nname = "s_shared"\n'
        '[steps.verifier]\nenvironment_mode = "shared"\n',
        encoding="utf-8",
    )
    (shared_step / "steps" / "s_shared" / "tests" / "docker-compose.yaml").write_text(
        f"services:\n  v:\n    image: {shared_step_ref}\n", encoding="utf-8"
    )
    assert _task_direct_ar_targets(shared_step) == {(env_ref, None)}

    # (c) Separate step with its own Compose file skips unused root tests/.
    own_step = tmp_path / "own-step"
    (own_step / "tests").mkdir(parents=True)
    (own_step / "steps" / "s1" / "tests").mkdir(parents=True)
    (own_step / "task.toml").write_text(
        f'[environment]\ndocker_image = "{env_ref}"\n'
        '[verifier]\nenvironment_mode = "shared"\n'
        '[[steps]]\nname = "s1"\n'
        '[steps.verifier]\nenvironment_mode = "separate"\n',
        encoding="utf-8",
    )
    (own_step / "tests" / "docker-compose.yaml").write_text(
        f"services:\n  v:\n    image: {root_ver_ref}\n", encoding="utf-8"
    )
    (own_step / "steps" / "s1" / "tests" / "docker-compose.yaml").write_text(
        f"services:\n  v:\n    image: {sep_step_ref}\n", encoding="utf-8"
    )
    assert _task_direct_ar_targets(own_step) == {(env_ref, None), (sep_step_ref, None)}

    # (d) Separate step without its own folder falls back to root tests/.
    fallback_step = tmp_path / "fallback-step"
    (fallback_step / "tests").mkdir(parents=True)
    (fallback_step / "steps" / "s1" / "tests").mkdir(parents=True)
    (fallback_step / "task.toml").write_text(
        f'[environment]\ndocker_image = "{env_ref}"\n'
        '[verifier]\nenvironment_mode = "shared"\n'
        '[[steps]]\nname = "s1"\n'
        '[steps.verifier]\nenvironment_mode = "separate"\n'
        '[[steps]]\nname = "s2"\n'
        '[steps.verifier]\nenvironment_mode = "separate"\n',
        encoding="utf-8",
    )
    (fallback_step / "tests" / "docker-compose.yaml").write_text(
        f"services:\n  v:\n    image: {root_ver_ref}\n", encoding="utf-8"
    )
    (fallback_step / "steps" / "s1" / "tests" / "docker-compose.yaml").write_text(
        f"services:\n  v:\n    image: {sep_step_ref}\n", encoding="utf-8"
    )
    assert _task_direct_ar_targets(fallback_step) == {
        (env_ref, None),
        (sep_step_ref, None),
        (root_ver_ref, None),
    }

    # (e) Symlinked step verifier directory is confined out and never followed.
    outside = tmp_path / "outside-step"
    outside.mkdir()
    (outside / "docker-compose.yaml").write_text(
        f"services:\n  v:\n    image: {sym_ref}\n", encoding="utf-8"
    )
    sym_root = tmp_path / "sym-step"
    (sym_root / "steps" / "s1").mkdir(parents=True)
    (sym_root / "steps" / "s1" / "tests").symlink_to(outside)
    (sym_root / "task.toml").write_text(
        f'[environment]\ndocker_image = "{env_ref}"\n'
        '[[steps]]\nname = "s1"\n'
        '[steps.verifier]\nenvironment_mode = "separate"\n',
        encoding="utf-8",
    )
    assert _task_direct_ar_targets(sym_root) == {(env_ref, None)}


def _observed(by_region: dict[str, int], withheld: Iterable[str] = ()):
    """`observed_layer_bytes`'s result for one store."""
    from ge_core.gcp_batch.registry import ObservedLayerBytes

    return ObservedLayerBytes(by_region=by_region, withheld=frozenset(withheld))


def _builder(pulls, *, incomplete: bool = False):
    """One BuildKit store's reconciled evidence."""
    from ge_core.gcp_batch.runner import SourceBuildStoreEvidence

    return SourceBuildStoreEvidence(builder="b", pulls=pulls, incomplete=incomplete)


def _staged_pull(layers: Iterable[str] = (_LAYER_B,)):
    """A staging pull's evidence for `_REMOTE`."""
    from ge_core.gcp_batch.registry import PullEvidence

    return PullEvidence(
        reference=_REMOTE,
        platform="linux/amd64",
        manifest_digest=_PULL_DIGEST,
        layers=frozenset(layers),
    )


async def test_registry_bytes_sum_each_store_called_once() -> None:
    """One `observed_layer_bytes` call per store: the Docker staging pulls and each
    builder, with regions summed across them."""
    from ge_core.gcp_batch.runner import _registry_pull_bytes

    builder_pulls = (_staged_pull((_LAYER_C,)),)
    answers = {
        (_staged_pull(),): _observed({"us-east1": 100}),
        builder_pulls: _observed({"us-east1": 20, "europe-west4": 5}),
    }
    calls = []

    async def observe(evidence):
        """Answer by the store's evidence."""
        calls.append(tuple(evidence))
        return answers[tuple(evidence)]

    got = await _registry_pull_bytes(
        observe, [_staged_pull()], [_builder(builder_pulls)], unobserved=False
    )
    assert got == {"us-east1": 120, "europe-west4": 5}
    assert calls == [(_staged_pull(),), builder_pulls]


@pytest.mark.parametrize(
    ("docker_pulls", "builders", "unobserved", "answer", "expected"),
    [
        # A verified zero stays zero.
        ([_staged_pull(())], [], False, _observed({}), {}),
        ([], [], False, _observed({}), {}),
        # Unknown with nothing confirmed is None, never zero.
        (None, [], False, _observed({}), None),
        ([None], [], False, _observed({}), None),
        ([_staged_pull(())], [], True, _observed({}), None),
        ([_staged_pull()], [], False, _observed({}, {_LAYER_B}), None),
        ([_staged_pull()], [], False, None, None),
        ([], [_builder(None, incomplete=True)], False, _observed({}), None),
        # A partial total is not written: any unknown part makes the phase's None.
        ([_staged_pull(), None], [], False, _observed({"us-east1": 7}), None),
        ([_staged_pull()], [], True, _observed({"us-east1": 7}), None),
        ([_staged_pull()], [], False, _observed({"us-east1": 7}, {_LAYER_C}), None),
    ],
    ids=["cached", "nothing-staged", "no-store", "withheld-pull", "unobserved-harbor",
         "withheld-layer", "no-evidence", "incomplete-builder", "partial-pull",
         "partial-unobserved", "partial-withheld"],
)  # fmt: skip
async def test_registry_bytes_keep_unknown_apart_from_zero(
    docker_pulls, builders, unobserved, answer, expected
) -> None:
    """A verified zero is zero, and any withheld, unobserved or unreadable part makes
    the phase's registry total None, confirmed bytes or not (STA-988 ruling (a))."""
    from ge_core.gcp_batch.runner import _registry_pull_bytes

    async def observe(_evidence):
        """The same answer for every store."""
        return answer

    got = await _registry_pull_bytes(
        observe, docker_pulls, builders, unobserved=unobserved
    )
    assert got == expected


def test_cas_read_bytes_counts_each_adapter_once() -> None:
    """The task and tree CAS may be one adapter; an adapter with no count is None."""
    from types import SimpleNamespace

    from ge_core.gcp_batch.runner import _cas_read_bytes

    one, two = SimpleNamespace(bytes_read=3), SimpleNamespace(bytes_read=4)
    assert _cas_read_bytes([one, one]) == 3
    assert _cas_read_bytes([one, two]) == 7
    assert _cas_read_bytes([one, SimpleNamespace()]) is None


async def _run_transfer_phase(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    observe,
    net,
    lock_ref=None,
    compose: str | None = None,
    layers: Iterable[str] = (_LAYER_B,),
):
    """One agent phase staging `_REMOTE`, sampled, with *observe* and *net* readings;
    returns its usage.json, done.json and the two CAS adapters."""
    from ge_core.gcp_batch.manifest import usage_object

    harbor = _fake_harbor(tmp_path)
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    if compose is not None:
        task = tmp_path / "task"
        (task / "environment" / "docker-compose.yaml").write_text(compose)
        stored = await task_cas.put_dir_layered(task)
        manifest.task_archive_digests = [stored.digest]
        manifest.harbor_job_config["tasks"] = [
            {"path": TASK_PATH_SCHEME + stored.digest}
        ]
    manifest = manifest.model_copy(update={"images": {"sidecar:1": _REMOTE}})
    await named.write(
        manifest_object(manifest.job_id, BatchPhase.AGENT),
        manifest.model_dump_json().encode(),
    )
    if lock_ref is not None:
        monkeypatch.setattr(
            "ge_core.gcp_batch.runner._lock_ar_refs", lambda *_a, **_k: {lock_ref}
        )
    readings = iter(net)
    done = await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        stage=lambda _images: [_staged_pull(layers)],
        observe_registry=observe,
        net_dev=lambda: next(readings),
        collect_image_digests=lambda _dir, _refs, **_kw: {},
        usage=cast(UsageSampler, _Sampled()),
    )
    usage = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest.job_id, BatchPhase.AGENT))
    )
    return usage, done, task_cas, trees


async def test_a_phase_records_its_transfer_observations_in_usage_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CAS payload reads, the NIC delta across the phase and the confirmed registry
    bytes reach usage.json, the worker's `compute_usage_measurements` source."""
    seen = []

    async def observe(evidence):
        """One staged pull confirmed at 100 bytes in us-east1."""
        seen.append(list(evidence))
        return _observed({"us-east1": 100})

    net = [{"ens4": (1_000, 50)}, {"ens4": (61_000, 450)}]
    usage, done, task_cas, trees = await _run_transfer_phase(
        tmp_path, monkeypatch, observe=observe, net=net
    )
    assert done.status is RunStatus.SUCCEEDED
    assert seen == [[_staged_pull()]]
    assert usage.cas_read_bytes == task_cas.bytes_read + trees.bytes_read > 0
    assert (usage.net_rx_bytes, usage.net_tx_bytes) == (60_000, 400)
    assert usage.registry_pull_bytes == 100
    assert usage.registry_pull_bytes_by_region == {"us-east1": 100}


async def test_a_cached_pull_beside_unrelated_traffic_stays_zero_bytes_pulled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """STA-998: NIC traffic is telemetry only; a cached pull is zero registry bytes."""

    async def observe(_evidence):
        """The store confirmed the image cached."""
        return _observed({})

    net = [{"ens4": (0, 0)}, {"ens4": (52_438_016, 9)}]
    usage, _, _, _ = await _run_transfer_phase(
        tmp_path, monkeypatch, observe=observe, net=net
    )
    assert usage.net_rx_bytes == 52_438_016
    assert usage.registry_pull_bytes == 0
    assert usage.registry_pull_bytes_by_region == {}


async def test_an_unstaged_harbor_ar_pull_leaves_registry_bytes_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An AR image Harbor pulled itself was never observed, so a zero from staging
    alone is not written as the phase's total."""

    async def observe(_evidence):
        """Staging saw only cached layers."""
        return _observed({})

    other = "us-east1-docker.pkg.dev/p/ge/env@sha256:" + "f" * 64
    usage, _, _, _ = await _run_transfer_phase(
        tmp_path, monkeypatch, observe=observe, net=[None, None], lock_ref=other
    )
    assert usage.registry_pull_bytes is None
    assert usage.registry_pull_bytes_by_region is None
    assert usage.net_rx_bytes is None and usage.net_tx_bytes is None


@pytest.mark.parametrize(
    ("platforms", "expected"),
    [
        (("linux/x86_64",), (0, {})),
        (("linux/arm64",), (None, None)),
        (("linux/amd64", "linux/arm64"), (None, None)),
    ],
)
async def test_cached_staging_must_cover_each_compose_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platforms, expected
) -> None:
    """A cached AMD64 pin cannot establish a zero for an ARM64 service."""

    async def observe(_evidence):
        """The staged image was cached."""
        return _observed({})

    compose = "services:\n" + "".join(
        f"  app{i}:\n    image: {_REMOTE}\n    platform: {platform}\n"
        for i, platform in enumerate(platforms)
    )
    usage, done, _, _ = await _run_transfer_phase(
        tmp_path,
        monkeypatch,
        observe=observe,
        net=[None, None],
        compose=compose,
        layers=(),
    )
    assert done.status is RunStatus.SUCCEEDED
    assert (usage.registry_pull_bytes, usage.registry_pull_bytes_by_region) == expected


@pytest.mark.parametrize("failure", ["oversized", "invalid-utf8", "truncated-json"])
async def test_rejected_source_build_log_withholds_cached_total(
    tmp_path: Path, failure: str
) -> None:
    """A rejected trial log cannot prove that the builder pulled nothing."""
    from ge_core.gcp_batch.runner import (
        MAX_INGEST_JSON_BYTES,
        _registry_pull_bytes,
        _source_build_pull_plan,
    )

    job_id = uuid4()
    trial = tmp_path / LOCAL_JOBS_SUBDIR / str(job_id) / "trial-1"
    trial.mkdir(parents=True)
    log = trial / "image-build-environment.jsonl"
    if failure == "oversized":
        with log.open("wb") as stream:
            stream.truncate(MAX_INGEST_JSON_BYTES + 1)
    elif failure == "invalid-utf8":
        log.write_bytes(b"\xff")
    else:
        log.write_bytes(b'{"role":"environment","command":["buildx","build"')

    async def observe(_evidence):
        """Staging saw only cached layers."""
        return _observed({})

    builders = _source_build_pull_plan(tmp_path, {_REMOTE}, job_id=job_id)
    total = await _registry_pull_bytes(
        observe, [_staged_pull(())], builders, unobserved=False
    )
    assert total is None
    assert any(builder.incomplete and builder.pulls is None for builder in builders)


async def test_a_failing_registry_collection_still_finishes_the_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Collection is a measurement: its failure leaves the registry fields unknown and
    the phase's result, CAS and NIC observations stand."""

    async def observe(_evidence):
        """The registry read fails."""
        raise RuntimeError("registry unreachable")

    usage, done, _, _ = await _run_transfer_phase(
        tmp_path, monkeypatch, observe=observe, net=[{"ens4": (0, 0)}] * 2
    )
    assert done.status is RunStatus.SUCCEEDED
    assert usage.registry_pull_bytes is None
    assert usage.cas_read_bytes is not None and usage.net_rx_bytes == 0


def test_main_observes_registry_pulls_as_the_vm_service_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`main` gives `run_phase` an observer whose resolver reads AR with the VM's
    default credentials, as the worker's `factory.py` resolver does."""
    import google.auth

    from ge_core.gcp_batch import objects, registry, runner

    captured: dict = {}

    async def fake_run_phase(**kwargs):
        """Keep the wiring; finish as a phase would."""
        captured.update(kwargs)
        return PhaseDone(
            job_id=kwargs["job_id"],
            phase=kwargs["phase"],
            status=RunStatus.SUCCEEDED,
            output_digest="sha256:" + "0" * 64,
            started_at=datetime(2026, 12, 21, tzinfo=UTC),
            finished_at=datetime(2026, 12, 21, 0, 0, 1, tzinfo=UTC),
        )

    credentials = object()
    used: list = []

    async def observed(self, evidence):
        """Record which credentials this resolver holds."""
        used.append((self._token is not None, evidence))
        return registry.ObservedLayerBytes(
            by_region={"us-east1": 1}, withheld=frozenset()
        )

    monkeypatch.setattr(runner, "run_phase", fake_run_phase)
    monkeypatch.setattr(objects, "GcsNamedObjectStore", lambda *_a, **_k: object())
    monkeypatch.setattr(google.auth, "default", lambda: (credentials, "p"))

    def credentials_token(given):
        """Record the credentials the resolver was built with."""
        used.append(given)
        return lambda: None

    monkeypatch.setattr(
        registry.RegistryImageResolver,
        "_credentials_token",
        staticmethod(credentials_token),
    )
    monkeypatch.setattr(
        registry.RegistryImageResolver, "observed_layer_bytes", observed
    )
    job = uuid4()
    argv = ["--phase", "agent", "--job-id", str(job), "--bucket", "b", "--project", "p"]
    assert runner.main(argv) == 0
    got = asyncio.run(captured["observe_registry"]([]))
    assert got.by_region == {"us-east1": 1}
    assert used == [credentials, (True, [])]


def test_stage_images_keeps_a_pull_that_finished_as_its_deadline_fired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deadline that fires after the pull exited 0, before it is cancelled, kills
    nothing and is no timeout, as `subprocess.run(timeout=...)` returned success."""
    import threading

    from ge_core.gcp_batch import runner

    class LateTimer:
        """Fires its function when cancelled: the deadline lost the race."""

        def __init__(self, _seconds, function) -> None:
            """Hold *function* until `cancel`."""
            self.function = function

        def start(self) -> None:
            """Arm nothing."""

        def cancel(self) -> None:
            """Fire now, after the pull's output ended."""
            self.function()

    monkeypatch.setattr(threading, "Timer", LateTimer)
    fake, _ = _fake_docker(tmp_path, info=_CONTAINERD_INFO, pull=_qa_pull(_REMOTE))
    pulls = runner.stage_images({"sidecar:1": _REMOTE}, docker=str(fake))
    assert pulls == [_staged_pull((_LAYER_B, _LAYER_C))]


async def test_a_lock_naming_the_staged_local_image_is_observed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Harbor's lock may name an image by its `manifest.images` key, which staging
    pulled and tagged, so a cached staging pull stays a verified zero."""

    async def observe(_evidence):
        """Staging saw only cached layers."""
        return _observed({})

    local = "us-east1-docker.pkg.dev/p/ge/sidecar:1"
    monkeypatch.setattr(
        "ge_core.gcp_batch.runner._lock_ar_refs", lambda *_a, **_k: {local}
    )
    harbor = _fake_harbor(tmp_path)
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    manifest = manifest.model_copy(update={"images": {local: _REMOTE}})
    await named.write(
        manifest_object(manifest.job_id, BatchPhase.AGENT),
        manifest.model_dump_json().encode(),
    )
    await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        stage=lambda _images: [_staged_pull(())],
        observe_registry=observe,
        collect_image_digests=lambda _dir, _refs, **_kw: {},
        usage=cast(UsageSampler, _Sampled()),
    )
    usage = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest.job_id, BatchPhase.AGENT))
    )
    assert usage.registry_pull_bytes == 0
