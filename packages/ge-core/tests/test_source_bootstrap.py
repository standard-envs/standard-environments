import json
from pathlib import Path

import pytest
import test_gcp_batch_runner_script as fixtures
from pydantic import ValidationError

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.gcp_batch.egress import sidecar_local_name
from ge_core.gcp_batch.manifest import (
    TASK_PATH_SCHEME,
    BatchPhase,
    SecretPayload,
    manifest_object,
)
from ge_core.gcp_batch.runner import PhaseSetupError, run_phase
from ge_core.ports.runner import RunStatus


@pytest.mark.parametrize("phase", [BatchPhase.AGENT, BatchPhase.GRADER])
@pytest.mark.parametrize("sidecar", [None, "registry.example/egress:latest"])
async def test_source_manifest_requires_pinned_bootstrap_before_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: BatchPhase, sidecar
):
    original = fixtures._task_bundle

    def source_bundle(path):
        root = original(path)
        with (root / "task.toml").open("a") as stream:
            stream.write(
                '\n[metadata.ge]\nimage_policy="on_demand"\n'
                "[metadata.ge.source_images]\n"
                '[metadata.ge.build_network]\nmode="none"\n'
            )
        (root / "environment/Dockerfile").write_text("FROM scratch\n")
        return root

    monkeypatch.setattr(fixtures, "_task_bundle", source_bundle)
    named, trees, task_cas, manifest = await fixtures._stage(tmp_path, phase=phase)
    manifest = manifest.model_copy(
        update={"images": {} if sidecar is None else {sidecar_local_name(): sidecar}}
    )
    await named.write(
        manifest_object(manifest.job_id, phase), manifest.model_dump_json().encode()
    )
    staged = []
    error_type = PhaseSetupError if sidecar is None else ValidationError
    message = "trusted egress" if sidecar is None else "registry digest ref"
    with pytest.raises(error_type, match=message):
        await run_phase(
            job_id=manifest.job_id,
            phase=phase,
            named=named,
            task_cas_for=fixtures._stores(task_cas, trees),
            work=tmp_path / "work",
            secret=None,
            stage=staged.append,
        )
    assert staged == []


@pytest.mark.parametrize("mixed", [False, True])
async def test_source_images_never_use_host_daemon_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mixed: bool
):
    original = fixtures._task_bundle
    base = "source.example/base@sha256:" + "a" * 64
    sidecar = "registry.example/egress@sha256:" + "e" * 64

    def source_bundle(path):
        root = original(path)
        with (root / "task.toml").open("a") as stream:
            stream.write(
                '\n[metadata.ge]\nimage_policy="on_demand"\n'
                f'[metadata.ge.source_images]\n"base:1"="{base}"\n'
                '[metadata.ge.build_network]\nmode="allowlist"\n'
                'allowed_hosts=["source.example"]\n'
            )
        (root / "environment/Dockerfile").write_text("FROM base:1\n")
        return root

    monkeypatch.setattr(fixtures, "_task_bundle", source_bundle)
    named, trees, task_cas, manifest = await fixtures._stage(
        tmp_path, phase=BatchPhase.AGENT
    )
    manifest = manifest.model_copy(
        update={"images": {"base:1": base, sidecar_local_name(): sidecar}}
    )
    if mixed:
        shared = tmp_path / "shared"
        shared.mkdir()
        stored = await task_cas.put_dir_layered(original(shared))
        manifest.task_archive_digests.append(stored.digest)
        manifest.harbor_job_config["tasks"].append(
            {"path": TASK_PATH_SCHEME + stored.digest}
        )
    await named.write(
        manifest_object(manifest.job_id, manifest.phase),
        manifest.model_dump_json().encode(),
    )
    staged = []
    inspected = []

    def collect(_directory, references):
        inspected.extend(references)
        return {}

    options = dict(
        job_id=manifest.job_id,
        phase=manifest.phase,
        named=named,
        task_cas_for=fixtures._stores(task_cas, trees),
        work=tmp_path / "work",
        secret=SecretPayload(),
        harbor_bin=str(fixtures._fake_harbor(tmp_path)),
        poll_seconds=0.01,
        stage=staged.append,
        collect_image_digests=collect,
        source_build_gcp_registry_host="registry.example",
    )
    if mixed:
        with pytest.raises(PhaseSetupError, match="separate phase manifests"):
            await run_phase(**options)
        assert staged == []
    else:
        done = await run_phase(**options)
        assert done.status is RunStatus.SUCCEEDED
        assert staged == [{sidecar_local_name(): sidecar}]
        assert inspected == [sidecar_local_name()]
        restored = tmp_path / "receipt"
        await trees.materialise_dir(done.output_digest, restored)
        result = json.loads(
            (restored / "jobs" / str(manifest.job_id) / "result.json").read_text()
        )
        assert result["config"]["environment"]["kwargs"][
            "source_build_registry_hosts"
        ] == ["registry.example"]

        assert (
            result["config"]["environment"]["kwargs"]["source_build_gcp_registry_host"]
            == "registry.example"
        )
        assert result["config"]["environment"]["kwargs"]["source_build_owns_daemon"]


@pytest.mark.parametrize("phase", [BatchPhase.AGENT, BatchPhase.GRADER])
@pytest.mark.parametrize("gcp_host", ["registry.example", None])
async def test_source_auth_uses_configured_gcp_registry_with_public_bootstrap(
    tmp_path, monkeypatch, phase, gcp_host
):
    from test_source_token_phase import setup

    from ge_core.gcp_batch.manifest import PhaseManifest
    from ge_core.harbor.image_build import TaskImageBuilder
    from ge_core.harbor.image_sources import inspect_image_sources

    options, staged = await setup(tmp_path, monkeypatch, phase=phase)
    name = manifest_object(options["job_id"], phase)
    manifest = PhaseManifest.model_validate_json(await options["named"].read(name))
    public_sidecar = "public.example/egress@sha256:" + "e" * 64
    manifest.images[sidecar_local_name()] = public_sidecar
    await options["named"].write(name, manifest.model_dump_json().encode())
    done = await run_phase(**options, source_build_gcp_registry_host=gcp_host)
    assert done.status is RunStatus.SUCCEEDED
    assert staged == [{sidecar_local_name(): public_sidecar}]
    restored = tmp_path / "receipt"
    await LocalFileStorage(tmp_path / "tree-cas").materialise_dir(
        done.output_digest, restored
    )
    config = json.loads(
        (restored / "jobs" / str(options["job_id"]) / "result.json").read_text()
    )["config"]
    kwargs = config["environment"]["kwargs"]
    expected_host = gcp_host or "public.example"
    assert kwargs["source_build_registry_hosts"] == [expected_host]
    builder = TaskImageBuilder(
        inspect_image_sources(Path(config["tasks"][0]["path"])),
        "environment",
        tmp_path / "evidence.jsonl",
        state=tmp_path / "builder",
        registry_images=kwargs["source_build_images"],
        registry_hosts=tuple(kwargs["source_build_registry_hosts"]),
        gcp_registry_host=kwargs["source_build_gcp_registry_host"],
    )
    assert builder.gcp_registry_host == gcp_host
    await builder.close()
