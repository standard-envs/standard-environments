"""The in-VM runner against a directory-backed bucket and a fake `harbor`."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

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
    PhaseSetupError,
    _load_secret_from_env,
    resolve_job_config,
    run_phase,
)
from ge_core.gcp_batch.usage import PhaseUsage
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
        collect_image_digests=lambda _dir, _refs: {"example/img:1": "sha256:abc"},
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
        collect_image_digests=lambda _dir, _refs: {},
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
        collect_image_digests=lambda _dir, _refs: {},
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
        collect_image_digests=lambda _dir, _refs: {},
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
        collect_image_digests=lambda _dir, _refs: {},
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
        collect_image_digests=lambda _dir, _refs: {},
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
        collect_image_digests=lambda _dir, _refs: {},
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
        collect_image_digests=lambda _dir, _refs: {},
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
        collect_image_digests=lambda _dir, _refs: {},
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
        f"pull --quiet {remote}",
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
    assert log.read_text().splitlines() == [f"pull --quiet {remote}"]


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
        collect_image_digests=lambda _dir, _refs: {},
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
        collect_image_digests=lambda *_: {},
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
        collect_image_digests=lambda _dir, _refs: {},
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
            collect_image_digests=lambda _dir, _refs: {},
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


async def test_run_phase_records_cas_registry_and_net_transfer_bytes_in_usage(
    tmp_path: Path,
) -> None:
    """`run_phase` records CAS read/write, per-region wire AR pulls, and NIC deltas."""
    from functools import partial

    from ge_core.gcp_batch.manifest import usage_object
    from ge_core.gcp_batch.runner import stage_images
    from ge_core.gcp_batch.usage import PhaseUsage

    harbor = _fake_harbor(tmp_path)
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    east_img = "us-east1-docker.pkg.dev/p/ge/east@sha256:" + "a" * 64
    west_img = "us-west1-docker.pkg.dev/p/ge/west@sha256:" + "b" * 64
    direct_west = "us-west1-docker.pkg.dev/pub/repo/direct@sha256:" + "c" * 64
    # Rewrite task.toml in task_cas to declare a direct digest-pinned AR image.
    task_src = tmp_path / "direct-task"
    task_src.mkdir()
    (task_src / "task.toml").write_text(
        f'[environment]\ndocker_image = "{direct_west}"\n'
    )
    direct_stored = await task_cas.put_dir_layered(task_src)
    manifest = manifest.model_copy(
        update={
            "task_archive_digests": [direct_stored.digest],
            "harbor_job_config": {
                **manifest.harbor_job_config,
                "tasks": [{"path": f"cas:{direct_stored.digest}"}],
            },
            "images": {"east:1": east_img, "west:1": west_img},
        }
    )
    await named.write(
        manifest_object(manifest.job_id, BatchPhase.AGENT),
        manifest.model_dump_json().encode(),
    )

    net_dev = tmp_path / "net_dev"
    net_rx = [1000]
    net_tx = [2000]

    def write_net() -> None:
        """Write current simulated `/proc/net/dev` counters."""
        net_dev.write_text(
            "Inter-| Receive | Transmit\n"
            " face |bytes packets errs drop fifo frame compressed multicast"
            "|bytes packets errs drop fifo colls carrier compressed\n"
            "    lo: 9999 1 0 0 0 0 0 0 9999 1 0 0 0 0 0 0\n"
            f"  ens4: {net_rx[0]} 5 0 0 0 0 0 0 {net_tx[0]} 5 0 0 0 0 0 0\n"
        )

    write_net()
    # Fake docker advances ens4 rx by 10_000 for east_img and 30_000 for west_img.
    east_line = (
        "Inter-| R | T\\n face |b\\n ens4: 11000 5 0 0 0 0 0 0 2000 5 0 0 0 0 0 0\\n"
    )
    west_line = (
        "Inter-| R | T\\n face |b\\n ens4: 41000 5 0 0 0 0 0 0 2000 5 0 0 0 0 0 0\\n"
    )
    fake_docker = tmp_path / "docker"
    fake_docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "pull" ]; then\n'
        f'  if [ "$3" = "{east_img}" ]; then\n'
        f'    printf "{east_line}" > "{net_dev}"\n'
        "  fi\n"
        f'  if [ "$3" = "{west_img}" ]; then\n'
        f'    printf "{west_line}" > "{net_dev}"\n'
        "  fi\n"
        "fi\n"
        "exit 0\n"
    )
    fake_docker.chmod(0o755)
    prepulled: list[str] = []

    def fake_prepull(ref: str, _dev: Path) -> int:
        """Simulate pre-pulling the direct digest-pinned AR image (50_000 wire rx)."""
        prepulled.append(ref)
        net_rx[0] = 91_000
        net_tx[0] = 9200
        write_net()
        return 50_000

    before_cas_read = task_cas.bytes_read
    await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        stage=partial(stage_images, docker=str(fake_docker)),
        usage=_Sampled(),
        net_dev=net_dev,
        prepull_ar_image=fake_prepull,
    )
    usage = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest.job_id, BatchPhase.AGENT))
    )
    assert usage.cas_read_bytes == task_cas.bytes_read - before_cas_read
    assert usage.cas_read_bytes is not None and usage.cas_read_bytes > 0
    assert prepulled == [direct_west]
    assert usage.registry_pull_bytes_by_region == {
        "us-east1": 10_000,
        "us-west1": 80_000,
    }
    assert usage.registry_pull_bytes == 90_000
    assert (usage.net_rx_bytes, usage.net_tx_bytes) == (90_000, 7200)


def test_task_direct_ar_refs_and_local_docker_diff_ids(tmp_path: Path) -> None:
    """Discover direct AR pins in task.toml/Compose and read local Docker diff_ids."""
    from ge_core.gcp_batch.runner import (
        _local_docker_layer_diff_ids,
        _prepull_ar_image,
        _task_direct_ar_refs,
    )

    toml_ref = "us-west1-docker.pkg.dev/pub/repo/a@sha256:" + "a" * 64
    compose_ref = "europe-west1-docker.pkg.dev/pub/repo/b@sha256:" + "b" * 64
    step_yml_ref = "us-central1-docker.pkg.dev/pub/repo/step@sha256:" + "d" * 64
    (tmp_path / "task.toml").write_text(
        f'[environment]\ndocker_image = "{toml_ref}"\n\n[[steps]]\nname = "grade"\n'
    )
    (tmp_path / "environment").mkdir()
    (tmp_path / "environment" / "docker-compose.yaml").write_text(
        f"services:\n  db:\n    image: {compose_ref}\n  web:\n    image: nginx:1\n"
    )
    step_dir = tmp_path / "steps" / "grade" / "tests"
    step_dir.mkdir(parents=True)
    (step_dir / "docker-compose.yaml").write_text(
        f"services:\n  verifier:\n    image: {step_yml_ref}\n"
    )
    assert _task_direct_ar_refs(tmp_path) == {toml_ref, compose_ref, step_yml_ref}

    layers_json = '["sha256:aaa","sha256:bbb"]'
    fake_docker = tmp_path / "docker"
    fake_docker.write_text(
        "#!/bin/sh\n"
        'if [ "$2" = "ls" ]; then echo "img1"; exit 0; fi\n'
        f'if [ "$2" = "inspect" ]; then echo \'{layers_json}\'; exit 0; fi\n'
        "exit 1\n"
    )
    fake_docker.chmod(0o755)
    assert _local_docker_layer_diff_ids(docker=str(fake_docker)) == frozenset(
        {"sha256:aaa", "sha256:bbb"}
    )
    # Fail-open when docker pull returns non-zero (returns (False, rx_or_none)).
    assert _prepull_ar_image(
        toml_ref, tmp_path / "missing", docker=str(fake_docker)
    ) == (
        False,
        None,
    )


async def test_source_build_cancelled_before_pull_bills_zero_for_unpulled_dep(
    tmp_path: Path,
) -> None:
    """Unpulled source-build deps record 0 bytes; fetched ones are capped by rx."""
    from functools import partial

    from ge_core.gcp_batch.egress import sidecar_local_name
    from ge_core.gcp_batch.manifest import usage_object
    from ge_core.gcp_batch.runner import (
        _cap_bytes_by_region,
        _source_build_fetched_ar_refs,
        stage_images,
    )
    from ge_core.gcp_batch.usage import PhaseUsage

    sidecar = "us-east1-docker.pkg.dev/p/ge/sidecar@sha256:" + "1" * 64
    dep_unpulled = (
        "us-west1-docker.pkg.dev/p/ge-source-mirror/ubuntu@sha256:" + "2" * 64
    )
    dep_fetched = "us-west1-docker.pkg.dev/p/ge-source-mirror/python@sha256:" + "3" * 64

    logs = tmp_path / "build-logs"
    logs.mkdir()
    (logs / "image-build-environment.jsonl").write_text(
        json.dumps(
            {
                "role": "environment",
                "command": ["buildx", "build", "--builder"],
                "output": "truncated tail without pull lines",
                "pulled_refs": [dep_fetched],
            }
        )
        + "\n"
    )
    assert _source_build_fetched_ar_refs(logs, [dep_unpulled, dep_fetched]) == {
        dep_fetched
    }
    assert _cap_bytes_by_region({"us-west1": 500, "us-east1": 300}, 400) == {
        "us-east1": 300,
        "us-west1": 100,
    }

    harbor = _fake_harbor(tmp_path)
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    src_task = tmp_path / "source-task"
    (src_task / "environment").mkdir(parents=True)
    (src_task / "task.toml").write_text(
        '[metadata.ge]\nimage_policy = "on_demand"\n\n'
        '[metadata.ge.build_network]\nmode = "none"\n\n'
        f'[metadata.ge.source_images]\n"ubuntu:22.04" = "{dep_unpulled}"\n'
    )
    (src_task / "environment" / "Dockerfile").write_text(
        "FROM ubuntu:22.04\nRUN echo ok\n"
    )
    stored_src = await task_cas.put_dir_layered(src_task)
    manifest = manifest.model_copy(
        update={
            "task_archive_digests": [stored_src.digest],
            "harbor_job_config": {
                **manifest.harbor_job_config,
                "tasks": [{"path": f"cas:{stored_src.digest}"}],
            },
            "images": {
                sidecar_local_name(): sidecar,
                "ubuntu:22.04": dep_unpulled,
            },
        }
    )
    await named.write(
        manifest_object(manifest.job_id, BatchPhase.AGENT),
        manifest.model_dump_json().encode(),
    )
    net_dev = tmp_path / "net_dev"
    net_dev.write_text(
        "Inter-| R | T\n face |b\n ens4: 1000 1 0 0 0 0 0 0 1000 1 0 0 0 0 0 0\n"
    )
    fake_docker = tmp_path / "docker"
    fake_docker.write_text("#!/bin/sh\nexit 0\n")
    fake_docker.chmod(0o755)
    fallback_calls: list[set[str]] = []

    async def fallback_measure(refs, _cached) -> dict[str, int]:
        """Record any fallback measurement calls."""
        fallback_calls.append(set(refs))
        return {"us-west1": 1_000_000_000}

    await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        stage=partial(stage_images, docker=str(fake_docker)),
        usage=_Sampled(),
        net_dev=net_dev,
        measure_registry_pull=fallback_measure,
    )
    usage = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest.job_id, BatchPhase.AGENT))
    )
    assert fallback_calls == []
    assert usage.registry_pull_bytes_by_region == {"us-east1": 0}
    assert usage.registry_pull_bytes == 0


async def test_agent_phase_with_verifier_disabled_does_not_prepull_verifier_ar_images(
    tmp_path: Path,
) -> None:
    """Split AGENT phase (`verifier.disable=True`) pre-pulls only agent AR images."""
    from ge_core.gcp_batch.manifest import usage_object
    from ge_core.gcp_batch.runner import _task_direct_ar_refs
    from ge_core.gcp_batch.usage import PhaseUsage

    env_ref = "us-east1-docker.pkg.dev/pub/repo/env@sha256:" + "1" * 64
    env_compose_ref = "us-east1-docker.pkg.dev/pub/repo/db@sha256:" + "2" * 64
    verifier_ref = "us-west1-docker.pkg.dev/pub/repo/verifier@sha256:" + "3" * 64
    tests_compose_ref = "us-west1-docker.pkg.dev/pub/repo/tcompose@sha256:" + "4" * 64
    step_yml_ref = "europe-west1-docker.pkg.dev/pub/repo/step@sha256:" + "5" * 64

    task_src = tmp_path / "split-task"
    (task_src / "environment").mkdir(parents=True)
    (task_src / "tests").mkdir(parents=True)
    (task_src / "steps" / "grade" / "tests").mkdir(parents=True)
    (task_src / "task.toml").write_text(
        f'[environment]\ndocker_image = "{env_ref}"\n\n'
        "[verifier]\n"
        'environment_mode = "separate"\n\n'
        "[verifier.environment]\n"
        f'docker_image = "{verifier_ref}"\n\n'
        '[[steps]]\nname = "grade"\n'
    )
    (task_src / "environment" / "docker-compose.yaml").write_text(
        f"services:\n  db:\n    image: {env_compose_ref}\n"
    )
    (task_src / "tests" / "docker-compose.yaml").write_text(
        f"services:\n  judge:\n    image: {tests_compose_ref}\n"
    )
    (task_src / "steps" / "grade" / "tests" / "docker-compose.yaml").write_text(
        f"services:\n  stepjudge:\n    image: {step_yml_ref}\n"
    )

    assert _task_direct_ar_refs(
        task_src, phase=BatchPhase.AGENT, verifier_disabled=True
    ) == {env_ref, env_compose_ref}
    assert _task_direct_ar_refs(
        task_src, phase=BatchPhase.GRADER, verifier_disabled=False
    ) == {verifier_ref, tests_compose_ref, step_yml_ref}
    assert _task_direct_ar_refs(
        task_src, phase=BatchPhase.AGENT, verifier_disabled=False
    ) == {env_ref, env_compose_ref, verifier_ref, tests_compose_ref, step_yml_ref}

    # Shared-verifier grader still needs the environment image.
    shared_task = tmp_path / "shared-task"
    shared_task.mkdir()
    (shared_task / "task.toml").write_text(
        f'[environment]\ndocker_image = "{env_ref}"\n'
    )
    assert _task_direct_ar_refs(
        shared_task, phase=BatchPhase.GRADER, verifier_disabled=False
    ) == {env_ref}

    harbor = _fake_harbor(tmp_path)
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    stored = await task_cas.put_dir_layered(task_src)
    manifest = manifest.model_copy(
        update={
            "task_archive_digests": [stored.digest],
            "harbor_job_config": {
                **manifest.harbor_job_config,
                "tasks": [{"path": f"cas:{stored.digest}"}],
                "verifier": {"disable": True},
            },
            "images": {},
        }
    )
    await named.write(
        manifest_object(manifest.job_id, BatchPhase.AGENT),
        manifest.model_dump_json().encode(),
    )
    net_dev = tmp_path / "net_dev"
    net_dev.write_text(
        "Inter-| R | T\n face |b\n ens4: 1000 1 0 0 0 0 0 0 1000 1 0 0 0 0 0 0\n"
    )
    prepulled: list[str] = []
    fallback_calls: list[set[str]] = []

    def fake_prepull(ref: str, _dev: Path) -> int:
        """Record which direct AR refs are pre-pulled on the agent VM."""
        prepulled.append(ref)
        return 1000

    async def fallback_measure(refs, _cached) -> dict[str, int]:
        """Record any unmeasured refs reaching fallback."""
        fallback_calls.append(set(refs))
        return {}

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
        usage=_Sampled(),
        net_dev=net_dev,
        prepull_ar_image=fake_prepull,
        measure_registry_pull=fallback_measure,
    )
    assert set(prepulled) == {env_ref, env_compose_ref}
    assert fallback_calls == []
    usage = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest.job_id, BatchPhase.AGENT))
    )
    assert usage.registry_pull_bytes_by_region == {"us-east1": 2000}
    assert usage.registry_pull_bytes == 2000


async def test_partial_source_pull_charges_only_reported_bytes_not_unrelated_rx(
    tmp_path: Path,
) -> None:
    """1 MB partial AR pull + 499 MB internet rx bills 1 MB AR (leaving 499 MB NAT)."""
    from functools import partial

    from ge_core.gcp_batch.egress import sidecar_local_name
    from ge_core.gcp_batch.manifest import usage_object
    from ge_core.gcp_batch.runner import stage_images
    from ge_core.gcp_batch.usage import PhaseUsage

    sidecar = "us-east1-docker.pkg.dev/p/ge/sidecar@sha256:" + "1" * 64
    dep_partial = "us-west1-docker.pkg.dev/p/ge-source-mirror/large@sha256:" + "7" * 64
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    src_task = tmp_path / "partial-task"
    (src_task / "environment").mkdir(parents=True)
    (src_task / "task.toml").write_text(
        '[metadata.ge]\nimage_policy = "on_demand"\n\n'
        '[metadata.ge.build_network]\nmode = "none"\n\n'
        f'[metadata.ge.source_images]\n"large:1" = "{dep_partial}"\n'
    )
    (src_task / "environment" / "Dockerfile").write_text("FROM large:1\nRUN echo ok\n")
    stored_src = await task_cas.put_dir_layered(src_task)
    manifest = manifest.model_copy(
        update={
            "task_archive_digests": [stored_src.digest],
            "harbor_job_config": {
                **manifest.harbor_job_config,
                "tasks": [{"path": f"cas:{stored_src.digest}"}],
            },
            "images": {sidecar_local_name(): sidecar, "large:1": dep_partial},
        }
    )
    await named.write(
        manifest_object(manifest.job_id, BatchPhase.AGENT),
        manifest.model_dump_json().encode(),
    )
    net_dev = tmp_path / "net_dev"
    net_dev.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    # Fake Harbor writes partial_pull_bytes=1 MB and bumps ens4 rx by 500 MB total.
    work = tmp_path / "work"
    job_dir = work / "runner" / str(manifest.job_id)
    harbor = tmp_path / "fake-harbor-partial"
    partial_line = json.dumps(
        {
            "role": "environment",
            "command": ["buildx", "build", "--builder"],
            "output": "cancelled",
            "pulled_refs": [],
            "partial_pull_bytes": {dep_partial: 1_000_000},
        }
    )
    log_dst = (
        job_dir / "jobs" / str(manifest.job_id) / "t1" / "image-build-environment.jsonl"
    )
    result_dst = job_dir / "jobs" / str(manifest.job_id) / "result.json"
    net_after = (
        "Inter-| R | T\\n face |b\\n ens4: 500000000 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\\n"
    )
    harbor.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir}/jobs/{manifest.job_id}/t1"\n'
        f"printf '%s\\n' '{partial_line}' > \"{log_dst}\"\n"
        f'printf "{net_after}" > "{net_dev}"\n'
        f'printf \'{{"id":"{manifest.job_id}"}}\' > "{result_dst}"\n'
        "exit 0\n"
    )
    harbor.chmod(0o755)
    fake_docker = tmp_path / "docker"
    fake_docker.write_text("#!/bin/sh\nexit 0\n")
    fake_docker.chmod(0o755)
    fallback_calls: list[set[str]] = []

    async def fallback_measure(refs, _cached) -> dict[str, int]:
        """Must not be called for a partial pull's full 1 GB manifest."""
        fallback_calls.append(set(refs))
        return {"us-west1": 1_000_000_000}

    await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work,
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        stage=partial(stage_images, docker=str(fake_docker)),
        usage=_Sampled(),
        net_dev=net_dev,
        measure_registry_pull=fallback_measure,
    )
    usage = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest.job_id, BatchPhase.AGENT))
    )
    assert fallback_calls == []
    assert usage.registry_pull_bytes_by_region == {"us-east1": 0, "us-west1": 1_000_000}
    assert usage.registry_pull_bytes == 1_000_000
    assert usage.net_rx_bytes == 500_000_000

    # Completed source-build pull passes empty cached_diff_ids (ephemeral BuildKit).
    completed_line = json.dumps(
        {
            "role": "environment",
            "command": ["buildx", "build", "--builder"],
            "output": "truncated",
            "pulled_refs": [dep_partial],
        }
    )
    work2 = tmp_path / "work2"
    job_dir2 = work2 / "runner" / str(manifest.job_id)
    log_dst2 = (
        job_dir2
        / "jobs"
        / str(manifest.job_id)
        / "t1"
        / "image-build-environment.jsonl"
    )
    result_dst2 = job_dir2 / "jobs" / str(manifest.job_id) / "result.json"
    harbor2 = tmp_path / "fake-harbor-complete"
    harbor2.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir2}/jobs/{manifest.job_id}/t1"\n'
        f"printf '%s\\n' '{completed_line}' > \"{log_dst2}\"\n"
        f'printf "{net_after}" > "{net_dev}"\n'
        f'printf \'{{"id":"{manifest.job_id}"}}\' > "{result_dst2}"\n'
        "exit 0\n"
    )
    harbor2.chmod(0o755)
    net_dev.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    seen_cached: list[tuple[set[str], frozenset[str]]] = []

    async def capture_measure(refs, cached) -> dict[str, int]:
        """Record `(refs, cached_diff_ids)` passed to the fallback resolver."""
        seen_cached.append((set(refs), frozenset(cached)))
        return {"us-west1": 250_000_000}

    await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work2,
        secret=None,
        harbor_bin=str(harbor2),
        poll_seconds=0.05,
        stage=partial(stage_images, docker=str(fake_docker)),
        usage=_Sampled(),
        net_dev=net_dev,
        local_layer_diff_ids=lambda: frozenset({"sha256:host-cached"}),
        measure_registry_pull=capture_measure,
    )
    assert seen_cached == [({dep_partial}, frozenset())]
    usage2 = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest.job_id, BatchPhase.AGENT))
    )
    assert usage2.registry_pull_bytes_by_region == {
        "us-east1": 0,
        "us-west1": 250_000_000,
    }


async def test_per_builder_summation_interpolation_failed_prepull_and_incomplete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover per-builder summing, platform forwarding, Compose interpolation,
    failed direct pre-pull gating, and `registry_pull_incomplete` flagging."""
    from functools import partial

    from ge_core.gcp_batch.egress import sidecar_local_name
    from ge_core.gcp_batch.manifest import usage_object
    from ge_core.gcp_batch.runner import (
        _source_build_pull_evidence,
        _task_direct_ar_refs,
        stage_images,
    )
    from ge_core.gcp_batch.usage import PhaseUsage

    # 1. Compose interpolation resolves `${X:-ar_ref}` in image & type=image volume.
    interp_ref = "us-west1-docker.pkg.dev/pub/repo/interp@sha256:" + "8" * 64
    vol_img_ref = "europe-west1-docker.pkg.dev/pub/repo/volimg@sha256:" + "9" * 64
    interp_task = tmp_path / "interp-task"
    (interp_task / "environment").mkdir(parents=True)
    (interp_task / "task.toml").write_text("[environment]\n")
    (interp_task / "environment" / "docker-compose.yaml").write_text(
        f"services:\n  app:\n    image: ${{CUSTOM_IMG:-{interp_ref}}}\n"
        f"    volumes:\n      - type: image\n"
        f"        source: ${{VOL_IMG:-{vol_img_ref}}}\n"
        f"        target: /data\n"
    )
    assert _task_direct_ar_refs(interp_task) == {interp_ref, vol_img_ref}
    # Keep a single-ref task for the prepull failure cases below.
    single_interp_task = tmp_path / "single-interp-task"
    (single_interp_task / "environment").mkdir(parents=True)
    (single_interp_task / "task.toml").write_text("[environment]\n")
    (single_interp_task / "environment" / "docker-compose.yaml").write_text(
        f"services:\n  app:\n    image: ${{CUSTOM_IMG:-{interp_ref}}}\n"
    )

    # 2. Independent builders each sum cold downloads (completed & partial) + platform.
    base_ref = "us-west1-docker.pkg.dev/p/ge-source-mirror/base@sha256:" + "a" * 64
    part_ref = "europe-west1-docker.pkg.dev/p/ge-source-mirror/p@sha256:" + "b" * 64
    trials_dir = tmp_path / "two-builders"
    (trials_dir / "t1").mkdir(parents=True)
    (trials_dir / "t2").mkdir(parents=True)
    for idx in ("t1", "t2"):
        (trials_dir / idx / "image-build-environment.jsonl").write_text(
            json.dumps(
                {
                    "role": "environment",
                    "command": ["buildx", "build", "--builder"],
                    "platform": "linux/arm64",
                    "pulled_refs": [base_ref],
                    "partial_pull_bytes": {part_ref: 1_000_000},
                }
            )
            + "\n"
        )
    builders = _source_build_pull_evidence(trials_dir, [base_ref, part_ref])
    assert len(builders) == 2
    assert builders[0] == (
        {"linux/arm64": {base_ref}},
        {(part_ref, "linux/arm64"): 1_000_000},
    )
    assert builders[1] == (
        {"linux/arm64": {base_ref}},
        {(part_ref, "linux/arm64"): 1_000_000},
    )

    # 3. Failed direct pre-pull is NOT billed when Harbor never pulled it.
    harbor = _fake_harbor(tmp_path)
    named, trees, task_cas, manifest = await _stage(tmp_path, phase=BatchPhase.AGENT)
    stored_interp = await task_cas.put_dir_layered(single_interp_task)
    manifest = manifest.model_copy(
        update={
            "task_archive_digests": [stored_interp.digest],
            "harbor_job_config": {
                **manifest.harbor_job_config,
                "tasks": [{"path": f"cas:{stored_interp.digest}"}],
            },
            "images": {},
        }
    )
    await named.write(
        manifest_object(manifest.job_id, BatchPhase.AGENT),
        manifest.model_dump_json().encode(),
    )
    net_dev = tmp_path / "net_dev_fail"
    net_dev.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    fallback_calls: list[set[str]] = []

    async def spy_measure(refs, _cached, **_kw) -> dict[str, int] | None:
        fallback_calls.append(set(refs))
        return None

    await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work_fail_prepull",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        stage=lambda _images: None,
        usage=_Sampled(),
        net_dev=net_dev,
        prepull_ar_image=lambda _ref, _dev: (False, 0),
        local_repo_digests=lambda: frozenset(),
        measure_registry_pull=spy_measure,
    )
    assert fallback_calls == []
    usage_none = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest.job_id, BatchPhase.AGENT))
    )
    assert usage_none.registry_pull_bytes == 0

    # Failed same-region pre-pull transferring 500 MB before returning non-zero
    # preserves those 500 MB in pull_by_region so 0 bytes leak to Cloud NAT.
    net_500 = tmp_path / "net_500"
    net_500.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    net_500_after = (
        "Inter-| R | T\\n face |b\\n ens4: 500000000 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\\n"
    )
    failing_docker = tmp_path / "docker_fail_500"
    failing_docker.write_text(
        f'#!/bin/sh\nprintf "{net_500_after}" > "{net_500}"\nexit 1\n'
    )
    failing_docker.chmod(0o755)
    from ge_core.gcp_batch.runner import _prepull_ar_image

    assert _prepull_ar_image(interp_ref, net_500, docker=str(failing_docker)) == (
        False,
        500_000_000,
    )
    net_500.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work_fail_500",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        stage=lambda _images: None,
        usage=_Sampled(),
        net_dev=net_500,
        prepull_ar_image=partial(_prepull_ar_image, docker=str(failing_docker)),
        local_repo_digests=lambda: frozenset(),
        measure_registry_pull=spy_measure,
    )
    assert fallback_calls == []
    usage_500 = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest.job_id, BatchPhase.AGENT))
    )
    assert usage_500.registry_pull_bytes_by_region == {"us-west1": 500_000_000}
    assert usage_500.registry_pull_bytes == 500_000_000
    assert usage_500.net_rx_bytes == 500_000_000

    # 500 MB failed pre-pull + Harbor completes 1 GB image + 500 MB internet rx ->
    # fallback subtracts recorded 500 MB so total AR = 1 GB (leaving 500 MB NAT).
    net_reconcile = tmp_path / "net_reconcile"
    net_reconcile.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    work_rec = tmp_path / "work_reconcile"
    job_dir_rec = work_rec / "runner" / str(manifest.job_id)
    res_rec = job_dir_rec / "jobs" / str(manifest.job_id) / "result.json"
    net_rec_after = (
        "Inter-| R | T\\n face |b\\n ens4: 1500000000 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\\n"
    )
    harbor_rec = tmp_path / "fake-harbor-reconcile"
    harbor_rec.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir_rec}/jobs/{manifest.job_id}"\n'
        f'printf "{net_rec_after}" > "{net_reconcile}"\n'
        f'printf \'{{"id":"{manifest.job_id}"}}\' > "{res_rec}"\n'
        "exit 0\n"
    )
    harbor_rec.chmod(0o755)
    rec_snaps = [frozenset(), frozenset({interp_ref})]

    async def measure_1gb(_refs, _cached) -> dict[str, int]:
        return {"us-west1": 1_000_000_000}

    await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work_rec,
        secret=None,
        harbor_bin=str(harbor_rec),
        poll_seconds=0.05,
        stage=lambda _images: None,
        usage=_Sampled(),
        net_dev=net_reconcile,
        prepull_ar_image=lambda _ref, _dev: (False, 500_000_000),
        local_repo_digests=lambda: rec_snaps.pop(0),
        measure_registry_pull=measure_1gb,
    )
    usage_rec = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest.job_id, BatchPhase.AGENT))
    )
    assert usage_rec.registry_pull_bytes_by_region == {"us-west1": 1_000_000_000}
    assert usage_rec.registry_pull_bytes == 1_000_000_000
    assert usage_rec.net_rx_bytes == 1_500_000_000

    # Per-ref pulled_ref_platforms splits arm64 stage from amd64 build platform.
    mixed_dir = tmp_path / "mixed-plat"
    mixed_dir.mkdir()
    (mixed_dir / "image-build-environment.jsonl").write_text(
        json.dumps(
            {
                "role": "environment",
                "command": ["buildx", "build", "--builder"],
                "platform": "linux/amd64",
                "pulled_refs": [base_ref, part_ref],
                "pulled_ref_platforms": {
                    base_ref: "linux/arm64",
                    part_ref: "linux/amd64",
                },
            }
        )
        + "\n"
    )
    assert _source_build_pull_evidence(mixed_dir, [base_ref, part_ref]) == [
        ({"linux/arm64": {base_ref}, "linux/amd64": {part_ref}}, {})
    ]

    # Now simulate Harbor actually pulling `interp_ref` after pre-pull failed;
    # fallback runs once and never raises when measure_registry_pull returns None.
    snapshots = [frozenset(), frozenset({interp_ref})]
    await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work_incomplete",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        stage=lambda _images: None,
        usage=_Sampled(),
        net_dev=net_dev,
        prepull_ar_image=lambda _ref, _dev: None,
        local_repo_digests=lambda: snapshots.pop(0),
        measure_registry_pull=spy_measure,
    )
    assert fallback_calls == [{interp_ref}]
    usage_inc = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest.job_id, BatchPhase.AGENT))
    )
    assert usage_inc.registry_pull_bytes is None

    # 4. End-to-end 2-builder run sums both arm64 pulls (2x) + both 1 MB partials.
    sidecar = "us-east1-docker.pkg.dev/p/ge/sidecar@sha256:" + "1" * 64
    src_task = tmp_path / "two-builder-task"
    (src_task / "environment").mkdir(parents=True)
    (src_task / "task.toml").write_text(
        '[metadata.ge]\nimage_policy = "on_demand"\n\n'
        '[metadata.ge.build_network]\nmode = "none"\n\n'
        f'[metadata.ge.source_images]\n"base:1" = "{base_ref}"\n'
        f'"part:1" = "{part_ref}"\n'
    )
    (src_task / "environment" / "Dockerfile").write_text(
        "FROM base:1\nCOPY --from=part:1 /x /x\n"
    )
    stored_src = await task_cas.put_dir_layered(src_task)
    manifest2 = manifest.model_copy(
        update={
            "task_archive_digests": [stored_src.digest],
            "harbor_job_config": {
                **manifest.harbor_job_config,
                "tasks": [{"path": f"cas:{stored_src.digest}"}],
            },
            "images": {
                sidecar_local_name(): sidecar,
                "base:1": base_ref,
                "part:1": part_ref,
            },
        }
    )
    await named.write(
        manifest_object(manifest2.job_id, BatchPhase.AGENT),
        manifest2.model_dump_json().encode(),
    )
    work_two = tmp_path / "work_two"
    job_dir_two = work_two / "runner" / str(manifest2.job_id)
    ev_line = json.dumps(
        {
            "role": "environment",
            "command": ["buildx", "build", "--builder"],
            "platform": "linux/arm64",
            "pulled_refs": [base_ref],
            "partial_pull_bytes": {part_ref: 1_000_000},
        }
    )
    harbor_two = tmp_path / "fake-harbor-two"
    res_two = job_dir_two / "jobs" / str(manifest2.job_id) / "result.json"
    net_two = tmp_path / "net_dev_two"
    net_two.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    net_two_after = (
        "Inter-| R | T\\n face |b\\n ens4: 20000000 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\\n"
    )
    harbor_two.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir_two}/jobs/{manifest2.job_id}/t1" '
        f'"{job_dir_two}/jobs/{manifest2.job_id}/t2"\n'
        f"printf '%s\\n' '{ev_line}' > "
        f'"{job_dir_two}/jobs/{manifest2.job_id}/t1/image-build-environment.jsonl"\n'
        f"printf '%s\\n' '{ev_line}' > "
        f'"{job_dir_two}/jobs/{manifest2.job_id}/t2/image-build-environment.jsonl"\n'
        f'printf "{net_two_after}" > "{net_two}"\n'
        f'printf \'{{"id":"{manifest2.job_id}"}}\' > "{res_two}"\n'
        "exit 0\n"
    )
    harbor_two.chmod(0o755)
    fake_docker = tmp_path / "docker_two"
    fake_docker.write_text("#!/bin/sh\nexit 0\n")
    fake_docker.chmod(0o755)
    seen_platforms: list[dict[str, str]] = []

    async def measure_arm64(
        refs, _cached, *, platforms: dict[str, str] | None = None
    ) -> dict[str, int]:
        seen_platforms.append(dict(platforms or {}))
        return {"us-west1": 5_000_000}

    await run_phase(
        job_id=manifest2.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work_two,
        secret=None,
        harbor_bin=str(harbor_two),
        poll_seconds=0.05,
        stage=partial(stage_images, docker=str(fake_docker)),
        usage=_Sampled(),
        net_dev=net_two,
        measure_registry_pull=measure_arm64,
    )
    assert seen_platforms == [{base_ref: "linux/arm64"}, {base_ref: "linux/arm64"}]
    usage_two = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest2.job_id, BatchPhase.AGENT))
    )
    assert usage_two.registry_pull_bytes_by_region == {
        "us-east1": 0,
        "europe-west1": 2_000_000,
        "us-west1": 10_000_000,
    }
    assert usage_two.registry_pull_bytes == 12_000_000

    # 5. Same digest pulled for BOTH amd64 (100 MB) and arm64 (900 MB) bills 1,000 MB.
    dual_ev = json.dumps(
        {
            "role": "environment",
            "command": ["buildx", "build", "--builder"],
            "platform": "linux/amd64",
            "pulled_refs": [base_ref],
            "pulled_ref_platforms": {base_ref: ["linux/amd64", "linux/arm64"]},
        }
    )
    work_dual = tmp_path / "work_dual"
    job_dir_dual = work_dual / "runner" / str(manifest2.job_id)
    res_dual = job_dir_dual / "jobs" / str(manifest2.job_id) / "result.json"
    net_dual = tmp_path / "net_dual"
    net_dual.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    net_dual_after = (
        "Inter-| R | T\\n face |b\\n ens4: 1500000000 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\\n"
    )
    harbor_dual = tmp_path / "fake-harbor-dual"
    harbor_dual.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir_dual}/jobs/{manifest2.job_id}/t1"\n'
        f"printf '%s\\n' '{dual_ev}' > "
        f'"{job_dir_dual}/jobs/{manifest2.job_id}/t1/image-build-environment.jsonl"\n'
        f'printf "{net_dual_after}" > "{net_dual}"\n'
        f'printf \'{{"id":"{manifest2.job_id}"}}\' > "{res_dual}"\n'
        "exit 0\n"
    )
    harbor_dual.chmod(0o755)

    async def measure_by_plat(
        refs, _cached, *, platforms: dict[str, str] | None = None
    ) -> dict[str, int]:
        plat = (platforms or {}).get(next(iter(refs)), "linux/amd64")
        return {"us-west1": 900_000_000 if plat == "linux/arm64" else 100_000_000}

    await run_phase(
        job_id=manifest2.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work_dual,
        secret=None,
        harbor_bin=str(harbor_dual),
        poll_seconds=0.05,
        stage=partial(stage_images, docker=str(fake_docker)),
        usage=_Sampled(),
        net_dev=net_dual,
        measure_registry_pull=measure_by_plat,
    )
    usage_dual = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest2.job_id, BatchPhase.AGENT))
    )
    assert usage_dual.registry_pull_bytes_by_region == {
        "us-east1": 0,
        "us-west1": 1_000_000_000,
    }
    assert usage_dual.registry_pull_bytes == 1_000_000_000

    # 6. Compose service with `platform: linux/arm64` + `pull_policy: always` passes
    # `--platform linux/arm64` to `_prepull_ar_image` and measures its wire bytes.
    from ge_core.gcp_batch.runner import _task_direct_ar_targets

    plat_task = tmp_path / "plat-compose-task"
    (plat_task / "environment").mkdir(parents=True)
    (plat_task / "task.toml").write_text("[environment]\n")
    (plat_task / "environment" / "docker-compose.yaml").write_text(
        f"services:\n  arm:\n    image: {interp_ref}\n"
        "    platform: linux/arm64\n    pull_policy: always\n"
    )
    assert _task_direct_ar_targets(plat_task) == {(interp_ref, "linux/arm64")}
    net_plat = tmp_path / "net_plat"
    net_plat.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    args_log = tmp_path / "docker_plat_args.txt"
    docker_plat = tmp_path / "docker_plat"
    net_plat_after = (
        "Inter-| R | T\\n face |b\\n ens4: 75000000 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\\n"
    )
    docker_plat.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> "{args_log}"\n'
        f'printf "{net_plat_after}" > "{net_plat}"\n'
        "exit 0\n"
    )
    docker_plat.chmod(0o755)
    stored_plat = await task_cas.put_dir_layered(plat_task)
    manifest_plat = manifest.model_copy(
        update={
            "task_archive_digests": [stored_plat.digest],
            "harbor_job_config": {
                **manifest.harbor_job_config,
                "tasks": [{"path": f"cas:{stored_plat.digest}"}],
            },
            # Even when host-platform staged_images holds interp_ref, arm64 pre-pulls.
            "images": {"host:1": interp_ref},
        }
    )
    await named.write(
        manifest_object(manifest_plat.job_id, BatchPhase.AGENT),
        manifest_plat.model_dump_json().encode(),
    )
    await run_phase(
        job_id=manifest_plat.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work_plat",
        secret=None,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        stage=lambda _images: None,
        usage=_Sampled(),
        net_dev=net_plat,
        prepull_ar_image=partial(_prepull_ar_image, docker=str(docker_plat)),
    )
    assert f"pull --quiet --platform linux/arm64 {interp_ref}" in args_log.read_text()
    usage_plat = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest_plat.job_id, BatchPhase.AGENT))
    )
    assert usage_plat.registry_pull_bytes_by_region == {"us-west1": 75_000_000}
    assert usage_plat.registry_pull_bytes == 75_000_000

    # 7. Same digest completes linux/amd64 (100 MB) and cancels linux/arm64 after
    # 500 MB partial progress in one builder -> preserves both (600 MB total).
    await named.write(
        manifest_object(manifest2.job_id, BatchPhase.AGENT),
        manifest2.model_dump_json().encode(),
    )
    mixed_partial_ev = json.dumps(
        {
            "role": "environment",
            "command": ["buildx", "build", "--builder"],
            "platform": "linux/amd64",
            "pulled_refs": [base_ref],
            "pulled_ref_platforms": {base_ref: ["linux/amd64"]},
            "partial_pull_bytes": {base_ref: 500_000_000},
            "partial_pull_bytes_by_platform": {
                base_ref: {"linux/amd64": 50_000_000, "linux/arm64": 500_000_000}
            },
        }
    )
    work_mp = tmp_path / "work_mixed_partial"
    job_dir_mp = work_mp / "runner" / str(manifest2.job_id)
    res_mp = job_dir_mp / "jobs" / str(manifest2.job_id) / "result.json"
    net_mp = tmp_path / "net_mp"
    net_mp.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    net_mp_after = (
        "Inter-| R | T\\n face |b\\n ens4: 900000000 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\\n"
    )
    harbor_mp = tmp_path / "fake-harbor-mp"
    harbor_mp.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir_mp}/jobs/{manifest2.job_id}/t1"\n'
        f"printf '%s\\n' '{mixed_partial_ev}' > "
        f'"{job_dir_mp}/jobs/{manifest2.job_id}/t1/image-build-environment.jsonl"\n'
        f'printf "{net_mp_after}" > "{net_mp}"\n'
        f'printf \'{{"id":"{manifest2.job_id}"}}\' > "{res_mp}"\n'
        "exit 0\n"
    )
    harbor_mp.chmod(0o755)
    await run_phase(
        job_id=manifest2.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work_mp,
        secret=None,
        harbor_bin=str(harbor_mp),
        poll_seconds=0.05,
        stage=partial(stage_images, docker=str(fake_docker)),
        usage=_Sampled(),
        net_dev=net_mp,
        measure_registry_pull=measure_by_plat,
    )
    # Only completed amd64 partial (50 MB) is dropped; arm64 partial (500 MB) +
    # completed amd64 (100 MB) sum to 600 MB in us-west1.
    assert _source_build_pull_evidence(job_dir_mp, [base_ref]) == [
        ({"linux/amd64": {base_ref}}, {(base_ref, "linux/arm64"): 500_000_000})
    ]
    usage_mp = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest2.job_id, BatchPhase.AGENT))
    )
    assert usage_mp.registry_pull_bytes_by_region == {
        "us-east1": 0,
        "us-west1": 600_000_000,
    }
    assert usage_mp.registry_pull_bytes == 600_000_000

    # 8. Builder pulling west then east with shared blob passes observed order
    # and per-ref transferred_blobs so west claims the shared layer (not east).
    west_s = "us-west1-docker.pkg.dev/p/ge-source-mirror/west@sha256:" + "c" * 64
    east_s = "us-east1-docker.pkg.dev/p/ge-source-mirror/east@sha256:" + "d" * 64
    shared_b = "sha256:" + "5" * 64
    east_b = "sha256:" + "6" * 64
    shared_task = tmp_path / "shared-blob-task"
    (shared_task / "environment").mkdir(parents=True)
    (shared_task / "task.toml").write_text(
        '[metadata.ge]\nimage_policy = "on_demand"\n\n'
        '[metadata.ge.build_network]\nmode = "none"\n\n'
        f'[metadata.ge.source_images]\n"west:1" = "{west_s}"\n'
        f'"east:1" = "{east_s}"\n'
    )
    (shared_task / "environment" / "Dockerfile").write_text(
        "FROM west:1 AS w\nFROM east:1\nCOPY --from=w /x /x\n"
    )
    stored_shared = await task_cas.put_dir_layered(shared_task)
    manifest_shared = manifest.model_copy(
        update={
            "task_archive_digests": [stored_shared.digest],
            "harbor_job_config": {
                **manifest.harbor_job_config,
                "tasks": [{"path": f"cas:{stored_shared.digest}"}],
            },
            "images": {
                sidecar_local_name(): sidecar,
                "west:1": west_s,
                "east:1": east_s,
            },
        }
    )
    await named.write(
        manifest_object(manifest_shared.job_id, BatchPhase.AGENT),
        manifest_shared.model_dump_json().encode(),
    )
    shared_ev = json.dumps(
        {
            "role": "environment",
            "command": ["buildx", "build", "--builder"],
            "platform": "linux/amd64",
            "pulled_refs": [west_s, east_s],
            "pulled_targets": [[west_s, "linux/amd64"], [east_s, "linux/amd64"]],
            "pulled_ref_blobs": {
                west_s: {"linux/amd64": [shared_b]},
                east_s: {"linux/amd64": [east_b]},
            },
        }
    )
    work_sh = tmp_path / "work_shared_blob"
    job_dir_sh = work_sh / "runner" / str(manifest_shared.job_id)
    res_sh = job_dir_sh / "jobs" / str(manifest_shared.job_id) / "result.json"
    net_sh = tmp_path / "net_sh"
    net_sh.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    net_sh_after = (
        "Inter-| R | T\\n face |b\\n ens4: 700000000 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\\n"
    )
    harbor_sh = tmp_path / "fake-harbor-sh"
    harbor_sh.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir_sh}/jobs/{manifest_shared.job_id}/t1"\n'
        f"printf '%s\\n' '{shared_ev}' > "
        f'"{job_dir_sh}/jobs/{manifest_shared.job_id}/t1/image-build-environment.jsonl"\n'
        f'printf "{net_sh_after}" > "{net_sh}"\n'
        f'printf \'{{"id":"{manifest_shared.job_id}"}}\' > "{res_sh}"\n'
        "exit 0\n"
    )
    harbor_sh.chmod(0o755)
    seen_targets: list[list[tuple[str, str]]] = []
    seen_blobs: list[dict[tuple[str, str], set[str]]] = []

    async def measure_shared(
        refs, _cached, *, targets=None, transferred_blobs=None, **_kw
    ) -> dict[str, int]:
        seen_targets.append(list(targets or []))
        seen_blobs.append({k: set(v) for k, v in (transferred_blobs or {}).items()})
        return {"us-west1": 510_000_000, "us-east1": 10_000_000}

    await run_phase(
        job_id=manifest_shared.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work_sh,
        secret=None,
        harbor_bin=str(harbor_sh),
        poll_seconds=0.05,
        stage=partial(stage_images, docker=str(fake_docker)),
        usage=_Sampled(),
        net_dev=net_sh,
        measure_registry_pull=measure_shared,
    )
    assert seen_targets == [[(west_s, "linux/amd64"), (east_s, "linux/amd64")]]
    assert seen_blobs == [
        {(west_s, "linux/amd64"): {shared_b}, (east_s, "linux/amd64"): {east_b}}
    ]
    usage_sh = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest_shared.job_id, BatchPhase.AGENT))
    )
    assert usage_sh.registry_pull_bytes_by_region == {
        "us-east1": 10_000_000,
        "us-west1": 510_000_000,
    }

    # 9. One builder pulling both amd64 and arm64 of the SAME index is sent as ONE
    # `targets=` call so shared blobs deduplicate once (120 MB, never 220 MB).
    await named.write(
        manifest_object(manifest2.job_id, BatchPhase.AGENT),
        manifest2.model_dump_json().encode(),
    )
    multi_calls: list[list[tuple[str, str]]] = []
    multi_blobs: list[dict[tuple[str, str], set[str]]] = []
    shared_l = "sha256:" + "7" * 64
    amd_l = "sha256:" + "8" * 64
    arm_l = "sha256:" + "9" * 64
    multi_ev = json.dumps(
        {
            "role": "environment",
            "command": ["buildx", "build", "--builder"],
            "platform": "linux/amd64",
            "pulled_refs": [base_ref],
            "pulled_targets": [[base_ref, "linux/amd64"], [base_ref, "linux/arm64"]],
            "pulled_ref_blobs": {
                base_ref: {
                    "linux/amd64": [shared_l, amd_l],
                    "linux/arm64": [arm_l],
                }
            },
        }
    )
    work_multi = tmp_path / "work_multi_one_call"
    job_dir_multi = work_multi / "runner" / str(manifest2.job_id)
    res_multi = job_dir_multi / "jobs" / str(manifest2.job_id) / "result.json"
    net_multi = tmp_path / "net_multi"
    net_multi.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    net_multi_after = (
        "Inter-| R | T\\n face |b\\n ens4: 500000000 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\\n"
    )
    harbor_multi = tmp_path / "fake-harbor-multi"
    harbor_multi.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir_multi}/jobs/{manifest2.job_id}/t1"\n'
        f"printf '%s\\n' '{multi_ev}' > "
        f'"{job_dir_multi}/jobs/{manifest2.job_id}/t1/image-build-environment.jsonl"\n'
        f'printf "{net_multi_after}" > "{net_multi}"\n'
        f'printf \'{{"id":"{manifest2.job_id}"}}\' > "{res_multi}"\n'
        "exit 0\n"
    )
    harbor_multi.chmod(0o755)

    async def measure_one_builder(
        _refs, _cached, *, targets=None, transferred_blobs=None, **_kw
    ) -> dict[str, int]:
        multi_calls.append(list(targets or []))
        multi_blobs.append({k: set(v) for k, v in (transferred_blobs or {}).items()})
        return {"us-west1": 120_000_000}

    await run_phase(
        job_id=manifest2.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work_multi,
        secret=None,
        harbor_bin=str(harbor_multi),
        poll_seconds=0.05,
        stage=partial(stage_images, docker=str(fake_docker)),
        usage=_Sampled(),
        net_dev=net_multi,
        measure_registry_pull=measure_one_builder,
    )
    assert multi_calls == [[(base_ref, "linux/amd64"), (base_ref, "linux/arm64")]]
    assert multi_blobs == [
        {
            (base_ref, "linux/amd64"): {shared_l, amd_l},
            (base_ref, "linux/arm64"): {arm_l},
        }
    ]
    usage_multi = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest2.job_id, BatchPhase.AGENT))
    )
    assert usage_multi.registry_pull_bytes_by_region == {
        "us-east1": 0,
        "us-west1": 120_000_000,
    }

    # Two independent builders each pulling both platforms -> two calls (240 MB).
    work_two_multi = tmp_path / "work_two_multi_builders"
    job_dir_tm = work_two_multi / "runner" / str(manifest2.job_id)
    res_tm = job_dir_tm / "jobs" / str(manifest2.job_id) / "result.json"
    net_tm = tmp_path / "net_tm"
    net_tm.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    harbor_tm = tmp_path / "fake-harbor-tm"
    harbor_tm.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir_tm}/jobs/{manifest2.job_id}/t1" '
        f'"{job_dir_tm}/jobs/{manifest2.job_id}/t2"\n'
        f"printf '%s\\n' '{multi_ev}' > "
        f'"{job_dir_tm}/jobs/{manifest2.job_id}/t1/image-build-environment.jsonl"\n'
        f"printf '%s\\n' '{multi_ev}' > "
        f'"{job_dir_tm}/jobs/{manifest2.job_id}/t2/image-build-environment.jsonl"\n'
        f'printf "{net_multi_after}" > "{net_tm}"\n'
        f'printf \'{{"id":"{manifest2.job_id}"}}\' > "{res_tm}"\n'
        "exit 0\n"
    )
    harbor_tm.chmod(0o755)
    multi_calls.clear()
    await run_phase(
        job_id=manifest2.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work_two_multi,
        secret=None,
        harbor_bin=str(harbor_tm),
        poll_seconds=0.05,
        stage=partial(stage_images, docker=str(fake_docker)),
        usage=_Sampled(),
        net_dev=net_tm,
        measure_registry_pull=measure_one_builder,
    )
    assert len(multi_calls) == 2
    usage_tm = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest2.job_id, BatchPhase.AGENT))
    )
    assert usage_tm.registry_pull_bytes_by_region == {
        "us-east1": 0,
        "us-west1": 240_000_000,
    }

    # 10. Partial blob shared with a completed manifest in the same builder is
    # reconciled via `seen_blobs_out` so only the non-shared 10 MB partial adds.
    reconcile_partial_ev = json.dumps(
        {
            "role": "environment",
            "command": ["buildx", "build", "--builder"],
            "platform": "linux/amd64",
            "pulled_refs": [base_ref],
            "pulled_targets": [[base_ref, "linux/amd64"]],
            "partial_pull_blobs_by_platform": {
                part_ref: {
                    "linux/amd64": {
                        shared_l: 100_000_000,
                        arm_l: 10_000_000,
                    }
                }
            },
        }
    )
    work_rp = tmp_path / "work_reconcile_partial"
    job_dir_rp = work_rp / "runner" / str(manifest2.job_id)
    res_rp = job_dir_rp / "jobs" / str(manifest2.job_id) / "result.json"
    net_rp = tmp_path / "net_rp"
    net_rp.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    harbor_rp = tmp_path / "fake-harbor-rp"
    harbor_rp.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir_rp}/jobs/{manifest2.job_id}/t1"\n'
        f"printf '%s\\n' '{reconcile_partial_ev}' > "
        f'"{job_dir_rp}/jobs/{manifest2.job_id}/t1/image-build-environment.jsonl"\n'
        f'printf "{net_multi_after}" > "{net_rp}"\n'
        f'printf \'{{"id":"{manifest2.job_id}"}}\' > "{res_rp}"\n'
        "exit 0\n"
    )
    harbor_rp.chmod(0o755)

    async def measure_with_seen(
        _refs, _cached, *, seen_blobs_out: set[str] | None = None, **_kw
    ) -> dict[str, int]:
        if seen_blobs_out is not None:
            seen_blobs_out.add(shared_l)
        return {"us-west1": 100_000_000}

    await run_phase(
        job_id=manifest2.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work_rp,
        secret=None,
        harbor_bin=str(harbor_rp),
        poll_seconds=0.05,
        stage=partial(stage_images, docker=str(fake_docker)),
        usage=_Sampled(),
        net_dev=net_rp,
        measure_registry_pull=measure_with_seen,
    )
    usage_rp = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest2.job_id, BatchPhase.AGENT))
    )
    assert usage_rp.registry_pull_bytes_by_region == {
        "us-east1": 0,
        "us-west1": 100_000_000,
        "europe-west1": 10_000_000,
    }
    assert usage_rp.registry_pull_bytes == 110_000_000

    # 11. Credential-conditioned Compose image (`${OPENAI_API_KEY:+<digest>}`)
    # resolves using runtime `SecretPayload` (in-memory only, never persisted)
    # and is pre-pulled & metered.
    from ge_core.gcp_batch.manifest import SecretPayload
    from ge_core.models.credential import CredentialMaterial

    cred_ref = "us-west1-docker.pkg.dev/pub/repo/judge-cond@sha256:" + "e" * 64
    cred_task = tmp_path / "cred-cond-task"
    (cred_task / "environment").mkdir(parents=True)
    (cred_task / "task.toml").write_text("[environment]\n")
    (cred_task / "environment" / "docker-compose.yaml").write_text(
        f"services:\n  judge:\n    image: ${{OPENAI_API_KEY:+{cred_ref}}}\n"
    )
    stored_cred = await task_cas.put_dir_layered(cred_task)
    manifest_cred = manifest.model_copy(
        update={
            "task_archive_digests": [stored_cred.digest],
            "harbor_job_config": {
                **manifest.harbor_job_config,
                "tasks": [{"path": f"cas:{stored_cred.digest}"}],
            },
            "images": {},
            "extra_env": {},
        }
    )
    await named.write(
        manifest_object(manifest_cred.job_id, BatchPhase.AGENT),
        manifest_cred.model_dump_json().encode(),
    )
    cred_prepulled: list[str] = []

    def spy_cred_prepull(ref: str, _dev: Path, **_kw) -> tuple[bool, int]:
        cred_prepulled.append(ref)
        return (True, 85_000_000)

    cred_secret = SecretPayload(
        judge_credential=CredentialMaterial(
            env={"OPENAI_API_KEY": "sk-test-never-persisted"}
        )
    )
    await run_phase(
        job_id=manifest_cred.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=tmp_path / "work_cred_cond",
        secret=cred_secret,
        harbor_bin=str(harbor),
        poll_seconds=0.05,
        stage=lambda _images: None,
        usage=_Sampled(),
        net_dev=net_dev,
        prepull_ar_image=spy_cred_prepull,
    )
    assert cred_prepulled == [cred_ref]
    raw_usage = (
        await named.read(usage_object(manifest_cred.job_id, BatchPhase.AGENT))
    ).decode()
    assert "sk-test-never-persisted" not in raw_usage
    usage_cred = PhaseUsage.model_validate_json(raw_usage)
    assert usage_cred.registry_pull_bytes_by_region == {"us-west1": 85_000_000}
    assert usage_cred.registry_pull_bytes == 85_000_000

    # 12. Even if a runtime-only AR image was NOT pre-pulled, post-Harbor
    # `local_repo_digests` diff catches and measures it (excluding `runner_image`).
    runtime_ar_ref = "us-west1-docker.pkg.dev/pub/repo/runtime-only@sha256:" + "f" * 64
    runner_ref = "us-east1-docker.pkg.dev/p/ge/runner@sha256:" + "0" * 64
    empty_task = tmp_path / "runtime-diff-task"
    (empty_task / "environment").mkdir(parents=True)
    (empty_task / "task.toml").write_text("[environment]\n")
    stored_empty = await task_cas.put_dir_layered(empty_task)
    manifest_diff = manifest.model_copy(
        update={
            "task_archive_digests": [stored_empty.digest],
            "harbor_job_config": {
                **manifest.harbor_job_config,
                "tasks": [{"path": f"cas:{stored_empty.digest}"}],
            },
            "images": {},
            "extra_env": {},
        }
    )
    await named.write(
        manifest_object(manifest_diff.job_id, BatchPhase.AGENT),
        manifest_diff.model_dump_json().encode(),
    )
    diff_snaps = [frozenset(), frozenset({runtime_ar_ref, runner_ref})]
    diff_measured: list[list[tuple[str, str]]] = []

    async def measure_runtime_diff(
        _refs, _cached, *, targets=None, **_kw
    ) -> dict[str, int]:
        diff_measured.append(list(targets or []))
        return {"us-west1": 64_000_000}

    net_diff = tmp_path / "net_diff"
    net_diff.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    work_diff = tmp_path / "work_runtime_diff"
    job_dir_diff = work_diff / "runner" / str(manifest_diff.job_id)
    res_diff = job_dir_diff / "jobs" / str(manifest_diff.job_id) / "result.json"
    harbor_diff = tmp_path / "fake-harbor-diff"
    harbor_diff.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir_diff}/jobs/{manifest_diff.job_id}"\n'
        f'printf "{net_multi_after}" > "{net_diff}"\n'
        f'printf \'{{"id":"{manifest_diff.job_id}"}}\' > "{res_diff}"\n'
        "exit 0\n"
    )
    harbor_diff.chmod(0o755)
    await run_phase(
        job_id=manifest_diff.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work_diff,
        secret=None,
        runner_image=runner_ref,
        harbor_bin=str(harbor_diff),
        poll_seconds=0.05,
        stage=lambda _images: None,
        usage=_Sampled(),
        net_dev=net_diff,
        prepull_ar_image=lambda _ref, _dev: (True, 0),
        local_repo_digests=lambda: diff_snaps.pop(0),
        measure_registry_pull=measure_runtime_diff,
    )
    assert diff_measured == [[(runtime_ar_ref, "linux/amd64")]]
    usage_diff = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest_diff.job_id, BatchPhase.AGENT))
    )
    assert usage_diff.registry_pull_bytes_by_region == {"us-west1": 64_000_000}
    assert usage_diff.registry_pull_bytes == 64_000_000

    # 13. Source build approving the exact same AR digest as the host-staged
    # sidecar still measures each independent BuildKit builder's pull separately
    # from host Docker's staging pull.
    sidecar_west = "us-west1-docker.pkg.dev/p/ge/sidecar@sha256:" + "3" * 64
    sc_task = tmp_path / "sidecar-equal-dep-task"
    (sc_task / "environment").mkdir(parents=True)
    (sc_task / "task.toml").write_text(
        '[metadata.ge]\nimage_policy = "on_demand"\n\n'
        '[metadata.ge.build_network]\nmode = "none"\n\n'
        f'[metadata.ge.source_images]\n"base:1" = "{sidecar_west}"\n'
    )
    (sc_task / "environment" / "Dockerfile").write_text("FROM base:1\n")
    stored_sc = await task_cas.put_dir_layered(sc_task)
    manifest_sc = manifest.model_copy(
        update={
            "task_archive_digests": [stored_sc.digest],
            "harbor_job_config": {
                **manifest.harbor_job_config,
                "tasks": [{"path": f"cas:{stored_sc.digest}"}],
            },
            "images": {
                sidecar_local_name(): sidecar_west,
                "base:1": sidecar_west,
            },
        }
    )
    await named.write(
        manifest_object(manifest_sc.job_id, BatchPhase.AGENT),
        manifest_sc.model_dump_json().encode(),
    )
    sc_ev = json.dumps(
        {
            "role": "environment",
            "command": ["buildx", "build", "--builder"],
            "platform": "linux/amd64",
            "pulled_refs": [sidecar_west],
            "pulled_targets": [[sidecar_west, "linux/amd64"]],
        }
    )
    work_sc = tmp_path / "work_sidecar_equal"
    job_dir_sc = work_sc / "runner" / str(manifest_sc.job_id)
    res_sc = job_dir_sc / "jobs" / str(manifest_sc.job_id) / "result.json"
    net_sc = tmp_path / "net_sc"
    net_sc.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    net_sc_50 = (
        "Inter-| R | T\\n face |b\\n ens4: 50000000 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\\n"
    )
    net_sc_200 = (
        "Inter-| R | T\\n face |b\\n ens4: 200000000 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\\n"
    )
    docker_sc = tmp_path / "docker_sc"
    docker_sc.write_text(f'#!/bin/sh\nprintf "{net_sc_50}" > "{net_sc}"\nexit 0\n')
    docker_sc.chmod(0o755)
    harbor_sc = tmp_path / "fake-harbor-sc"
    harbor_sc.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir_sc}/jobs/{manifest_sc.job_id}/t1" '
        f'"{job_dir_sc}/jobs/{manifest_sc.job_id}/t2"\n'
        f"printf '%s\\n' '{sc_ev}' > "
        f'"{job_dir_sc}/jobs/{manifest_sc.job_id}/t1/image-build-environment.jsonl"\n'
        f"printf '%s\\n' '{sc_ev}' > "
        f'"{job_dir_sc}/jobs/{manifest_sc.job_id}/t2/image-build-environment.jsonl"\n'
        f'printf "{net_sc_200}" > "{net_sc}"\n'
        f'printf \'{{"id":"{manifest_sc.job_id}"}}\' > "{res_sc}"\n'
        "exit 0\n"
    )
    harbor_sc.chmod(0o755)
    sc_calls: list[list[tuple[str, str]]] = []

    async def measure_sc(_refs, _cached, *, targets=None, **_kw) -> dict[str, int]:
        sc_calls.append(list(targets or []))
        return {"us-west1": 50_000_000}

    await run_phase(
        job_id=manifest_sc.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work_sc,
        secret=None,
        harbor_bin=str(harbor_sc),
        poll_seconds=0.05,
        stage=partial(stage_images, docker=str(docker_sc)),
        usage=_Sampled(),
        net_dev=net_sc,
        measure_registry_pull=measure_sc,
    )
    # Host staged 50 MB + 2 independent BuildKit builders pulled 50 MB each -> 150 MB!
    assert sc_calls == [
        [(sidecar_west, "linux/amd64")],
        [(sidecar_west, "linux/amd64")],
    ]
    usage_sc = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest_sc.job_id, BatchPhase.AGENT))
    )
    assert usage_sc.registry_pull_bytes_by_region == {"us-west1": 150_000_000}
    assert usage_sc.registry_pull_bytes == 150_000_000

    # 14. Cross-platform shared partial blobs across events in one builder
    # deduplicate to one 100 MB copy (not 200 MB).
    from ge_core.gcp_batch.runner import _source_build_pull_plan

    xplat_dir = tmp_path / "xplat-partial-builder"
    xplat_dir.mkdir()
    xblob = "sha256:" + "d" * 64
    (xplat_dir / "image-build-environment.jsonl").write_text(
        json.dumps(
            {
                "partial_pull_blobs_by_platform": {
                    sidecar_west: {
                        "linux/amd64": {xblob: 80_000_000},
                        "linux/arm64": {xblob: 100_000_000},
                    }
                }
            }
        )
        + "\n"
    )
    xplan = _source_build_pull_plan(xplat_dir, {sidecar_west})
    assert len(xplan) == 1
    _comp, _blobs, xpartial, xpblobs = xplan[0]
    assert sum(xpartial.values()) == 100_000_000
    assert xpblobs == {(sidecar_west, "linux/amd64"): {xblob: 100_000_000}}

    # 15. Harbor fallback receives the post-staging/pre-Harbor host Docker cache
    # snapshot so a 500 MB layer already pulled and measured during staging is NOT
    # counted again when Harbor pulls a second AR image reusing that layer.
    staged_base_ref = "us-west1-docker.pkg.dev/p/ge/staged-base@sha256:" + "4" * 64
    harbor_app_ref = "us-west1-docker.pkg.dev/p/ge/harbor-app@sha256:" + "5" * 64
    shared_layer_id = "sha256:shared-500mb-layer"
    app_layer_id = "sha256:app-10mb-layer"
    reuse_task = tmp_path / "reuse-staged-layer-task"
    (reuse_task / "environment").mkdir(parents=True)
    (reuse_task / "task.toml").write_text('version = "1.0"\n')
    stored_reuse = await task_cas.put_dir_layered(reuse_task)
    manifest_reuse = manifest.model_copy(
        update={
            "task_archive_digests": [stored_reuse.digest],
            "harbor_job_config": {
                **manifest.harbor_job_config,
                "tasks": [{"path": f"cas:{stored_reuse.digest}"}],
            },
            "images": {"staged:1": staged_base_ref},
        }
    )
    await named.write(
        manifest_object(manifest_reuse.job_id, BatchPhase.AGENT),
        manifest_reuse.model_dump_json().encode(),
    )
    work_reuse = tmp_path / "work_reuse_cache"
    job_dir_reuse = work_reuse / "runner" / str(manifest_reuse.job_id)
    res_reuse = job_dir_reuse / "jobs" / str(manifest_reuse.job_id) / "result.json"
    net_reuse = tmp_path / "net_reuse"
    net_reuse.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    net_500 = (
        "Inter-| R | T\\n face |b\\n ens4: 500000000 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\\n"
    )
    net_1100 = (
        "Inter-| R | T\\n face |b\\n ens4: 1100000000 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\\n"
    )
    docker_reuse = tmp_path / "docker_reuse"
    docker_reuse.write_text(f'#!/bin/sh\nprintf "{net_500}" > "{net_reuse}"\nexit 0\n')
    docker_reuse.chmod(0o755)
    harbor_reuse = tmp_path / "harbor_reuse"
    harbor_reuse.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir_reuse}/jobs/{manifest_reuse.job_id}"\n'
        f'printf "{net_1100}" > "{net_reuse}"\n'
        f'printf \'{{"id":"{manifest_reuse.job_id}"}}\' > "{res_reuse}"\n'
        "exit 0\n"
    )
    harbor_reuse.chmod(0o755)
    # First snapshot (pre-staging) is cold; second snapshot (pre-Harbor, after
    # staging) contains the 500 MB layer just pulled by stage_images.
    layer_snaps = [frozenset(), frozenset({shared_layer_id})]
    digest_snaps = [
        frozenset({staged_base_ref}),
        frozenset({staged_base_ref, harbor_app_ref}),
    ]
    observed_cached_sets: list[frozenset[str]] = []

    async def measure_reuse(_refs, cached, **_kw) -> dict[str, int]:
        observed_cached_sets.append(frozenset(cached))
        total = 0
        if shared_layer_id not in cached:
            total += 500_000_000
        if app_layer_id not in cached:
            total += 10_000_000
        return {"us-west1": total}

    await run_phase(
        job_id=manifest_reuse.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work_reuse,
        secret=None,
        harbor_bin=str(harbor_reuse),
        poll_seconds=0.05,
        stage=partial(stage_images, docker=str(docker_reuse)),
        usage=_Sampled(),
        net_dev=net_reuse,
        local_layer_diff_ids=lambda: layer_snaps.pop(0),
        local_repo_digests=lambda: digest_snaps.pop(0),
        measure_registry_pull=measure_reuse,
    )
    assert observed_cached_sets == [frozenset({shared_layer_id})]
    usage_reuse = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest_reuse.job_id, BatchPhase.AGENT))
    )
    assert usage_reuse.registry_pull_bytes_by_region == {"us-west1": 510_000_000}
    assert usage_reuse.registry_pull_bytes == 510_000_000

    # 16. Security: Harbor executes ONLY `docker-compose.yaml`; unused sibling
    # `docker-compose.yml` files in `environment/` or `steps/*/tests/` must never
    # be collected or pre-pulled.
    exec_yaml_ref = "us-west1-docker.pkg.dev/p/ge/exec-yaml@sha256:" + "6" * 64
    decoy_yml_ref = "europe-west1-docker.pkg.dev/p/ge/decoy-yml@sha256:" + "7" * 64
    step_yaml_ref = "us-west1-docker.pkg.dev/p/ge/step-yaml@sha256:" + "8" * 64
    step_decoy_ref = "asia-east1-docker.pkg.dev/p/ge/step-decoy@sha256:" + "9" * 64
    sibling_task = tmp_path / "sibling-compose-task"
    (sibling_task / "environment").mkdir(parents=True)
    (sibling_task / "steps" / "grade" / "tests").mkdir(parents=True)
    (sibling_task / "task.toml").write_text(
        'version = "1.0"\n[[steps]]\nname = "grade"\n'
    )
    (sibling_task / "environment" / "docker-compose.yaml").write_text(
        f"services:\n  app:\n    image: {exec_yaml_ref}\n"
    )
    (sibling_task / "environment" / "docker-compose.yml").write_text(
        f"services:\n  decoy:\n    image: {decoy_yml_ref}\n"
    )
    (sibling_task / "steps" / "grade" / "tests" / "docker-compose.yaml").write_text(
        f"services:\n  judge:\n    image: {step_yaml_ref}\n"
    )
    (sibling_task / "steps" / "grade" / "tests" / "docker-compose.yml").write_text(
        f"services:\n  decoy_judge:\n    image: {step_decoy_ref}\n"
    )
    assert _task_direct_ar_refs(sibling_task) == {exec_yaml_ref, step_yaml_ref}

    # 17. Class-49 redesign + cross-group blob dedup: when a failed direct
    # pre-pull transfers 500 MB (`l_cached_500`, cached in `pre_harbor_diff_ids`)
    # and Harbor completes the remaining 500 MB (`l_rest_500`) while also pulling
    # another image sharing `l_rest_500` + a new 10 MB layer, `host_seen_blobs`
    # deduplicates `l_rest_500` across groups and `prior_rx` subtracts `l_cached_500`
    # once -> records 1,010 MB total (NOT 500 MB and NOT 1,510 MB).
    failed_ref = "us-west1-docker.pkg.dev/p/ge/failed-direct@sha256:" + "a" * 64
    reuse_only_ref = "us-west1-docker.pkg.dev/p/ge/reuse-only@sha256:" + "b" * 64
    l_cached_500 = "sha256:failed-prepull-500mb"
    l_rest_500 = "sha256:harbor-finish-500mb"
    l_extra_10 = "sha256:reuse-only-10mb"
    fp_task = tmp_path / "failed-prepull-cached-task"
    (fp_task / "environment").mkdir(parents=True)
    (fp_task / "task.toml").write_text(
        f'[environment]\ndocker_image = "{failed_ref}"\n'
    )
    stored_fp = await task_cas.put_dir_layered(fp_task)
    manifest_fp = manifest.model_copy(
        update={
            "task_archive_digests": [stored_fp.digest],
            "harbor_job_config": {
                **manifest.harbor_job_config,
                "tasks": [{"path": f"cas:{stored_fp.digest}"}],
            },
            "images": {},
        }
    )
    await named.write(
        manifest_object(manifest_fp.job_id, BatchPhase.AGENT),
        manifest_fp.model_dump_json().encode(),
    )
    work_fp = tmp_path / "work_failed_prepull_cached"
    job_dir_fp = work_fp / "runner" / str(manifest_fp.job_id)
    res_fp = job_dir_fp / "jobs" / str(manifest_fp.job_id) / "result.json"
    net_fp = tmp_path / "net_fp"
    net_fp.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    net_fp_1600 = (
        "Inter-| R | T\\n face |b\\n ens4: 1600000000 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\\n"
    )
    harbor_fp = tmp_path / "harbor_fp"
    harbor_fp.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir_fp}/jobs/{manifest_fp.job_id}"\n'
        f'printf "{net_fp_1600}" > "{net_fp}"\n'
        f'printf \'{{"id":"{manifest_fp.job_id}"}}\' > "{res_fp}"\n'
        "exit 0\n"
    )
    harbor_fp.chmod(0o755)
    # Snap 1 (pre-staging): cold `{}`; Snap 2 (after failed pre-pull): `{l_cached_500}`.
    fp_layer_snaps = [frozenset(), frozenset({l_cached_500})]
    fp_digest_snaps = [frozenset(), frozenset({failed_ref, reuse_only_ref})]
    fp_resolver_calls: list[
        tuple[list[tuple[str, str]], frozenset[str], frozenset[str]]
    ] = []

    async def measure_fp(
        _refs,
        cached,
        *,
        targets=None,
        exclude_blobs=(),
        seen_blobs_out=None,
        **_kw,
    ) -> dict[str, int]:
        tlist = list(targets or [])
        excl = frozenset(exclude_blobs)
        fp_resolver_calls.append((tlist, frozenset(cached), excl))
        seen = set(excl)
        total = 0
        for ref, _plat in tlist:
            layers = (
                ((l_cached_500, 500_000_000), (l_rest_500, 500_000_000))
                if ref == failed_ref
                else ((l_rest_500, 500_000_000), (l_extra_10, 10_000_000))
            )
            for layer_id, size in layers:
                if layer_id in cached or layer_id in seen:
                    continue
                seen.add(layer_id)
                total += size
        if seen_blobs_out is not None:
            seen_blobs_out.update(seen)
        return {"us-west1": total}

    await run_phase(
        job_id=manifest_fp.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work_fp,
        secret=None,
        harbor_bin=str(harbor_fp),
        poll_seconds=0.05,
        stage=lambda _images: None,
        usage=_Sampled(),
        net_dev=net_fp,
        prepull_ar_image=lambda _ref, _dev: (False, 500_000_000),
        local_layer_diff_ids=lambda: fp_layer_snaps.pop(0),
        local_repo_digests=lambda: fp_digest_snaps.pop(0),
        measure_registry_pull=measure_fp,
    )
    assert fp_resolver_calls == [
        ([(failed_ref, "linux/amd64")], frozenset(), frozenset()),
        (
            [(reuse_only_ref, "linux/amd64")],
            frozenset({l_cached_500}),
            frozenset({l_cached_500, l_rest_500}),
        ),
    ]
    usage_fp = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest_fp.job_id, BatchPhase.AGENT))
    )
    # 500 MB failed pre-pull + (1 GB - 500 MB) completion + 10 MB reuse_only = 1,010 MB.
    assert usage_fp.registry_pull_bytes_by_region == {"us-west1": 1_010_000_000}
    assert usage_fp.registry_pull_bytes == 1_010_000_000

    # 18. Security: `_compose_interpolation_env` derives its variables from
    # `LocalHarborRunner.compose_interpolation_env` (Harbor's Docker-client
    # allowlist + reviewed selectors + container limits + `environment`-section
    # task secrets + `SERVICE_CHANNEL_NAMES` judge slice), NEVER ambient
    # `os.environ` such as `GE_RUNNER_IMAGE` or agent-only credentials. So a
    # contributed task with `platform: ${GE_RUNNER_IMAGE:+linux/arm64}` must
    # NOT pre-pull or bill an unused arm64 variant.
    from ge_core.gcp_batch.manifest import SECRET_ENV_NAME, SecretPayload
    from ge_core.gcp_batch.runner import _compose_interpolation_env
    from ge_core.models.credential import CredentialMaterial

    arm_cond_ref = "us-west1-docker.pkg.dev/p/ge/arm-cond@sha256:" + "c" * 64
    monkeypatch.setenv("GE_RUNNER_IMAGE", "us-east1-docker.pkg.dev/p/ge/runner:1")
    monkeypatch.setenv("HOST_API_TOKEN", "super-secret-host-token")
    monkeypatch.setenv(SECRET_ENV_NAME, "projects/p/secrets/s/versions/1")
    interp_env = _compose_interpolation_env(
        manifest_fp.model_copy(
            update={"extra_env": {"REWARDKIT_JUDGE": "gpt-5.4-mini"}}
        ),
        SecretPayload(
            litellm_key="sk-litellm-secret",
            credential=CredentialMaterial(env={"ANTHROPIC_API_KEY": "sk-agent-only"}),
            judge_credential=CredentialMaterial(
                env={"OPENAI_API_KEY": "sk-judge-secret", "UNLISTED_JUDGE": "nope"}
            ),
            task_secrets={"UNDECLARED_SECRET": "must-not-leak"},
        ),
        container_cpus=4,
        container_memory_mib=8192,
        base_env={
            "PATH": "/usr/bin",
            "DOCKER_HOST": "unix:///var/run/docker.sock",
            "GE_RUNNER_IMAGE": "us-east1-docker.pkg.dev/p/ge/runner:1",
            "HOST_API_TOKEN": "super-secret-host-token",
            SECRET_ENV_NAME: "projects/p/secrets/s/versions/1",
        },
    )
    assert "GE_RUNNER_IMAGE" not in interp_env
    assert "HOST_API_TOKEN" not in interp_env
    assert SECRET_ENV_NAME not in interp_env
    assert "ANTHROPIC_API_KEY" not in interp_env
    assert "UNDECLARED_SECRET" not in interp_env
    assert "UNLISTED_JUDGE" not in interp_env
    assert interp_env["DOCKER_HOST"] == "unix:///var/run/docker.sock"
    assert interp_env["GE_HARBOR_EGRESS_KERNEL_SUPPORT"] == "assumed"
    assert interp_env["GE_BATCH_CONTAINER_CPUS"] == "4"
    assert interp_env["GE_BATCH_CONTAINER_MEMORY_MB"] == "8192"
    assert interp_env["REWARDKIT_JUDGE"] == "gpt-5.4-mini"
    assert interp_env["OPENAI_API_KEY"] == "1"

    arm_task = tmp_path / "arm-env-cond-task"
    (arm_task / "environment").mkdir(parents=True)
    (arm_task / "task.toml").write_text('version = "1.0"\n')
    (arm_task / "environment" / "docker-compose.yaml").write_text(
        "services:\n"
        "  worker:\n"
        f"    image: {arm_cond_ref}\n"
        "    platform: ${GE_RUNNER_IMAGE:+linux/arm64}\n"
        "    pull_policy: always\n"
    )
    stored_arm = await task_cas.put_dir_layered(arm_task)
    manifest_arm = manifest.model_copy(
        update={
            "task_archive_digests": [stored_arm.digest],
            "harbor_job_config": {
                **manifest.harbor_job_config,
                "tasks": [{"path": f"cas:{stored_arm.digest}"}],
            },
            "images": {},
        }
    )
    await named.write(
        manifest_object(manifest_arm.job_id, BatchPhase.AGENT),
        manifest_arm.model_dump_json().encode(),
    )
    work_arm = tmp_path / "work_arm_cond"
    job_dir_arm = work_arm / "runner" / str(manifest_arm.job_id)
    res_arm = job_dir_arm / "jobs" / str(manifest_arm.job_id) / "result.json"
    net_arm = tmp_path / "net_arm"
    net_arm.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    harbor_arm = tmp_path / "harbor_arm"
    harbor_arm.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir_arm}/jobs/{manifest_arm.job_id}"\n'
        f'printf \'{{"id":"{manifest_arm.job_id}"}}\' > "{res_arm}"\n'
        "exit 0\n"
    )
    harbor_arm.chmod(0o755)
    prepulled_arm: list[tuple[str, str | None]] = []

    def prepull_arm(
        ref: str, _dev: Path, *, platform: str | None = None
    ) -> tuple[bool, int]:
        prepulled_arm.append((ref, platform))
        return True, 250_000_000 if platform == "linux/arm64" else 10_000_000

    await run_phase(
        job_id=manifest_arm.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work_arm,
        secret=None,
        harbor_bin=str(harbor_arm),
        poll_seconds=0.05,
        stage=lambda _images: None,
        usage=_Sampled(),
        net_dev=net_arm,
        prepull_ar_image=prepull_arm,
    )
    assert prepulled_arm == [(arm_cond_ref, None)]
    usage_arm = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest_arm.job_id, BatchPhase.AGENT))
    )
    assert usage_arm.registry_pull_bytes_by_region == {"us-west1": 10_000_000}
    assert usage_arm.registry_pull_bytes == 10_000_000

    # 19. Frozen image aliases (`manifest.images`: upstream -> mirror) rewrite
    # direct AR targets before pre-pull selection so upstream is never pulled
    # (default platform is already staged via mirror; alternate platform pulls
    # the mirror, not upstream), AND deeply nested Compose `${UNSET:-...}` (15
    # levels > old 8-pass cap) resolves without truncation while env values
    # containing `${...}` are never re-interpolated.
    from ge_core.adapters.local_runner import LocalHarborRunner
    from ge_core.gcp_batch.runner import _resolve_compose_image_interpolation

    assert (
        _resolve_compose_image_interpolation(
            "${FOO:-fallback}", {"FOO": "${BAR}", "BAR": "injected"}
        )
        == "${BAR}"
    )
    upstream_west = "us-west1-docker.pkg.dev/pub/repo/upstream@sha256:" + "d" * 64
    mirror_east = "us-east1-docker.pkg.dev/p/ge/mirror@sha256:" + "e" * 64
    nested_plat = "linux/arm64"
    for depth_idx in range(15):
        nested_plat = f"${{UNSET_DEPTH_{depth_idx}:-{nested_plat}}}"
    alias_task = tmp_path / "frozen-alias-and-deep-interp"
    (alias_task / "environment").mkdir(parents=True)
    (alias_task / "task.toml").write_text(
        f'[environment]\ndocker_image = "{upstream_west}"\n'
    )
    (alias_task / "environment" / "docker-compose.yaml").write_text(
        "services:\n"
        "  worker:\n"
        f"    image: {upstream_west}\n"
        f"    platform: {nested_plat}\n"
        "    pull_policy: always\n"
    )
    stored_alias = await task_cas.put_dir_layered(alias_task)
    manifest_alias = manifest.model_copy(
        update={
            "task_archive_digests": [stored_alias.digest],
            "harbor_job_config": {
                **manifest.harbor_job_config,
                "tasks": [{"path": f"cas:{stored_alias.digest}"}],
            },
            "images": {upstream_west: mirror_east},
        }
    )
    await named.write(
        manifest_object(manifest_alias.job_id, BatchPhase.AGENT),
        manifest_alias.model_dump_json().encode(),
    )
    work_alias = tmp_path / "work_alias_deep"
    job_dir_alias = work_alias / "runner" / str(manifest_alias.job_id)
    res_alias = job_dir_alias / "jobs" / str(manifest_alias.job_id) / "result.json"
    net_alias = tmp_path / "net_alias"
    net_alias.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    harbor_alias = tmp_path / "harbor_alias"
    harbor_alias.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir_alias}/jobs/{manifest_alias.job_id}"\n'
        f'printf \'{{"id":"{manifest_alias.job_id}"}}\' > "{res_alias}"\n'
        "exit 0\n"
    )
    harbor_alias.chmod(0o755)
    prepulled_alias: list[tuple[str, str | None]] = []

    def prepull_alias(
        ref: str, _dev: Path, *, platform: str | None = None
    ) -> tuple[bool, int]:
        prepulled_alias.append((ref, platform))
        return True, 180_000_000

    monkeypatch.setattr(LocalHarborRunner, "_stage_frozen_images", lambda _s, _sp: None)
    await run_phase(
        job_id=manifest_alias.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work_alias,
        secret=None,
        harbor_bin=str(harbor_alias),
        poll_seconds=0.05,
        stage=lambda _images: None,
        usage=_Sampled(),
        net_dev=net_alias,
        prepull_ar_image=prepull_alias,
    )
    # Default-platform upstream_west is skipped (mirror_east already staged);
    # 15-deep nested platform resolves to linux/arm64 and pre-pulls mirror_east
    # (NEVER upstream_west).
    assert prepulled_alias == [(mirror_east, "linux/arm64")]
    usage_alias = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest_alias.job_id, BatchPhase.AGENT))
    )
    assert usage_alias.registry_pull_bytes_by_region == {"us-east1": 180_000_000}
    assert usage_alias.registry_pull_bytes == 180_000_000

    # 20. Security: source-build phases (`approvals` non-empty) still pre-pull
    # and meter Compose `volumes: [{type: image, source: <ar_digest>}]` mounts
    # (and measure host-pulled AR digests via post-Harbor `local_repo_digests`
    # diff when `prepull_ar_image=None`) alongside BuildKit builder pulls.
    vol_mount_west = "us-west1-docker.pkg.dev/pub/repo/vol-mount@sha256:" + "f" * 64
    src_base_east = "us-east1-docker.pkg.dev/p/ge/src-base@sha256:" + "1" * 64
    sb_vol_task = tmp_path / "source-build-image-volume"
    (sb_vol_task / "environment").mkdir(parents=True)
    (sb_vol_task / "task.toml").write_text(
        '[metadata.ge]\nimage_policy = "on_demand"\n\n'
        '[metadata.ge.build_network]\nmode = "none"\n\n'
        f'[metadata.ge.source_images]\n"base:1" = "{src_base_east}"\n'
    )
    (sb_vol_task / "environment" / "Dockerfile").write_text("FROM base:1\n")
    (sb_vol_task / "environment" / "docker-compose.yaml").write_text(
        "services:\n"
        "  main:\n"
        "    build:\n"
        "      context: .\n"
        "    volumes:\n"
        "      - type: image\n"
        f"        source: {vol_mount_west}\n"
        "        target: /data\n"
    )
    stored_sb_vol = await task_cas.put_dir_layered(sb_vol_task)
    manifest_sb_vol = manifest.model_copy(
        update={
            "task_archive_digests": [stored_sb_vol.digest],
            "harbor_job_config": {
                **manifest.harbor_job_config,
                "tasks": [{"path": f"cas:{stored_sb_vol.digest}"}],
            },
            "images": {
                sidecar_local_name(): src_base_east,
                "base:1": src_base_east,
            },
        }
    )
    await named.write(
        manifest_object(manifest_sb_vol.job_id, BatchPhase.AGENT),
        manifest_sb_vol.model_dump_json().encode(),
    )
    sb_vol_ev = json.dumps(
        {
            "role": "environment",
            "command": ["buildx", "build", "--builder"],
            "platform": "linux/amd64",
            "pulled_refs": [src_base_east],
            "pulled_targets": [[src_base_east, "linux/amd64"]],
        }
    )
    work_sb_vol = tmp_path / "work_sb_vol"
    job_dir_sb_vol = work_sb_vol / "runner" / str(manifest_sb_vol.job_id)
    res_sb_vol = job_dir_sb_vol / "jobs" / str(manifest_sb_vol.job_id) / "result.json"
    net_sb_vol = tmp_path / "net_sb_vol"
    net_sb_vol.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    net_sb_400 = (
        "Inter-| R | T\\n face |b\\n ens4: 400000000 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\\n"
    )
    harbor_sb_vol = tmp_path / "harbor_sb_vol"
    harbor_sb_vol.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir_sb_vol}/jobs/{manifest_sb_vol.job_id}/t1"\n'
        f"printf '%s\\n' '{sb_vol_ev}' > "
        f'"{job_dir_sb_vol}/jobs/{manifest_sb_vol.job_id}/t1/image-build-environment.jsonl"\n'
        f'printf "{net_sb_400}" > "{net_sb_vol}"\n'
        f'printf \'{{"id":"{manifest_sb_vol.job_id}"}}\' > "{res_sb_vol}"\n'
        "exit 0\n"
    )
    harbor_sb_vol.chmod(0o755)
    sb_prepulled: list[tuple[str, str | None]] = []

    def prepull_sb_vol(
        ref: str, _dev: Path, *, platform: str | None = None
    ) -> tuple[bool, int]:
        sb_prepulled.append((ref, platform))
        return True, 120_000_000

    async def measure_sb_vol(_refs, _cached, *, targets=None, **_kw) -> dict[str, int]:
        out: dict[str, int] = {}
        for ref, _plat in targets or []:
            if ref == src_base_east:
                out["us-east1"] = out.get("us-east1", 0) + 40_000_000
            elif ref == vol_mount_west:
                out["us-west1"] = out.get("us-west1", 0) + 120_000_000
        return out

    await run_phase(
        job_id=manifest_sb_vol.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work_sb_vol,
        secret=None,
        harbor_bin=str(harbor_sb_vol),
        poll_seconds=0.05,
        stage=lambda _images: None,
        usage=_Sampled(),
        net_dev=net_sb_vol,
        prepull_ar_image=prepull_sb_vol,
        measure_registry_pull=measure_sb_vol,
    )
    assert sb_prepulled == [(vol_mount_west, None)]
    usage_sb_vol = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest_sb_vol.job_id, BatchPhase.AGENT))
    )
    assert usage_sb_vol.registry_pull_bytes_by_region == {
        "us-east1": 80_000_000,
        "us-west1": 120_000_000,
    }

    # Same source-build task with `prepull_ar_image=None` still meters the
    # host-pulled `vol_mount_west` via post-Harbor `local_repo_digests` diff!
    work_sb_fb = tmp_path / "work_sb_vol_fb"
    job_dir_sb_fb = work_sb_fb / "runner" / str(manifest_sb_vol.job_id)
    res_sb_fb = job_dir_sb_fb / "jobs" / str(manifest_sb_vol.job_id) / "result.json"
    net_sb_fb = tmp_path / "net_sb_fb"
    net_sb_fb.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    harbor_sb_fb = tmp_path / "harbor_sb_fb"
    harbor_sb_fb.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir_sb_fb}/jobs/{manifest_sb_vol.job_id}/t1"\n'
        f"printf '%s\\n' '{sb_vol_ev}' > "
        f'"{job_dir_sb_fb}/jobs/{manifest_sb_vol.job_id}/t1/image-build-environment.jsonl"\n'
        f'printf "{net_sb_400}" > "{net_sb_fb}"\n'
        f'printf \'{{"id":"{manifest_sb_vol.job_id}"}}\' > "{res_sb_fb}"\n'
        "exit 0\n"
    )
    harbor_sb_fb.chmod(0o755)
    sb_digest_snaps = [
        frozenset({src_base_east}),
        frozenset({src_base_east, vol_mount_west}),
    ]
    await run_phase(
        job_id=manifest_sb_vol.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work_sb_fb,
        secret=None,
        harbor_bin=str(harbor_sb_fb),
        poll_seconds=0.05,
        stage=lambda _images: None,
        usage=_Sampled(),
        net_dev=net_sb_fb,
        local_repo_digests=lambda: sb_digest_snaps.pop(0),
        measure_registry_pull=measure_sb_vol,
    )
    usage_sb_fb = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest_sb_vol.job_id, BatchPhase.AGENT))
    )
    assert usage_sb_fb.registry_pull_bytes_by_region == {
        "us-east1": 80_000_000,
        "us-west1": 120_000_000,
    }

    # 21. On-demand source task with BOTH a builder-managed image-only AR
    # Compose service (`image: <svc_ar>`) and a Compose image volume mount
    # (`volumes: [{type: image, source: <vol_ar>}]`) pre-pulls ONLY `<vol_ar>`
    # on host Docker (never duplicating `<svc_ar>` that BuildKit owns).
    builder_svc_west = "us-west1-docker.pkg.dev/pub/repo/builder-svc@sha256:" + "2" * 64
    sb_both_task = tmp_path / "source-build-svc-and-vol"
    (sb_both_task / "environment").mkdir(parents=True)
    (sb_both_task / "task.toml").write_text(
        '[metadata.ge]\nimage_policy = "on_demand"\n\n'
        '[metadata.ge.build_network]\nmode = "none"\n\n'
        f'[metadata.ge.source_images]\n"base:1" = "{src_base_east}"\n'
        f'"{builder_svc_west}" = "{builder_svc_west}"\n'
    )
    (sb_both_task / "environment" / "Dockerfile").write_text("FROM base:1\n")
    (sb_both_task / "environment" / "docker-compose.yaml").write_text(
        "services:\n"
        "  main:\n"
        "    build:\n"
        "      context: .\n"
        "    volumes:\n"
        "      - type: image\n"
        f"        source: {vol_mount_west}\n"
        "        target: /data\n"
        "  helper:\n"
        f"    image: {builder_svc_west}\n"
    )
    stored_sb_both = await task_cas.put_dir_layered(sb_both_task)
    manifest_sb_both = manifest.model_copy(
        update={
            "task_archive_digests": [stored_sb_both.digest],
            "harbor_job_config": {
                **manifest.harbor_job_config,
                "tasks": [{"path": f"cas:{stored_sb_both.digest}"}],
            },
            "images": {
                sidecar_local_name(): src_base_east,
                "base:1": src_base_east,
                builder_svc_west: builder_svc_west,
            },
        }
    )
    await named.write(
        manifest_object(manifest_sb_both.job_id, BatchPhase.AGENT),
        manifest_sb_both.model_dump_json().encode(),
    )
    work_sb_both = tmp_path / "work_sb_both"
    job_dir_sb_both = work_sb_both / "runner" / str(manifest_sb_both.job_id)
    res_sb_both = (
        job_dir_sb_both / "jobs" / str(manifest_sb_both.job_id) / "result.json"
    )
    net_sb_both = tmp_path / "net_sb_both"
    net_sb_both.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    harbor_sb_both = tmp_path / "harbor_sb_both"
    harbor_sb_both.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir_sb_both}/jobs/{manifest_sb_both.job_id}"\n'
        f'printf \'{{"id":"{manifest_sb_both.job_id}"}}\' > "{res_sb_both}"\n'
        "exit 0\n"
    )
    harbor_sb_both.chmod(0o755)
    both_prepulled: list[tuple[str, str | None]] = []

    def prepull_both(
        ref: str, _dev: Path, *, platform: str | None = None
    ) -> tuple[bool, int]:
        both_prepulled.append((ref, platform))
        return True, 50_000_000

    await run_phase(
        job_id=manifest_sb_both.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work_sb_both,
        secret=None,
        harbor_bin=str(harbor_sb_both),
        poll_seconds=0.05,
        stage=lambda _images: None,
        usage=_Sampled(),
        net_dev=net_sb_both,
        prepull_ar_image=prepull_both,
    )
    assert both_prepulled == [(vol_mount_west, None)]

    # 22. `_local_docker_repo_digests` returns `(repo@sha256:..., platform)` pairs
    # from `docker image inspect` (canonicalizing `linux/arm64/v8` -> `linux/arm64`),
    # and when both amd64 & arm64 pre-pulls fail but Harbor completes ONLY amd64,
    # fallback bills ONLY amd64 (100 MB, NOT 1,000 MB).
    from ge_core.gcp_batch.runner import _local_docker_repo_digests

    multi_idx_ref = "us-west1-docker.pkg.dev/pub/repo/multi-idx@sha256:" + "3" * 64
    fake_docker_digests = tmp_path / "docker_digests"
    fake_docker_digests.write_text(
        "#!/bin/sh\n"
        'if [ "$2" = "ls" ]; then printf "sha256:img1\\nsha256:img2\\n"; exit 0; fi\n'
        'if [ "$2" = "inspect" ]; then '
        f'printf "linux/amd64\\t{multi_idx_ref}\\n'
        f'linux/arm64/v8\\t{vol_mount_west}\\n"; exit 0; fi\n'
        "exit 1\n"
    )
    fake_docker_digests.chmod(0o755)
    assert _local_docker_repo_digests(docker=str(fake_docker_digests)) == frozenset(
        {(multi_idx_ref, "linux/amd64"), (vol_mount_west, "linux/arm64")}
    )

    dual_plat_task = tmp_path / "dual-plat-failed-task"
    (dual_plat_task / "environment").mkdir(parents=True)
    (dual_plat_task / "task.toml").write_text('version = "1.0"\n')
    (dual_plat_task / "environment" / "docker-compose.yaml").write_text(
        "services:\n"
        "  svc_amd:\n"
        f"    image: {multi_idx_ref}\n"
        "    platform: linux/amd64\n"
        "  svc_arm:\n"
        f"    image: {multi_idx_ref}\n"
        "    platform: linux/arm64\n"
    )
    stored_dual = await task_cas.put_dir_layered(dual_plat_task)
    manifest_dual = manifest.model_copy(
        update={
            "task_archive_digests": [stored_dual.digest],
            "harbor_job_config": {
                **manifest.harbor_job_config,
                "tasks": [{"path": f"cas:{stored_dual.digest}"}],
            },
            "images": {},
        }
    )
    await named.write(
        manifest_object(manifest_dual.job_id, BatchPhase.AGENT),
        manifest_dual.model_dump_json().encode(),
    )
    work_dual = tmp_path / "work_dual_plat_fail"
    job_dir_dual = work_dual / "runner" / str(manifest_dual.job_id)
    res_dual = job_dir_dual / "jobs" / str(manifest_dual.job_id) / "result.json"
    net_dual = tmp_path / "net_dual"
    net_dual.write_text(
        "Inter-| R | T\n face |b\n ens4: 0 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n"
    )
    net_dual_1500 = (
        "Inter-| R | T\\n face |b\\n ens4: 1500000000 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\\n"
    )
    harbor_dual = tmp_path / "harbor_dual"
    harbor_dual.write_text(
        "#!/bin/sh\n"
        f'mkdir -p "{job_dir_dual}/jobs/{manifest_dual.job_id}"\n'
        f'printf "{net_dual_1500}" > "{net_dual}"\n'
        f'printf \'{{"id":"{manifest_dual.job_id}"}}\' > "{res_dual}"\n'
        "exit 0\n"
    )
    harbor_dual.chmod(0o755)
    dual_snaps = [frozenset(), frozenset({(multi_idx_ref, "linux/amd64")})]
    dual_measured: list[list[tuple[str, str]]] = []

    async def measure_dual(_refs, _cached, *, targets=None, **_kw) -> dict[str, int]:
        tlist = list(targets or [])
        dual_measured.append(tlist)
        total = 0
        for _ref, plat in tlist:
            total += 100_000_000 if plat == "linux/amd64" else 900_000_000
        return {"us-west1": total}

    await run_phase(
        job_id=manifest_dual.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=_stores(task_cas, trees),
        work=work_dual,
        secret=None,
        harbor_bin=str(harbor_dual),
        poll_seconds=0.05,
        stage=lambda _images: None,
        usage=_Sampled(),
        net_dev=net_dual,
        prepull_ar_image=lambda _ref, _dev, platform=None: (False, 0),
        local_repo_digests=lambda: dual_snaps.pop(0),
        measure_registry_pull=measure_dual,
    )
    assert dual_measured == [[(multi_idx_ref, "linux/amd64")]]
    usage_dual = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest_dual.job_id, BatchPhase.AGENT))
    )
    assert usage_dual.registry_pull_bytes_by_region == {"us-west1": 100_000_000}
    assert usage_dual.registry_pull_bytes == 100_000_000

    # 23. Security: honor Compose `pull_policy` (`never`/`build`, including
    # interpolated `${POLICY:-never}`) and skip profiled services (`profiles: [...]`)
    # so unused/never-pulled AR images are never pre-pulled.
    active_ref = "us-west1-docker.pkg.dev/pub/repo/active@sha256:" + "4" * 64
    never_ref = "europe-west1-docker.pkg.dev/pub/repo/never@sha256:" + "5" * 64
    build_pol_ref = "asia-east1-docker.pkg.dev/pub/repo/buildpol@sha256:" + "6" * 64
    prof_ref = "europe-west1-docker.pkg.dev/pub/repo/profiled@sha256:" + "7" * 64
    prof_vol_ref = "asia-east1-docker.pkg.dev/pub/repo/profvol@sha256:" + "8" * 64
    policy_task = tmp_path / "pull-policy-and-profiles"
    (policy_task / "environment").mkdir(parents=True)
    (policy_task / "task.toml").write_text('version = "1.0"\n')
    (policy_task / "environment" / "docker-compose.yaml").write_text(
        "services:\n"
        "  active:\n"
        f"    image: {active_ref}\n"
        "    pull_policy: always\n"
        "  never_svc:\n"
        f"    image: {never_ref}\n"
        "    pull_policy: ${UNSET_POLICY:-never}\n"
        "  build_svc:\n"
        f"    image: {build_pol_ref}\n"
        "    pull_policy: build\n"
        "  debug_svc:\n"
        f"    image: {prof_ref}\n"
        "    profiles: [debug]\n"
        "    volumes:\n"
        "      - type: image\n"
        f"        source: {prof_vol_ref}\n"
        "        target: /dbg\n"
    )
    assert _task_direct_ar_refs(policy_task) == {active_ref}

    # 24. Non-AR blob suppliers (e.g. Docker Hub / ghcr.io) in `_source_build_pull_plan`
    # stay in `blobs_by_target` so `RegistryImageResolver` attributes a 100 MB layer
    # shared with an AR pull to the non-AR supplier (billing only the 10 MB unique AR
    # layer, not 110 MB) and excludes non-AR completed blobs from AR partial pulls.
    import httpx

    from ge_core.gcp_batch.registry import RegistryImageResolver
    from ge_core.gcp_batch.runner import _source_build_pull_plan

    non_ar_ref = "ghcr.io/org/base@sha256:" + "1" * 64
    ar_shared_ref = "us-west1-docker.pkg.dev/p/ge/app@sha256:" + "2" * 64
    shared_100 = "sha256:" + "3" * 64
    unique_10 = "sha256:" + "4" * 64
    non_ar_dir = tmp_path / "non-ar-supplier-builder"
    non_ar_dir.mkdir()
    (non_ar_dir / "image-build-environment.jsonl").write_text(
        json.dumps(
            {
                "command": ["buildx", "build"],
                "platform": "linux/amd64",
                "pulled_targets": [
                    [non_ar_ref, "linux/amd64"],
                    [ar_shared_ref, "linux/amd64"],
                ],
                "pulled_ref_blobs": {
                    non_ar_ref: {"linux/amd64": [shared_100]},
                    ar_shared_ref: {"linux/amd64": [unique_10]},
                },
                "partial_pull_blobs_by_platform": {
                    ar_shared_ref: {"linux/arm64": {shared_100: 100_000_000}},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    plans_non_ar = _source_build_pull_plan(non_ar_dir, {non_ar_ref, ar_shared_ref})
    assert len(plans_non_ar) == 1
    ordered_na, blobs_na, partial_na, partial_blobs_na = plans_non_ar[0]
    assert ordered_na == [(ar_shared_ref, "linux/amd64")]
    assert blobs_na == {
        (non_ar_ref, "linux/amd64"): {shared_100},
        (ar_shared_ref, "linux/amd64"): {unique_10},
    }
    # Non-AR completed blob also excluded from AR partial pull reconciliation.
    assert partial_na == {}
    assert partial_blobs_na == {}

    def non_ar_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/manifests/{ar_shared_ref.split('@', 1)[1]}"):
            return httpx.Response(
                200,
                json={
                    "layers": [
                        {"digest": shared_100, "size": 100_000_000},
                        {"digest": unique_10, "size": 10_000_000},
                    ]
                },
            )
        return httpx.Response(404)

    async def _tok() -> str:
        return "tok"

    non_ar_resolver = RegistryImageResolver(
        token=_tok,
        http=httpx.AsyncClient(transport=httpx.MockTransport(non_ar_handler)),
    )
    assert await non_ar_resolver.compressed_layer_bytes_by_region(
        targets=ordered_na,
        transferred_blobs=blobs_na,
    ) == {"us-west1": 10_000_000}

    # 25. Security: `_lock_ar_refs` and `_source_build_pull_plan` read ONLY
    # host-owned regular files directly under `<job_dir>/jobs/<job_id>/<trial>/`,
    # ignoring forged nested files inside agent-writable subdirectories (`agent/`,
    # `verifier/`), symlinks escaping the root, and files owned by another uid.
    import os

    from ge_core.gcp_batch.runner import _lock_ar_refs, _read_host_owned_evidence_text

    sec_job_id = uuid4()
    sec_job_dir = tmp_path / "sec-evidence-job"
    sec_trial_dir = sec_job_dir / "jobs" / str(sec_job_id) / "t1"
    (sec_trial_dir / "agent").mkdir(parents=True)
    forged_ref = "asia-east1-docker.pkg.dev/p/ge/forged@sha256:" + "f" * 64
    real_ref = "us-west1-docker.pkg.dev/p/ge/real@sha256:" + "e" * 64
    (sec_trial_dir / "agent" / "lock.json").write_text(
        json.dumps({"environment": {"image": forged_ref}}), encoding="utf-8"
    )
    (sec_trial_dir / "agent" / "image-build-environment.jsonl").write_text(
        json.dumps({"pulled_targets": [[forged_ref, "linux/amd64"]]}) + "\n",
        encoding="utf-8",
    )
    outside_lock = tmp_path / "outside-lock.json"
    outside_lock.write_text(
        json.dumps({"environment": {"image": forged_ref}}), encoding="utf-8"
    )
    sec_trial_symlink = sec_job_dir / "jobs" / str(sec_job_id) / "t2"
    sec_trial_symlink.mkdir(parents=True)
    (sec_trial_symlink / "lock.json").symlink_to(outside_lock)
    outside_trial = tmp_path / "outside-trial"
    outside_trial.mkdir()
    (outside_trial / "lock.json").write_text(
        json.dumps({"environment": {"image": forged_ref}}), encoding="utf-8"
    )
    (sec_job_dir / "jobs" / str(sec_job_id) / "t3-link").symlink_to(outside_trial)
    assert _lock_ar_refs(sec_job_dir, job_id=sec_job_id) == set()
    assert (
        _source_build_pull_plan(sec_job_dir, {forged_ref, real_ref}, job_id=sec_job_id)
        == []
    )

    # Genuine host-owned trial-root files ARE read; mismatched st_uid is refused.
    real_lock = sec_trial_dir / "lock.json"
    real_lock.write_text(
        json.dumps({"environment": {"image": real_ref}}), encoding="utf-8"
    )
    real_build = sec_trial_dir / "image-build-environment.jsonl"
    real_build.write_text(
        json.dumps({"pulled_targets": [[real_ref, "linux/amd64"]]}) + "\n",
        encoding="utf-8",
    )
    assert _lock_ar_refs(sec_job_dir, job_id=sec_job_id) == {real_ref}
    sec_plans = _source_build_pull_plan(
        sec_job_dir, {forged_ref, real_ref}, job_id=sec_job_id
    )
    assert len(sec_plans) == 1 and sec_plans[0][0] == [(real_ref, "linux/amd64")]

    real_fstat = os.fstat

    def _foreign_uid_fstat(fd: int):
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

    monkeypatch.setattr(os, "fstat", _foreign_uid_fstat)
    assert _read_host_owned_evidence_text(real_lock, root=sec_job_dir) is None
    assert _lock_ar_refs(sec_job_dir, job_id=sec_job_id) == set()
    monkeypatch.setattr(os, "fstat", real_fstat)
