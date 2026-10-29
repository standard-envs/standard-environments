"""Submit-time refusals for the gcpbatch lane (ticket 121)."""

from __future__ import annotations

import shutil
import tomllib
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.services.regrade import config_regrade_reasons
from ge_api.testing import view_of

FRONTIER_SWE_FLASH_FS = Path(__file__).parent / "data/frontier-swe-v2-flash-fs"

BASE = """schema_version = "1.4"
[task]
name = "t"
version = "1.0.0"
description = "d"
authors = []
keywords = []
[metadata]
"""


@pytest.mark.parametrize("provider", ["gcpbatch", "docker"])
@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("feature", ["profiles", "additional_contexts"])
async def test_legacy_compose_profile_refused_before_image_mapping_or_publish(
    monkeypatch, tmp_path: Path, provider: str, group: bool, feature: str
) -> None:
    """Stored tasks predating Compose admission cannot trigger publication."""
    import ge_core.bundle as core_bundle
    from ge_api.schemas import SandboxSelection
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_run_group_sandboxes, resolve_sandbox
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.config import Settings

    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text(
        BASE + '[environment]\ndocker_image = "legacy-env:1"\n'
    )
    invalid = (
        "    profiles: [optional]\n"
        if feature == "profiles"
        else "    build: {context: ., additional_contexts: {extra: 'docker-image://other:1'}}\n"
    )
    (root / "environment" / "docker-compose.yaml").write_text(
        "services:\n  main:\n    image: legacy-env:1\n" + invalid
    )
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    task = SimpleNamespace(task_id=None, org="legacy", archive_digest=digest)
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    binding = AsyncMock(return_value=({}, ["legacy-env:1"], set()))
    mapping = AsyncMock(return_value=({}, ["legacy-env:1"]))
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_bindings", binding)
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", mapping)
    publisher = AsyncMock(return_value=("workflow", "run"))
    discovery = []
    original_build_files = core_bundle.declared_build_files
    original_parse = core_bundle.parse_compose

    def record_parse(*args, **kwargs):
        """Record bounded parsing before recipe discovery."""
        result = original_parse(*args, **kwargs)
        discovery.append("bounded")
        return result

    def record_recipe_read(*args, **kwargs):
        """Verify recipe discovery follows bounded parsing."""
        discovery.append("recipe")
        assert discovery[-2] == "bounded"
        return original_build_files(*args, **kwargs)

    monkeypatch.setattr(core_bundle, "parse_compose", record_parse)
    monkeypatch.setattr(core_bundle, "declared_build_files", record_recipe_read)
    selection = SandboxSelection(provider=provider)
    kwargs = dict(
        settings=Settings(),
        session=AsyncMock(),
        storage=storage,
        image_publisher=publisher,
    )
    tasks = [task]
    if group:
        valid = tmp_path / "valid"
        (valid / "environment").mkdir(parents=True)
        (valid / "task.toml").write_text(
            BASE + '[environment]\ndocker_image = "another-legacy-env:1"\n'
        )
        valid_digest = (await storage.put_dir_layered(valid)).digest
        tasks.insert(
            0, SimpleNamespace(task_id=None, org="valid", archive_digest=valid_digest)
        )

    reason = "profiles" if feature == "profiles" else "build on service.*may set only"
    with pytest.raises(JobSubmissionRefused, match=reason):
        if group:
            await resolve_run_group_sandboxes(selection, tasks=tasks, **kwargs)
        else:
            await resolve_sandbox(selection, task=task, **kwargs)
    binding.assert_not_awaited()
    mapping.assert_not_awaited()
    publisher.assert_not_awaited()
    assert discovery


@pytest.mark.parametrize("provider", ["gcpbatch", "docker"])
@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize(
    "recipe", ["environment/Dockerfile", "environment/side/custom.recipe"]
)
async def test_oversized_admission_recipe_is_a_submission_refusal(
    monkeypatch, tmp_path: Path, provider: str, group: bool, recipe: str
) -> None:
    """An actual over-cap task file is refused by both lanes before it is read."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_run_group_sandboxes, resolve_sandbox
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.config import Settings
    from ge_core.storage_stream import SMALL_OBJECT_BYTES

    root = tmp_path / "bundle"
    (root / "environment" / "side").mkdir(parents=True)
    (root / "task.toml").write_text(BASE + "[environment]\n")
    if recipe.endswith("custom.recipe"):
        (root / "environment" / "docker-compose.yaml").write_text(
            "services:\n  side:\n"
            "    build: {context: ./side, dockerfile: custom.recipe}\n"
        )
    (root / recipe).write_bytes(b"FROM base:1\n" + b"#" * SMALL_OBJECT_BYTES)
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    task = SimpleNamespace(task_id=None, org="fixture", archive_digest=digest)
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_kw: []
    )
    selection = SandboxSelection(provider=provider)
    session = AsyncMock()
    with pytest.raises(JobSubmissionRefused, match=recipe + ".*2097152"):
        if group:
            await resolve_run_group_sandboxes(
                selection,
                settings=Settings(),
                tasks=[task],
                session=session,
                storage=storage,
            )
        else:
            await resolve_sandbox(
                selection,
                settings=Settings(),
                task=task,
                session=session,
                storage=storage,
            )


def test_separate_verifier_without_steps_is_accepted() -> None:
    toml = BASE + '[verifier]\nenvironment_mode = "separate"\n'
    assert config_regrade_reasons(tomllib.loads(toml)) == []


def test_shared_verifier_and_steps_are_named() -> None:
    toml = BASE + '[[steps]]\nname = "a"\n'
    reasons = config_regrade_reasons(tomllib.loads(toml))
    assert any("[[steps]]" in r for r in reasons)
    assert any("shared mode" in r for r in reasons)


def test_prebuilt_image_is_a_mapping_concern_not_a_regrade_refusal() -> None:
    toml = BASE + (
        '[environment]\ndocker_image = "apex-agents-env:0.2.0"\n'
        '[verifier]\nenvironment_mode = "separate"\n'
    )
    assert config_regrade_reasons(tomllib.loads(toml)) == []


def test_local_image_references_collects_docker_image_and_from_lines(tmp_path) -> None:
    from ge_api.services.sandbox import local_image_references

    (tmp_path / "tests").mkdir()
    (tmp_path / "task.toml").write_text(
        BASE + '[environment]\ndocker_image = "ge-minimal:0.1.0"\n'
    )
    (tmp_path / "tests" / "Dockerfile").write_text(
        "FROM ge-verifier:0.4.0\nCOPY . /tests\n"
        "FROM --platform=linux/amd64 us-east1-docker.pkg.dev/p/ge/x@sha256:"
        + "a" * 64
        + "\n"
    )
    assert local_image_references(tmp_path) == [
        "ge-minimal:0.1.0",
        "ge-verifier:0.4.0",
    ]


def test_a_python_import_in_a_dockerfile_heredoc_is_not_an_image(tmp_path) -> None:
    """A heredoc's `from pkg import name` line once read as `FROM pkg`, so the task
    named an image `megatron.core` that no registry holds and could not be submitted."""
    from ge_api.services.sandbox import local_image_references

    (tmp_path / "environment").mkdir()
    (tmp_path / "task.toml").write_text(BASE + "[environment]\n")
    (tmp_path / "environment" / "Dockerfile").write_text(
        "FROM python:3.12-slim AS base\n"
        "RUN python - <<'PY'\n"
        "from megatron.core import parallel_state\n"
        "from __future__ import annotations\n"
        "PY\n"
        "FROM base\n"
    )

    assert local_image_references(tmp_path) == ["python:3.12-slim"]


def test_dockerfile_froms_are_read_by_instruction(tmp_path) -> None:
    """A heredoc's SQL `FROM users;` is no image; a continued FROM still is one; a
    Dockerfile that will not parse is still read line by line."""
    from ge_api.services.sandbox import local_image_references

    (tmp_path / "environment").mkdir()
    (tmp_path / "task.toml").write_text(BASE + "[environment]\n")
    dockerfile = tmp_path / "environment" / "Dockerfile"
    dockerfile.write_text(
        "FROM ubuntu:24.04 \\\n  AS base\n"
        "RUN psql <<'SQL'\nSELECT *\nFROM users;\nSQL\n"
    )
    assert local_image_references(tmp_path) == ["ubuntu:24.04"]

    dockerfile.write_text("FROM alpine:3.22\nRUN cat <<'EOF'\nunterminated\n")
    assert local_image_references(tmp_path) == ["alpine:3.22"]
    # An unclosed quote in a heredoc opener makes shlex raise ValueError.
    dockerfile.write_text("FROM alpine:3.22\nRUN cat <<'EOF\n")
    assert local_image_references(tmp_path) == ["alpine:3.22"]
    # The fallback is the old line scan: a continued FROM is still read.
    dockerfile.write_text("FROM ubuntu:24.04 \\\n  AS b\nRUN cat <<'EOF\n")
    assert local_image_references(tmp_path) == ["ubuntu:24.04"]


def test_a_prebuilt_docker_image_skips_its_roles_dockerfile(tmp_path) -> None:
    """Harbor pulls `docker_image` and never builds that role's Dockerfile."""
    from ge_api.services.sandbox import local_image_references

    for role in ("tests", "environment"):
        (tmp_path / role).mkdir()
        (tmp_path / role / "Dockerfile").write_text(f"FROM {role}-base:1\n")
    (tmp_path / "task.toml").write_text(
        BASE
        + '[environment]\ndocker_image = "ge-minimal:0.1.0"\n'
        + '[verifier.environment]\ndocker_image = "ge-verifier-prebuilt:0.4.0"\n'
    )
    assert local_image_references(tmp_path) == [
        "ge-minimal:0.1.0",
        "ge-verifier-prebuilt:0.4.0",
    ]


def test_frontier_swe_pinned_images_need_no_mapping(tmp_path) -> None:
    """FrontierSWE v2 pins both images; its `FROM ubuntu:24.04` is never built."""
    from ge_api.services.sandbox import local_image_references

    root = shutil.copytree(FRONTIER_SWE_FLASH_FS, tmp_path / "flash-fs")
    assert local_image_references(root) == []


async def test_gcpbatch_admits_a_frontier_swe_task_without_mapping_its_from_lines(
    monkeypatch, tmp_path: Path
) -> None:
    """Every FROM would be unmapped, so admission passes only if none is required."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_sandbox
    from ge_core.config import Settings

    root = shutil.copytree(FRONTIER_SWE_FLASH_FS, tmp_path / "flash-fs")

    @asynccontextmanager
    async def materialised(_storage, _digest):
        """Serve the fixture as the stored bundle."""
        yield root

    async def unmapped(_session, references):
        """No image has a registry row."""
        return {}, list(references)

    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", unmapped)
    task = SimpleNamespace(
        task_id=None, archive_digest="sha256:archive", org="frontier-swe-v2"
    )

    environment, kwargs = await resolve_sandbox(
        SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
        settings=Settings(),
        storage=object(),
        task=task,
        session=AsyncMock(scalars=AsyncMock(return_value=[])),
    )
    assert environment == "gcpbatch"
    assert "images" not in kwargs


def test_local_image_references_includes_compose_service_images(tmp_path) -> None:
    from ge_api.services.sandbox import local_image_references

    (tmp_path / "environment").mkdir()
    (tmp_path / "task.toml").write_text(
        BASE + '[environment]\ndocker_image = "hil-bench-env:0.1.0"\n'
    )
    (tmp_path / "environment" / "docker-compose.yaml").write_text(
        "services:\n"
        "  main:\n    build: .\n"
        "  sql-tools:\n    image: hil-bench-sql-tools:0.1.0\n"
        "  business-info:\n    image: hil-bench-business-info:0.1.0\n"
        "  templated:\n    image: ${LOCAL_IMAGE}\n"
    )
    assert local_image_references(tmp_path) == [
        "hil-bench-env:0.1.0",
        "hil-bench-sql-tools:0.1.0",
        "hil-bench-business-info:0.1.0",
    ]


def test_malformed_compose_yields_no_images(tmp_path) -> None:
    from ge_api.services.sandbox import local_image_references

    (tmp_path / "environment").mkdir()
    (tmp_path / "task.toml").write_text(
        BASE + '[environment]\ndocker_image = "ge-minimal:0.1.0"\n'
    )
    (tmp_path / "environment" / "docker-compose.yml").write_text("services: [\n")
    assert local_image_references(tmp_path) == ["ge-minimal:0.1.0"]


async def test_registry_image_map_reads_only_registry_digest_rows(session) -> None:
    from ge_api.db.tables.catalog import EnvironmentImage
    from ge_api.services.sandbox import registry_image_map
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    session.add(
        EnvironmentImage(
            reference="ge-minimal:0.1.0",
            repository="us-east1-docker.pkg.dev/p/ge/ge-minimal",
            tag="0.1.0",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest="sha256:" + "b" * 64,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    session.add(
        EnvironmentImage(
            reference="ge-verifier:0.4.0",
            repository="ge-verifier",
            tag="0.4.0",
            registry_host=None,
            resolved_digest="sha256:" + "c" * 64,
            digest_source=ImageDigestSource.LOCAL_IMAGE_ID,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()
    mapping, unmapped = await registry_image_map(
        session, ["ge-minimal:0.1.0", "ge-verifier:0.4.0"]
    )
    assert mapping == {
        "ge-minimal:0.1.0": "us-east1-docker.pkg.dev/p/ge/ge-minimal@sha256:" + "b" * 64
    }
    assert unmapped == ["ge-verifier:0.4.0"]


def test_multi_stage_from_names_are_not_images(tmp_path: Path) -> None:
    from ge_api.services.sandbox import local_image_references

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "Dockerfile").write_text(
        "FROM ace-food-grader:0.1.0 AS base\n"
        "FROM --platform=linux/amd64 BASE\n"
        "FROM scratch\n"
        "COPY . /tests/\n"
    )
    assert local_image_references(tmp_path) == ["ace-food-grader:0.1.0"]


def test_gcpbatch_selection_needs_only_the_provider() -> None:
    from ge_api.schemas import SandboxSelection

    selection = SandboxSelection(provider="gcpbatch")
    assert selection.kwargs() == {}
    explicit = SandboxSelection(provider="gcpbatch", project_id="p", region="r")
    assert explicit.kwargs() == {"project_id": "p", "region": "r"}
    spot = SandboxSelection(
        provider="gcpbatch", machine_type="n2-standard-4", provisioning_model="SPOT"
    )
    assert spot.kwargs() == {
        "machine_type": "n2-standard-4",
        "provisioning_model": "SPOT",
    }


async def test_run_group_resolves_indexed_images_in_one_query(monkeypatch) -> None:
    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.config import Settings

    calls: list[list[str]] = []

    async def mapped(_session, references):
        calls.append(references)
        return (
            {ref: f"registry.example/{ref}@sha256:{'a' * 64}" for ref in references},
            [],
        )

    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", mapped)
    tasks = [
        SimpleNamespace(
            task_id=uuid4(),
            org="example",
            archive_digest=f"sha256:{ordinal}",
            runtime_verifier_environment_mode="separate",
            runtime_has_explicit_steps=False,
            runtime_image_references=[f"image-{ordinal}:latest", "shared:latest"],
        )
        for ordinal in range(2)
    ]

    resolved = await resolve_run_group_sandboxes(
        SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
        settings=Settings(),
        tasks=tasks,
        session=AsyncMock(scalars=AsyncMock(return_value=[])),
    )

    # The registry_image_map query still batches across the whole group in
    # one call; what's deferred (427) is the liveness probe over the result,
    # so every task with mapped refs is held for the worker's claim tick.
    assert calls == [["image-0:latest", "shared:latest", "image-1:latest"]]
    from ge_api.services.sandbox import SandboxPreflightPending

    assert all(isinstance(entry, SandboxPreflightPending) for entry in resolved)
    # 427 Codex: the mapping is frozen on each held task; only liveness waits.
    digest = "@sha256:" + "a" * 64
    assert [entry.environment_kwargs for entry in resolved] == [
        {
            "project_id": "p",
            "region": "r",
            "images": {
                f"image-{n}:latest": f"registry.example/image-{n}:latest{digest}",
                "shared:latest": f"registry.example/shared:latest{digest}",
            },
        }
        for n in range(2)
    ]


async def test_run_group_defers_a_prebuilt_verifier_images_liveness_probe(
    monkeypatch,
) -> None:
    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_api.services.task_runtime import inspect_task_runtime_files
    from ge_core.config import Settings

    runtime = inspect_task_runtime_files(
        BASE
        + '[verifier]\nenvironment_mode = "separate"\n'
        + '[verifier.environment]\ndocker_image = "grader:latest"\n',
        {},
    )

    async def mapped(_session, references):
        assert references == ["grader:latest"]
        return {"grader:latest": "registry.example/grader@sha256:" + "a" * 64}, []

    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", mapped)
    task = SimpleNamespace(
        task_id=uuid4(),
        org="example",
        archive_digest="sha256:archive",
        runtime_verifier_environment_mode=runtime.verifier_environment_mode,
        runtime_has_explicit_steps=runtime.has_explicit_steps,
        runtime_image_references=list(runtime.image_references),
    )

    resolved = await resolve_run_group_sandboxes(
        SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
        settings=Settings(),
        tasks=[task],
        session=AsyncMock(scalars=AsyncMock(return_value=[])),
    )

    from ge_api.services.sandbox import SandboxPreflightPending

    assert isinstance(resolved[0], SandboxPreflightPending)
    assert resolved[0].environment_kwargs["images"]  # frozen at submit (427 Codex)


async def test_run_group_accepts_unindexed_runtime_by_default_without_storage_reads(
    monkeypatch,
) -> None:
    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.config import Settings

    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    task = SimpleNamespace(
        task_id=uuid4(),
        org="example",
        archive_digest="sha256:archive",
        runtime_verifier_environment_mode=None,
        runtime_has_explicit_steps=None,
        runtime_image_references=None,
    )

    resolved = await resolve_run_group_sandboxes(
        SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
        settings=Settings(),
        tasks=[task],
        session=AsyncMock(scalars=AsyncMock(return_value=[])),
    )

    assert resolved == [("gcpbatch", {"project_id": "p", "region": "r"})]


async def test_run_group_can_require_indexed_runtime(monkeypatch) -> None:
    from ge_api.schemas import SandboxSelection
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.config import GcpBatchSettings, Settings

    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    task = SimpleNamespace(
        task_id=uuid4(),
        org="example",
        archive_digest="sha256:archive",
        runtime_verifier_environment_mode=None,
        runtime_has_explicit_steps=None,
        runtime_image_references=None,
    )

    settings = Settings(gcpbatch=GcpBatchSettings(require_task_runtime_metadata=True))
    with pytest.raises(JobSubmissionRefused, match="runtime metadata is not indexed"):
        await resolve_run_group_sandboxes(
            SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
            settings=settings,
            tasks=[task],
            session=AsyncMock(scalars=AsyncMock(return_value=[])),
        )


def _indexed_tasks() -> list[SimpleNamespace]:
    return [
        SimpleNamespace(
            task_id=uuid4(),
            org="example",
            archive_digest="sha256:0",
            runtime_verifier_environment_mode="separate",
            runtime_has_explicit_steps=False,
            runtime_image_references=[],
        )
    ]


def _gateway_settings(**meter):
    from ge_core.config import MeterSettings, Settings

    return Settings(
        meter=MeterSettings(
            litellm_base_url="http://127.0.0.1:4000",
            litellm_runtime_base_url="http://host.docker.internal:4000",
            **meter,
        )
    )


async def test_gcpbatch_gateway_run_is_refused_when_only_docker_can_dial_the_gateway(
    monkeypatch,
) -> None:
    from ge_api.schemas import SandboxSelection
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_run_group_sandboxes

    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    with pytest.raises(JobSubmissionRefused) as refused:
        await resolve_run_group_sandboxes(
            SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
            settings=_gateway_settings(),
            tasks=_indexed_tasks(),
            session=AsyncMock(scalars=AsyncMock(return_value=[])),
            gateway="litellm",
        )
    message = str(refused.value)
    assert "host.docker.internal is not reachable from gcpbatch VMs" in message
    assert "GE_METER__LITELLM_RUNTIME_BASE_URLS" in message


async def test_gcpbatch_gateway_run_is_admitted_with_a_lane_address(
    monkeypatch,
) -> None:
    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_run_group_sandboxes

    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    monkeypatch.setattr(
        "ge_api.services.sandbox.registry_image_map",
        AsyncMock(return_value=({}, [])),
    )
    resolved = await resolve_run_group_sandboxes(
        SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
        settings=_gateway_settings(
            litellm_runtime_base_urls={"gcpbatch": "https://gateway.example.com"}
        ),
        tasks=_indexed_tasks(),
        session=AsyncMock(scalars=AsyncMock(return_value=[])),
        gateway="litellm",
    )
    assert [environment for environment, _kwargs in resolved] == ["gcpbatch"]


async def test_direct_credential_gcpbatch_runs_ignore_the_gateway_address(
    monkeypatch,
) -> None:
    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_run_group_sandboxes

    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    monkeypatch.setattr(
        "ge_api.services.sandbox.registry_image_map",
        AsyncMock(return_value=({}, [])),
    )
    resolved = await resolve_run_group_sandboxes(
        SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
        settings=_gateway_settings(),
        tasks=_indexed_tasks(),
        session=AsyncMock(scalars=AsyncMock(return_value=[])),
        gateway=None,
    )
    assert len(resolved) == 1


async def test_an_unindexed_task_is_indexed_from_its_bundle_at_submit(
    monkeypatch,
    tmp_path,
) -> None:
    """A task with no runtime facts is no longer admitted blind: submit reads its
    bundle, retains the facts, and maps its images like any indexed task (166)."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.config import Settings

    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )

    mapped_refs: list[list[str]] = []

    async def mapped(_session, references):
        mapped_refs.append(list(references))
        return (
            {ref: f"registry.example/{ref}@sha256:{'b' * 64}" for ref in references},
            [],
        )

    (tmp_path / "task.toml").write_text(
        '[environment]\ndocker_image="apex-accounting-env:0.1.0"\n'
        '[verifier]\nenvironment_mode = "separate"\n'
    )
    monkeypatch.setattr("ge_api.services.sandbox.admission_view", view_of(tmp_path))
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", mapped)
    task = SimpleNamespace(
        task_id=uuid4(),
        org="apex-accounting",
        archive_digest="sha256:acct",
        runtime_verifier_environment_mode=None,
        runtime_has_explicit_steps=None,
        runtime_image_references=None,
    )

    resolved = await resolve_run_group_sandboxes(
        SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
        settings=Settings(),
        tasks=[task],
        session=AsyncMock(scalars=AsyncMock(return_value=[])),
        storage=object(),
    )

    assert mapped_refs == [["apex-accounting-env:0.1.0"]]
    from ge_api.services.sandbox import SandboxPreflightPending

    # The image is DB-mapped from the just-indexed bundle facts, but 427
    # defers its liveness probe to the worker rather than resolving it here.
    assert isinstance(resolved[0], SandboxPreflightPending)
    assert resolved[0].environment_kwargs["images"]  # frozen at submit (427 Codex)
    assert task.runtime_image_references == ["apex-accounting-env:0.1.0"]
    assert task.runtime_verifier_environment_mode == "separate"


async def test_demote_stale_moves_a_dead_mapped_ref_to_unmapped() -> None:
    from ge_api.services.sandbox import _demote_stale

    mapping = {"a:1": "reg/a@sha256:1", "b:1": "reg/b@sha256:2"}

    async def liveness(_refs):
        return {"reg/b@sha256:2"}  # b's image was deleted from the registry

    live, stale = await _demote_stale(mapping, liveness)
    assert live == {"a:1": "reg/a@sha256:1"}
    assert stale == ["b:1"]


async def test_demote_stale_is_a_noop_without_a_checker() -> None:
    from ge_api.services.sandbox import _demote_stale

    mapping = {"a:1": "reg/a@sha256:1"}
    live, stale = await _demote_stale(mapping, None)
    assert live == mapping
    assert stale == []


def _one_gcpbatch_task(refs: list[str]) -> SimpleNamespace:
    return SimpleNamespace(
        task_id=uuid4(),
        org="example",
        archive_digest="sha256:0",
        runtime_verifier_environment_mode="separate",
        runtime_has_explicit_steps=False,
        runtime_image_references=refs,
    )


async def _resolve_group_with_liveness(monkeypatch, dead: set[str]):
    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.config import Settings

    async def mapped(_session, references):
        return ({ref: f"reg/{ref}@sha256:{'a' * 64}" for ref in references}, [])

    liveness_calls = 0

    async def liveness(_refs):
        nonlocal liveness_calls
        liveness_calls += 1
        return dead

    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", mapped)
    resolved = await resolve_run_group_sandboxes(
        SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
        settings=Settings(),
        tasks=[_one_gcpbatch_task(["image-0:latest"])],
        session=AsyncMock(scalars=AsyncMock(return_value=[])),
        image_liveness=liveness,
    )
    return resolved, liveness_calls


async def test_run_group_defers_a_mapped_images_liveness_probe_to_the_worker(
    monkeypatch,
) -> None:
    """427: the registry liveness probe (`_SUBMIT_PROBES`, up to 30s/call) is
    the dominant cost of a gcpbatch group submit; a task whose refs are all
    DB-mapped is held for the worker's claim tick instead of this call ever
    invoking `image_liveness` -- whether the image later proves live or dead
    makes no difference to what the submit request does."""
    from ge_api.services.sandbox import SandboxPreflightPending

    for dead in (set(), {f"reg/image-0:latest@sha256:{'a' * 64}"}):
        resolved, liveness_calls = await _resolve_group_with_liveness(monkeypatch, dead)
        assert liveness_calls == 0
        assert len(resolved) == 1
        [entry] = resolved
        assert isinstance(entry, SandboxPreflightPending)
        assert entry.environment_kwargs["images"]  # frozen at submit (427 Codex)


async def test_docker_lane_freezes_the_bundle_platform_image_from_the_registry(
    session, monkeypatch, tmp_path: Path
) -> None:
    """Regression for the Docker Hub fallback: a bare `docker_image` tag resolves
    to its pinned central-registry reference at submit."""
    from ge_api.db.tables.catalog import EnvironmentImage
    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.config import Settings
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    digest = "sha256:20abd174133d1b3cbd3378e594e9e26a51b405670337d53bf55fa03a352144e6"
    session.add(
        EnvironmentImage(
            reference="apex-agents-env:0.2.0",
            repository="us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/apex-agents-env",
            tag="0.2.0",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest=digest,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()
    root = tmp_path / "bundle"
    (root / "environment" / "filesystem").mkdir(parents=True)
    (root / "task.toml").write_text(
        BASE + '[environment]\ndocker_image = "apex-agents-env:0.2.0"\n'
        '[verifier]\nenvironment_mode = "separate"\n'
    )

    @asynccontextmanager
    async def materialised(_storage, _digest):
        yield root

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    task = SimpleNamespace(task_id=None, archive_digest="sha256:archive", org="example")

    resolved = await resolve_run_group_sandboxes(
        SandboxSelection(provider="docker"),
        settings=Settings(),
        tasks=[task],
        session=session,
        storage=object(),
    )

    assert resolved == [
        (
            "docker",
            {
                "images": {
                    "apex-agents-env:0.2.0": (
                        "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/"
                        f"apex-agents-env@{digest}"
                    )
                }
            },
        )
    ]


async def test_docker_lane_stages_the_approved_bases_of_a_source_built_task(
    monkeypatch, tmp_path: Path
) -> None:
    """Codex/Copilot (PR 345): the local lane has no source builder, so an
    on_demand task's approved bases are frozen for staging like any image."""
    from uuid import uuid4

    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.config import Settings
    from ge_core.models.review import ReviewState

    pinned = (
        "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/base@sha256:" + "a" * 64
    )
    root = tmp_path / "bundle"
    root.mkdir()
    (root / "task.toml").write_text(
        BASE + '[verifier]\nenvironment_mode = "separate"\n'
        '\n[metadata.ge]\nimage_policy="on_demand"\n'
        '[metadata.ge.build_network]\nmode="none"\n'
        f'\n[metadata.ge.source_images]\n"large-base:1"="{pinned}"\n'
    )
    for role in ("environment", "tests"):
        (root / role).mkdir()
        (root / role / "Dockerfile").write_text("FROM large-base:1\n")

    @asynccontextmanager
    async def materialised(_storage, _digest):
        """Serves *root* as the task's materialised bundle."""
        yield root

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    task = SimpleNamespace(
        task_id=uuid4(),
        archive_digest="sha256:archive",
        org="example",
        state=ReviewState.ACCEPTED,
    )

    resolved = await resolve_run_group_sandboxes(
        SandboxSelection(provider="docker"),
        settings=Settings(),
        tasks=[task],
        session=AsyncMock(scalars=AsyncMock(return_value=[])),
        storage=object(),
    )

    assert resolved == [("docker", {"images": {"large-base:1": pinned}})]


async def test_docker_lane_refuses_an_image_with_no_registry_digest(
    session, monkeypatch, tmp_path: Path
) -> None:
    """Codex/CodeRabbit (PR 345): an unresolved bare tag is refused at submit
    rather than handed to Harbor, where it would be the Docker Hub fallback."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.config import Settings

    root = tmp_path / "bundle"
    (root / "environment" / "filesystem").mkdir(parents=True)
    (root / "task.toml").write_text(
        BASE + '[environment]\ndocker_image = "never-published:1.0"\n'
        '[verifier]\nenvironment_mode = "separate"\n'
    )

    @asynccontextmanager
    async def materialised(_storage, _digest):
        yield root

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    task = SimpleNamespace(task_id=None, archive_digest="sha256:archive", org="example")

    with pytest.raises(JobSubmissionRefused, match="'never-published:1.0' has no"):
        await resolve_run_group_sandboxes(
            SandboxSelection(provider="docker"),
            settings=Settings(),
            tasks=[task],
            session=session,
            storage=object(),
        )


async def test_docker_lane_refuses_a_task_bound_to_two_digests_of_one_tag(
    monkeypatch, tmp_path: Path
) -> None:
    """Codex (PR 345): ambiguity in the task binding is an error; the newest
    global publication is consulted only for refs the task never bound."""
    from uuid import uuid4

    from ge_api.schemas import SandboxSelection
    from ge_api.services import sandbox as module
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_core.config import Settings

    async def two_bindings(_session, refs, *, task_id=None):
        assert task_id is not None
        return {}, list(refs), set(refs)

    async def never_global(*_a, **_k):
        raise AssertionError("an ambiguous binding must not fall back globally")

    monkeypatch.setattr(module, "registry_image_bindings", two_bindings)
    monkeypatch.setattr(module, "registry_image_map", never_global)
    root = tmp_path / "bundle"
    (root / "environment" / "filesystem").mkdir(parents=True)
    (root / "task.toml").write_text(
        BASE + '[environment]\ndocker_image = "apex-agents-env:0.2.0"\n'
        '[verifier]\nenvironment_mode = "separate"\n'
    )

    @asynccontextmanager
    async def materialised(_storage, _digest):
        yield root

    monkeypatch.setattr(module, "admission_view", materialised)
    task = SimpleNamespace(task_id=uuid4(), archive_digest="sha256:archive", org="ex")

    with pytest.raises(JobSubmissionRefused, match="more than one central registry"):
        await module.resolve_run_group_sandboxes(
            SandboxSelection(provider="docker"),
            settings=Settings(),
            tasks=[task],
            session=AsyncMock(scalars=AsyncMock(return_value=[])),
            storage=object(),
        )


async def test_single_job_docker_submission_freezes_its_images_too(
    session, monkeypatch, tmp_path: Path
) -> None:
    """Codex (PR 345): `/jobs` and the CLI go through `resolve_sandbox`; the
    Docker branch freezes exactly like the run-group path."""
    from ge_api.db.tables.catalog import EnvironmentImage
    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_sandbox
    from ge_core.config import Settings
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    digest = "sha256:" + "c" * 64
    session.add(
        EnvironmentImage(
            reference="apex-agents-env:0.2.0",
            repository="us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/apex-agents-env",
            tag="0.2.0",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest=digest,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()
    root = tmp_path / "bundle"
    (root / "environment" / "filesystem").mkdir(parents=True)
    (root / "task.toml").write_text(
        BASE + '[environment]\ndocker_image = "apex-agents-env:0.2.0"\n'
        '[verifier]\nenvironment_mode = "separate"\n'
    )

    @asynccontextmanager
    async def materialised(_storage, _digest):
        yield root

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    task = SimpleNamespace(task_id=None, archive_digest="sha256:archive", org="example")

    environment, kwargs = await resolve_sandbox(
        SandboxSelection(provider="docker"),
        settings=Settings(),
        storage=object(),
        task=task,
        session=session,
    )

    assert environment == "docker"
    assert kwargs["images"]["apex-agents-env:0.2.0"].endswith(f"@{digest}")


def _docker_bundle(tmp_path: Path, environment: str, *, compose: str | None = None):
    root = tmp_path / "bundle"
    (root / "environment" / "filesystem").mkdir(parents=True)
    (root / "task.toml").write_text(
        BASE
        + f'[environment]\n{environment}\n[verifier]\nenvironment_mode = "separate"\n'
    )
    if compose is not None:
        (root / "environment" / "docker-compose.yaml").write_text(compose)
    return root


async def _docker_resolve(monkeypatch, root: Path, session, task=None, **kwargs):
    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.config import Settings

    @asynccontextmanager
    async def materialised(_storage, _digest):
        yield root

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    task = task or SimpleNamespace(
        task_id=None, archive_digest="sha256:archive", org="example"
    )
    return await resolve_run_group_sandboxes(
        SandboxSelection(provider="docker"),
        settings=Settings(),
        tasks=[task],
        session=session,
        storage=object(),
        **kwargs,
    )


async def test_docker_lane_freezes_when_no_sandbox_is_named_and_docker_is_the_runner(
    session, monkeypatch, tmp_path: Path
) -> None:
    """Codex (PR 345): `/jobs` may omit `sandbox`; the configured Docker runner
    freezes exactly like an explicit selection."""
    from ge_api.db.tables.catalog import EnvironmentImage
    from ge_api.services.sandbox import resolve_sandbox
    from ge_core.config import Settings
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    digest = "sha256:" + "d" * 64
    session.add(
        EnvironmentImage(
            reference="apex-agents-env:0.2.0",
            repository="us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/apex-agents-env",
            tag="0.2.0",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest=digest,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()
    root = _docker_bundle(tmp_path, 'docker_image = "apex-agents-env:0.2.0"')

    @asynccontextmanager
    async def materialised(_storage, _digest):
        yield root

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    task = SimpleNamespace(task_id=None, archive_digest="sha256:archive", org="example")
    settings = Settings()
    assert settings.runner.environment.value == "docker"

    environment, kwargs = await resolve_sandbox(
        None,
        settings=settings,
        storage=object(),
        task=task,
        session=session,
    )

    assert environment == "docker"
    assert kwargs["images"]["apex-agents-env:0.2.0"].endswith(f"@{digest}")


async def test_docker_lane_admits_a_pinned_public_image_as_itself(
    monkeypatch, tmp_path: Path
) -> None:
    """A docker.io digest is staged by that digest and verified at the worker."""
    pinned = "docker.io/acme/env@sha256:" + "e" * 64
    root = _docker_bundle(tmp_path, f'docker_image = "{pinned}"')
    resolved = await _docker_resolve(monkeypatch, root, AsyncMock())
    assert resolved == [("docker", {"images": {pinned: pinned}})]


async def test_docker_lane_admits_a_tagged_digest_image_as_itself(
    monkeypatch, tmp_path: Path
) -> None:
    """A DeepSWE 1.1 fork's `repo:tag@digest` image is pinned by its digest."""
    tagged = (
        "public.ecr.aws/d3j8x8q7/swe-bench-202605:kh7398skqnxqwg9hbmdj7ncmk1822aa0-v1.1"
        "@sha256:43ce618452b29610b682ea77e384dcb8c57308957a7eb65734a47d76a7ff47dc"
    )
    root = _docker_bundle(tmp_path, f'docker_image = "{tagged}"')
    resolved = await _docker_resolve(monkeypatch, root, AsyncMock())
    assert resolved == [("docker", {"images": {tagged: tagged}})]


async def test_docker_lane_refuses_a_malformed_digest_reference(
    monkeypatch, tmp_path: Path
) -> None:
    """A truncated digest is not a pin; it never reaches the worker."""
    from ge_api.services.jobs import JobSubmissionRefused

    root = _docker_bundle(tmp_path, 'docker_image = "docker.io/acme/env@sha256:e"')
    with pytest.raises(JobSubmissionRefused, match="is not digest-pinned"):
        await _docker_resolve(monkeypatch, root, AsyncMock())


async def test_docker_lane_admits_a_pinned_central_registry_image_as_itself(
    monkeypatch, tmp_path: Path
) -> None:
    pinned = (
        "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/env@sha256:" + "f" * 64
    )
    root = _docker_bundle(tmp_path, f'docker_image = "{pinned}"')
    resolved = await _docker_resolve(monkeypatch, root, AsyncMock())
    assert resolved == [("docker", {"images": {pinned: pinned}})]


async def test_docker_lane_refuses_a_compose_service_that_always_pulls(
    monkeypatch, tmp_path: Path
) -> None:
    """Codex (PR 345): `pull_policy: always` re-pulls the bare tag at run time,
    replacing the staged digest; `missing`/`never` keep it."""
    from ge_api.services.jobs import JobSubmissionRefused

    pinned = (
        "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/env@sha256:" + "f" * 64
    )
    always = _docker_bundle(
        tmp_path,
        f'docker_image = "{pinned}"',
        compose=f"services:\n  db:\n    image: {pinned}\n    pull_policy: always\n",
    )
    with pytest.raises(JobSubmissionRefused, match="pull_policy 'always'"):
        await _docker_resolve(monkeypatch, always, AsyncMock())

    never = _docker_bundle(
        tmp_path / "ok",
        f'docker_image = "{pinned}"',
        compose=f"services:\n  db:\n    image: {pinned}\n    pull_policy: never\n",
    )
    resolved = await _docker_resolve(monkeypatch, never, AsyncMock())
    assert resolved == [("docker", {"images": {pinned: pinned}})]


async def test_docker_lane_refuses_when_the_bundle_read_fails_transiently(
    monkeypatch, tmp_path: Path
) -> None:
    """Codex security (PR 345): a CAS read error other than a missing object
    must not admit a job the worker could later run unfrozen."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.config import Settings

    @asynccontextmanager
    async def flaky(_storage, _digest):
        raise TimeoutError("cas read timed out")
        yield Path()  # pragma: no cover

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", flaky)
    task = SimpleNamespace(task_id=None, archive_digest="sha256:archive", org="example")

    with pytest.raises(JobSubmissionRefused, match="bundle unreadable"):
        await resolve_run_group_sandboxes(
            SandboxSelection(provider="docker"),
            settings=Settings(),
            tasks=[task],
            session=AsyncMock(scalars=AsyncMock(return_value=[])),
            storage=object(),
        )


async def test_docker_lane_refuses_a_bound_but_unresolved_image_instead_of_falling_back(
    monkeypatch, tmp_path: Path
) -> None:
    """Codex (PR 345): ingest links unresolved images to a version; a later
    global publication of the same tag must not run under that version."""
    from uuid import uuid4

    from ge_api.services import sandbox as module
    from ge_api.services.jobs import JobSubmissionRefused

    async def unresolved_binding(_session, refs, *, task_id=None):
        return {}, list(refs), set()

    async def bound(_session, refs, *, task_id):
        return set(refs)

    async def never_global(*_a, **_k):
        raise AssertionError("a bound reference must not fall back globally")

    monkeypatch.setattr(module, "registry_image_bindings", unresolved_binding)
    monkeypatch.setattr(module, "bound_references", bound)
    monkeypatch.setattr(module, "registry_image_map", never_global)
    root = _docker_bundle(tmp_path, 'docker_image = "apex-agents-env:0.2.0"')
    task = SimpleNamespace(task_id=uuid4(), archive_digest="sha256:archive", org="ex")

    with pytest.raises(JobSubmissionRefused, match="without a central registry"):
        await _docker_resolve(
            monkeypatch, root, AsyncMock(scalars=AsyncMock(return_value=[])), task=task
        )


async def test_docker_lane_falls_back_only_for_a_reference_the_version_never_bound(
    monkeypatch, tmp_path: Path
) -> None:
    from uuid import uuid4

    from ge_api.services import sandbox as module

    pinned = (
        "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/apex-agents-env@sha256:"
        + "1" * 64
    )

    async def unresolved_binding(_session, refs, *, task_id=None):
        return {}, list(refs), set()

    async def unbound(_session, refs, *, task_id):
        return set()

    async def newest(_session, refs, *, task_id=None):
        return {ref: pinned for ref in refs}, []

    monkeypatch.setattr(module, "registry_image_bindings", unresolved_binding)
    monkeypatch.setattr(module, "bound_references", unbound)
    monkeypatch.setattr(module, "registry_image_map", newest)
    root = _docker_bundle(tmp_path, 'docker_image = "apex-agents-env:0.2.0"')
    task = SimpleNamespace(task_id=uuid4(), archive_digest="sha256:archive", org="ex")

    resolved = await _docker_resolve(
        monkeypatch, root, AsyncMock(scalars=AsyncMock(return_value=[])), task=task
    )
    assert resolved == [("docker", {"images": {"apex-agents-env:0.2.0": pinned}})]


@pytest.mark.parametrize("mirrored", [False, True])
async def test_docker_lane_stages_an_on_demand_source_approved_on_docker_hub(
    monkeypatch, tmp_path: Path, mirrored: bool
) -> None:
    """bun-sourcemap-leak (2026-10-02): an approved docker.io digest is frozen
    as approved; the worker pulls exactly that digest and verifies it."""
    from uuid import uuid4

    from ge_core.models.review import ReviewState

    if mirrored:
        monkeypatch.setenv(
            "GE_RUNNER__SOURCE_IMAGE_MIRRORS", '{"docker.io":"mirror.example/cache"}'
        )
    external = "docker.io/library/alpine@sha256:" + "b" * 64
    root = tmp_path / "bundle"
    root.mkdir()
    (root / "task.toml").write_text(
        BASE + '[verifier]\nenvironment_mode = "separate"\n'
        '\n[metadata.ge]\nimage_policy="on_demand"\n'
        '[metadata.ge.build_network]\nmode="none"\n'
        f'\n[metadata.ge.source_images]\n"alpine:3"="{external}"\n'
    )
    for role in ("environment", "tests"):
        (root / role).mkdir()
        (root / role / "Dockerfile").write_text("FROM alpine:3\n")
    task = SimpleNamespace(
        task_id=uuid4(),
        archive_digest="sha256:archive",
        org="example",
        state=ReviewState.ACCEPTED,
    )

    resolved = await _docker_resolve(
        monkeypatch, root, AsyncMock(scalars=AsyncMock(return_value=[])), task=task
    )
    expected = (
        external.replace("docker.io/", "mirror.example/cache/")
        if mirrored
        else external
    )
    assert resolved == [("docker", {"images": {"alpine:3": expected}})]


async def test_docker_lane_leaves_a_task_without_a_stored_bundle_unfrozen(
    monkeypatch, tmp_path: Path
) -> None:
    """A bundle object missing from storage is the worker's failure to report,
    not a reason to refuse the submission (CI api-2 on PR 345)."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.config import Settings

    @asynccontextmanager
    async def missing(_storage, digest):
        raise FileNotFoundError(f"no object for {digest}")
        yield Path()  # pragma: no cover

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", missing)
    task = SimpleNamespace(task_id=None, archive_digest="sha256:absent", org="example")

    resolved = await resolve_run_group_sandboxes(
        SandboxSelection(provider="docker"),
        settings=Settings(),
        tasks=[task],
        session=AsyncMock(scalars=AsyncMock(return_value=[])),
        storage=SimpleNamespace(is_transient=lambda error: False),
    )

    assert resolved == [("docker", {})]


def test_docker_job_row_exposes_its_frozen_images() -> None:
    from ge_api.db.tables.jobs import JobSandboxImage, JobSubmission

    job = JobSubmission(environment="docker")
    assert job.environment_kwargs == {}
    job.sandbox_images.append(
        JobSandboxImage(
            reference="apex-agents-env:0.2.0",
            registry_reference="us-east1-docker.pkg.dev/p/ge/apex-agents-env@sha256:"
            + "a" * 64,
        )
    )
    assert job.environment_kwargs == {
        "images": {
            "apex-agents-env:0.2.0": (
                "us-east1-docker.pkg.dev/p/ge/apex-agents-env@sha256:" + "a" * 64
            )
        }
    }


# --- 422: hold a gcpbatch job on the publish it started ----------------------


async def _resolve_group_pending(monkeypatch, *, publisher):
    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.config import Settings

    async def unmapped(_session, references):
        return {}, list(references)

    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", unmapped)
    return await resolve_run_group_sandboxes(
        SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
        settings=Settings(),
        tasks=[_one_gcpbatch_task(["image-0:latest"])],
        session=AsyncMock(scalars=AsyncMock(return_value=[])),
        image_publisher=publisher,
    )


async def test_run_group_holds_a_task_on_its_publish_instead_of_refusing(
    monkeypatch,
) -> None:
    """422: the only refusal is local-only images and the publish started, so
    the task is held rather than the whole group being refused."""
    from ge_api.services.sandbox import ImagePublishPending

    async def start(dataset: str) -> tuple[str, str | None]:
        return f"dataset-images/plain/{dataset}", "run-1"

    resolved = await _resolve_group_pending(monkeypatch, publisher=start)

    assert len(resolved) == 1
    pending = resolved[0]
    assert isinstance(pending, ImagePublishPending)
    assert pending.dataset == "example"
    assert pending.workflow_id == "dataset-images/plain/example"
    assert pending.run_id == "run-1"
    assert pending.environment_kwargs == {"project_id": "p", "region": "r"}


async def test_run_group_still_refuses_unmapped_images_without_a_publisher(
    monkeypatch,
) -> None:
    """The 179 behaviour is unchanged when there is nothing to wait on."""
    from ge_api.services.jobs import JobSubmissionRefused

    with pytest.raises(JobSubmissionRefused, match="is local-only"):
        await _resolve_group_pending(monkeypatch, publisher=None)


async def test_resolve_sandbox_holds_a_single_job_on_its_publish(
    monkeypatch, tmp_path: Path
) -> None:
    """The single-job `/jobs` path (422) holds exactly like a run group."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import ImagePublishPending, resolve_sandbox
    from ge_core.config import Settings

    root = _docker_bundle(tmp_path, 'docker_image = "apex-agents-env:0.2.0"')

    @asynccontextmanager
    async def materialised(_storage, _digest):
        yield root

    async def unmapped(_session, references):
        return {}, list(references)

    async def start(dataset: str) -> tuple[str, str | None]:
        return f"dataset-images/plain/{dataset}", "run-7"

    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", unmapped)
    task = SimpleNamespace(task_id=None, archive_digest="sha256:archive", org="example")

    with pytest.raises(ImagePublishPending) as exc:
        await resolve_sandbox(
            SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
            settings=Settings(),
            storage=object(),
            task=task,
            session=AsyncMock(scalars=AsyncMock(return_value=[])),
            image_publisher=start,
        )
    assert exc.value.dataset == "example"
    assert exc.value.workflow_id == "dataset-images/plain/example"
    assert exc.value.run_id == "run-7"


async def test_resolve_sandbox_does_not_hold_when_another_reason_also_refuses(
    monkeypatch, tmp_path: Path
) -> None:
    """422's hold only applies when images are the *only* refusal; a second
    reason (here: a GPU type no shape offers) still fails the submission outright."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_sandbox
    from ge_core.config import Settings

    root = tmp_path / "bundle"
    (root / "environment" / "filesystem").mkdir(parents=True)
    (root / "task.toml").write_text(
        BASE + '[environment]\ndocker_image = "apex-agents-env:0.2.0"\n'
        'gpus = 1\ngpu_types = ["H100"]\n'
    )

    @asynccontextmanager
    async def materialised(_storage, _digest):
        yield root

    async def unmapped(_session, references):
        return {}, list(references)

    started: list[str] = []

    async def start(dataset: str) -> tuple[str, str | None]:
        started.append(dataset)
        return f"dataset-images/plain/{dataset}", "run-1"

    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", unmapped)
    task = SimpleNamespace(task_id=None, archive_digest="sha256:archive", org="example")

    with pytest.raises(JobSubmissionRefused, match="H100"):
        await resolve_sandbox(
            SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
            settings=Settings(),
            storage=object(),
            task=task,
            session=AsyncMock(scalars=AsyncMock(return_value=[])),
            image_publisher=start,
        )
    # The publish still starts (179): the images are named either way.
    assert started == ["example"]


# --- the Docker lane holds a job on the publish like gcpbatch --------------


async def test_docker_lane_holds_a_task_on_the_publish_it_started(
    session, monkeypatch, tmp_path: Path
) -> None:
    """Images with no recorded digest start the dataset publish and hold the task."""
    from ge_api.services.sandbox import ImagePublishPending

    pinned = "docker.io/acme/env@sha256:" + "e" * 64
    root = _docker_bundle(
        tmp_path,
        'docker_image = "pinchbench-grader:0.1.1"',
        compose=f"services:\n  a:\n    image: {pinned}\n",
    )

    async def start(dataset: str) -> tuple[str, str | None]:
        return f"dataset-images/plain/{dataset}", "run-1"

    [pending] = await _docker_resolve(monkeypatch, root, session, image_publisher=start)

    assert isinstance(pending, ImagePublishPending)
    assert (pending.environment, pending.dataset) == ("docker", "example")
    assert pending.workflow_id == "dataset-images/plain/example"
    assert pending.environment_kwargs == {"images": {pinned: pinned}}


async def test_docker_lane_refuses_unrecorded_images_without_a_publisher(
    session, monkeypatch, tmp_path: Path
) -> None:
    """With nothing to start, the refusal names the dataset to publish."""
    from ge_api.services.jobs import JobSubmissionRefused

    root = _docker_bundle(tmp_path, 'docker_image = "pinchbench-grader:0.1.1"')

    with pytest.raises(
        JobSubmissionRefused,
        match=r"no recorded central registry digest.*dataset-images publish example",
    ):
        await _docker_resolve(monkeypatch, root, session)


async def test_docker_lane_names_why_the_publish_could_not_start(
    session, monkeypatch, tmp_path: Path
) -> None:
    """A publisher that fails leaves the refusal, with the failure in it."""
    from ge_api.services.jobs import JobSubmissionRefused

    root = _docker_bundle(tmp_path, 'docker_image = "pinchbench-grader:0.1.1"')

    async def start(_dataset: str) -> tuple[str, str | None]:
        raise RuntimeError("temporal unreachable")

    with pytest.raises(JobSubmissionRefused, match="auto-publish unavailable: Runtime"):
        await _docker_resolve(monkeypatch, root, session, image_publisher=start)


async def test_docker_lane_does_not_publish_for_a_link_a_publish_cannot_fix(
    session, monkeypatch, tmp_path: Path
) -> None:
    """A ref bound to the version without a digest needs a re-review, not a publish."""
    from ge_api.services.jobs import JobSubmissionRefused

    root = _docker_bundle(tmp_path, 'docker_image = "pinchbench-grader:0.1.1"')
    started: list[str] = []

    async def start(dataset: str) -> tuple[str, str | None]:
        started.append(dataset)
        return "wf", None

    async def bound(_session, references, **_kwargs):
        return set(references)

    monkeypatch.setattr("ge_api.services.sandbox.bound_references", bound)
    task = SimpleNamespace(
        task_id=uuid4(), archive_digest="sha256:archive", org="example"
    )

    with pytest.raises(JobSubmissionRefused, match="without a central registry digest"):
        await _docker_resolve(
            monkeypatch, root, session, task=task, image_publisher=start
        )
    assert started == []


async def test_docker_single_job_holds_on_the_publish_too(
    session, monkeypatch, tmp_path: Path
) -> None:
    """The single-job route resolves through `resolve_sandbox` and holds alike."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import ImagePublishPending, resolve_sandbox
    from ge_core.config import Settings

    root = _docker_bundle(tmp_path, 'docker_image = "pinchbench-grader:0.1.1"')

    @asynccontextmanager
    async def materialised(_storage, _digest):
        yield root

    async def start(dataset: str) -> tuple[str, str | None]:
        return f"dataset-images/plain/{dataset}", "run-9"

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    task = SimpleNamespace(task_id=None, archive_digest="sha256:archive", org="example")

    for selection in (None, SandboxSelection(provider="docker")):
        with pytest.raises(ImagePublishPending) as pending:
            await resolve_sandbox(
                selection,
                settings=Settings(),
                storage=object(),
                task=task,
                session=session,
                image_publisher=start,
            )
        assert pending.value.environment == "docker"


async def test_docker_group_starts_no_publish_when_a_later_task_refuses(
    session, monkeypatch, tmp_path: Path
) -> None:
    """A publish starts only once every task resolved; a later refusal starts none."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.config import Settings

    unrecorded = _docker_bundle(
        tmp_path / "a", 'docker_image = "pinchbench-grader:0.1.1"'
    )
    pulling = _docker_bundle(
        tmp_path / "b",
        'docker_image = "pinchbench-grader:0.1.1"',
        compose="services:\n  a:\n    image: x\n    pull_policy: always\n",
    )
    roots = {"sha256:a": unrecorded, "sha256:b": pulling}
    started: list[str] = []

    @asynccontextmanager
    async def materialised(_storage, digest):
        yield roots[digest]

    async def start(dataset: str) -> tuple[str, str | None]:
        started.append(dataset)
        return "wf", None

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    tasks = [
        SimpleNamespace(task_id=None, archive_digest=digest, org="example")
        for digest in roots
    ]

    with pytest.raises(JobSubmissionRefused, match="pull_policy"):
        await resolve_run_group_sandboxes(
            SandboxSelection(provider="docker"),
            settings=Settings(),
            tasks=tasks,
            session=session,
            storage=object(),
            image_publisher=start,
        )
    assert started == []


async def test_docker_draft_keeps_the_immediate_refusal_for_an_unrecorded_image(
    session, monkeypatch, tmp_path: Path
) -> None:
    """A draft's image is not in the saved tasks a publish inventories, so no hold."""
    from ge_api.services.jobs import DraftRunSubject, JobSubmissionRefused

    root = _docker_bundle(tmp_path, 'docker_image = "pinchbench-grader:0.1.1"')
    started: list[str] = []

    async def start(dataset: str) -> tuple[str, str | None]:
        started.append(dataset)
        return "wf", None

    draft = DraftRunSubject(
        task_id=None,
        draft_id=uuid4(),
        draft_revision_id=uuid4(),
        archive_digest="sha256:archive",
        digest="sha256:" + "d" * 64,
        org="example",
    )

    with pytest.raises(JobSubmissionRefused, match="save the draft as a task version"):
        await _docker_resolve(
            monkeypatch, root, session, task=draft, image_publisher=start
        )
    assert started == []


async def test_docker_group_draft_holds_like_its_saved_task(
    session, monkeypatch, tmp_path: Path
) -> None:
    """A run-group draft rides its saved task's images, so the publish can fix it."""
    from ge_api.services.jobs import DraftRunSubject
    from ge_api.services.sandbox import ImagePublishPending

    root = _docker_bundle(tmp_path, 'docker_image = "pinchbench-grader:0.1.1"')

    async def start(dataset: str) -> tuple[str, str | None]:
        return f"dataset-images/plain/{dataset}", "run-1"

    draft = DraftRunSubject(
        task_id=uuid4(),
        draft_id=uuid4(),
        draft_revision_id=uuid4(),
        archive_digest="sha256:archive",
        digest="sha256:" + "d" * 64,
        org="example",
    )

    [pending] = await _docker_resolve(
        monkeypatch, root, session, task=draft, image_publisher=start
    )

    assert isinstance(pending, ImagePublishPending)


async def test_docker_group_decides_a_standalone_draft_before_any_publish(
    session, monkeypatch, tmp_path: Path
) -> None:
    """A saved task first and a refusing draft second: the refusal starts no publish."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services.jobs import DraftRunSubject, JobSubmissionRefused
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.config import Settings

    root = _docker_bundle(tmp_path, 'docker_image = "pinchbench-grader:0.1.1"')
    started: list[str] = []

    @asynccontextmanager
    async def materialised(_storage, _digest):
        yield root

    async def start(dataset: str) -> tuple[str, str | None]:
        started.append(dataset)
        return "wf", None

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    saved = SimpleNamespace(task_id=None, archive_digest="sha256:a", org="example")
    draft = DraftRunSubject(
        task_id=None,
        draft_id=uuid4(),
        draft_revision_id=uuid4(),
        archive_digest="sha256:b",
        digest="sha256:" + "d" * 64,
        org="example",
    )

    with pytest.raises(JobSubmissionRefused, match="save the draft as a task version"):
        await resolve_run_group_sandboxes(
            SandboxSelection(provider="docker"),
            settings=Settings(),
            tasks=[saved, draft],
            session=session,
            storage=object(),
            image_publisher=start,
        )
    assert started == []


def _on_demand_with_compose(
    root: Path, compose: str, *, on_demand: bool = True
) -> None:
    """A task whose `environment/` has a Dockerfile and a `workspace/` build context."""
    pinned = (
        "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/base@sha256:" + "a" * 64
    )
    root.mkdir(parents=True)
    policy = (
        '\n[metadata.ge]\nimage_policy="on_demand"\n'
        '[metadata.ge.build_network]\nmode="none"\n'
        f'\n[metadata.ge.source_images]\n"large-base:1"="{pinned}"\n'
        if on_demand
        else '\n[environment]\ndocker_image = "ge-stored:1"\n'
    )
    (root / "task.toml").write_text(
        BASE + '[verifier]\nenvironment_mode = "separate"\n' + policy
    )
    for role in ("environment", "tests", "environment/workspace"):
        (root / role).mkdir(exist_ok=True)
        (root / role / "Dockerfile").write_text("FROM large-base:1\n")
    (root / "environment" / "docker-compose.yaml").write_text(compose)


async def _docker_resolve_on_demand(monkeypatch, root: Path, *, draft: bool = False):
    """The Docker lane's per-task resolution of the bundle at *root*."""
    from uuid import uuid4

    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.config import Settings
    from ge_core.models.review import ReviewState

    @asynccontextmanager
    async def materialised(_storage, _digest):
        yield root

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    task = SimpleNamespace(
        task_id=uuid4(),
        archive_digest="sha256:archive",
        org="example",
        state=ReviewState.ACCEPTED,
        draft_revision_id=uuid4() if draft else None,
    )
    settings = Settings()
    settings.gcpbatch.egress_sidecar_image = (
        "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/egress@sha256:" + "b" * 64
    )
    return await resolve_run_group_sandboxes(
        SandboxSelection(provider="docker"),
        settings=settings,
        tasks=[task],
        session=AsyncMock(scalars=AsyncMock(return_value=[])),
        storage=object(),
    )


async def test_docker_lane_admits_an_on_demand_service_with_pull_policy_build(
    monkeypatch, tmp_path: Path
) -> None:
    """`pull_policy: build` on a service Docker builds from its own `build:` never
    pulls, so the on-demand task is admitted."""
    root = tmp_path / "bundle"
    _on_demand_with_compose(
        root,
        "services:\n  workspace:\n    pull_policy: build\n"
        "    build:\n      context: ./workspace\n",
    )

    [(environment, kwargs)] = await _docker_resolve_on_demand(monkeypatch, root)

    assert environment == "docker"
    assert "large-base:1" in kwargs["images"]


async def test_docker_lane_still_refuses_a_re_pulling_image_in_an_on_demand_task(
    monkeypatch, tmp_path: Path
) -> None:
    """Only a service the platform builds is exempt, not an `image:` that re-pulls."""
    from ge_api.services.jobs import JobSubmissionRefused

    root = tmp_path / "bundle"
    _on_demand_with_compose(
        root,
        "services:\n  db:\n    image: postgres:16\n    pull_policy: always\n",
    )

    with pytest.raises(JobSubmissionRefused, match="pull_policy 'always'"):
        await _docker_resolve_on_demand(monkeypatch, root)


async def test_docker_lane_keeps_refusing_pull_policy_build_on_a_stored_image_task(
    monkeypatch, tmp_path: Path
) -> None:
    """With no source recipes nothing builds the service, so `pull_policy: build`
    is refused as before: it would re-pull a frozen image at run time."""
    from ge_api.services.jobs import JobSubmissionRefused

    root = tmp_path / "bundle"
    _on_demand_with_compose(
        root,
        "services:\n  workspace:\n    pull_policy: build\n"
        "    build:\n      context: ./workspace\n",
        on_demand=False,
    )

    with pytest.raises(JobSubmissionRefused, match="pull_policy 'build'"):
        await _docker_resolve_on_demand(monkeypatch, root)


async def test_docker_lane_still_refuses_a_re_pulling_build_service_without_the_overlay(
    monkeypatch, tmp_path: Path
) -> None:
    """Only a source-build run writes the overlay that sets `never`; here nothing
    does, so a `build:` + `image:` service with `always` would re-pull."""
    from ge_api.services.jobs import JobSubmissionRefused

    root = tmp_path / "bundle"
    _on_demand_with_compose(
        root,
        "services:\n  workspace:\n    image: ws:1\n    pull_policy: always\n"
        "    build:\n      context: ./workspace\n",
    )

    with pytest.raises(JobSubmissionRefused, match="pull_policy 'always'"):
        await _docker_resolve_on_demand(monkeypatch, root)


async def test_docker_lane_admits_a_re_pulling_build_service_the_overlay_covers(
    monkeypatch, tmp_path: Path
) -> None:
    """A trusted run builds from source, and the overlay sets `pull_policy: never`
    on the built service (`test_task_image_build.py` merges it), so `always` is moot."""
    root = tmp_path / "bundle"
    _on_demand_with_compose(
        root,
        "services:\n  workspace:\n    image: ws:1\n    pull_policy: always\n"
        "    build:\n      context: ./workspace\n",
    )

    [(environment, kwargs)] = await _docker_resolve_on_demand(
        monkeypatch, root, draft=True
    )

    assert environment == "docker"
    assert "large-base:1" in kwargs["source_build_images"]


async def test_docker_lane_admits_pull_policy_build_on_the_implicit_main_build(
    monkeypatch, tmp_path: Path
) -> None:
    """`main` has no `build:` key but the source recipes build it from
    `environment/Dockerfile`, so its `pull_policy: build` never pulls."""
    root = tmp_path / "bundle"
    _on_demand_with_compose(root, "services:\n  main:\n    pull_policy: build\n")

    [(environment, kwargs)] = await _docker_resolve_on_demand(monkeypatch, root)

    assert environment == "docker"
    assert "large-base:1" in kwargs["images"]


async def test_docker_lane_refuses_a_re_pulling_policy_on_the_implicit_main_build(
    monkeypatch, tmp_path: Path
) -> None:
    """Without the overlay only the never-pulling `build` policy is spared."""
    from ge_api.services.jobs import JobSubmissionRefused

    root = tmp_path / "bundle"
    _on_demand_with_compose(root, "services:\n  main:\n    pull_policy: always\n")

    with pytest.raises(JobSubmissionRefused, match="pull_policy 'always'"):
        await _docker_resolve_on_demand(monkeypatch, root)


@pytest.mark.parametrize("provider", ["docker", "gcpbatch"])
async def test_group_image_budget_refuses_before_mapping_or_publish(
    monkeypatch, tmp_path, provider
):
    """Check that group image budget refuses before mapping or publish."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.config import Settings

    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text(BASE + '[environment]\ndocker_image="test:1"\n')
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    task = SimpleNamespace(task_id=None, org="example", archive_digest=digest)
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    monkeypatch.setattr("ge_api.services.sandbox.MAX_GROUP_IMAGE_WORK", 0)
    mapping = AsyncMock(return_value=({}, ["test:1"]))
    publisher = AsyncMock(return_value=("workflow", "run"))
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", mapping)
    monkeypatch.setattr(
        "ge_api.services.sandbox.registry_image_bindings",
        AsyncMock(return_value=({}, ["test:1"], set())),
    )
    with pytest.raises(JobSubmissionRefused, match="group image.*budget"):
        await resolve_run_group_sandboxes(
            SandboxSelection(provider=provider),
            settings=Settings(),
            tasks=[task],
            session=AsyncMock(),
            storage=storage,
            image_publisher=publisher,
        )
    mapping.assert_not_awaited()
    publisher.assert_not_awaited()


async def test_cancelled_group_drains_inflight_admission(monkeypatch):
    """Check that cancelled group drains inflight admission."""
    import asyncio

    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.config import Settings

    started = 0
    finished = 0
    ready = asyncio.Event()

    async def inspect(*_args, **_kwargs):
        """Block until the parent cancels the in-flight task."""
        nonlocal started, finished
        started += 1
        if started == 2:
            ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished += 1

    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    monkeypatch.setattr("ge_api.services.sandbox._group_facts", inspect)
    tasks = [
        SimpleNamespace(task_id=None, org="x", archive_digest=f"sha256:{n}")
        for n in range(2)
    ]
    pending = asyncio.create_task(
        resolve_run_group_sandboxes(
            SandboxSelection(provider="gcpbatch"),
            settings=Settings(),
            tasks=tasks,
            session=AsyncMock(),
            storage=object(),
        )
    )
    await ready.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert finished == started == 2


def test_group_reference_limits_charge_before_adding(monkeypatch):
    """Check that group reference limits charge before adding."""
    from ge_api.services import sandbox
    from ge_api.services.jobs import JobSubmissionRefused

    monkeypatch.setattr(sandbox, "MAX_GROUP_IMAGE_REFS", 2)
    budget = sandbox._GroupImageBudget()
    budget.charge(1, ["a", "b"])
    with pytest.raises(JobSubmissionRefused, match="count budget"):
        budget.charge(1, ["c"])
    assert budget.refs == {"a", "b"}

    monkeypatch.setattr(sandbox, "MAX_GROUP_IMAGE_BYTES", 2)
    budget = sandbox._GroupImageBudget()
    with pytest.raises(JobSubmissionRefused, match="byte budget"):
        budget.charge(1, ["ab", "c"])
    assert budget.refs == {"ab"}


async def test_group_unique_budget_counts_recipe_frontends(monkeypatch):
    """Charge source frontends before retaining group facts."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services import sandbox
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_core.config import Settings

    async def facts(task, *_args, **_kwargs):
        """Return one distinct frontend per task."""
        recipe = SimpleNamespace(dependencies=(), frontend=task.org)
        sources = SimpleNamespace(external_images=(), recipes=(recipe,))
        return sandbox._GroupFacts(sources, None, [], (None, None, None), {}, [], 1, 0)

    monkeypatch.setattr(sandbox, "preflight_reasons", lambda *_a, **_k: [])
    monkeypatch.setattr(sandbox, "_group_facts", facts)
    monkeypatch.setattr(sandbox, "MAX_GROUP_IMAGE_REFS", 1)
    tasks = [
        SimpleNamespace(task_id=None, org=ref, archive_digest=ref)
        for ref in ("frontend-one:1", "frontend-two:1")
    ]
    with pytest.raises(JobSubmissionRefused, match="count budget"):
        await sandbox.resolve_run_group_sandboxes(
            SandboxSelection(provider="gcpbatch"),
            settings=Settings(),
            tasks=tasks,
            session=AsyncMock(),
            storage=object(),
        )


def test_runtime_index_does_not_swallow_reference_budget(monkeypatch, tmp_path):
    """Check that runtime index does not swallow reference budget."""
    from ge_api.services.sandbox import _retain_runtime
    from ge_core.harbor.image_sources import ImageReferenceBudgetError

    def refuse(_root):
        """Simulate an image dependency budget refusal."""
        raise ImageReferenceBudgetError("image dependency work budget exceeded")

    monkeypatch.setattr("ge_api.services.sandbox.inspect_task_runtime", refuse)
    with pytest.raises(ImageReferenceBudgetError, match="work budget"):
        _retain_runtime(SimpleNamespace(org="example"), tmp_path)


@pytest.mark.parametrize("role", ["environment", "steps/check/tests"])
def test_pull_policy_checks_executed_root_and_step_compose(tmp_path, role):
    """Check that pull policy checks executed root and step compose."""
    from ge_api.services.sandbox import _compose_pull_policies

    (tmp_path / "task.toml").write_text(
        '[verifier]\nenvironment_mode="separate"\n[[steps]]\nname="check"\n'
    )
    directory = tmp_path / role
    directory.mkdir(parents=True)
    (directory / "docker-compose.yaml").write_text(
        "services:\n  side:\n    pull_policy: !override always\n"
    )
    assert _compose_pull_policies(tmp_path) == {"side": "always"}
    (directory / "docker-compose.yaml").unlink()
    (directory / "docker-compose.yml").write_text(
        "services:\n  side:\n    pull_policy: always\n"
    )
    assert _compose_pull_policies(tmp_path) == {}


@pytest.mark.parametrize("provider", ["docker", "gcpbatch"])
@pytest.mark.parametrize("role", ["environment", "steps/check/tests"])
async def test_executed_compose_repull_refused_before_publish(
    tmp_path, monkeypatch, provider, role
):
    """Check that executed compose repull refused before publish."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_sandbox
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.config import Settings

    root = tmp_path / "task"
    root.mkdir()
    (root / "task.toml").write_text(
        BASE + '[environment]\ndocker_image="agent:1"\n'
        '[verifier]\nenvironment_mode="separate"\n[[steps]]\nname="check"\n'
    )
    directory = root / role
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "docker-compose.yaml").write_text(
        "services:\n  side:\n    image: helper:1\n    pull_policy: !override always\n"
    )
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    task = SimpleNamespace(task_id=None, org="example", archive_digest=digest)
    publisher = AsyncMock(return_value=("workflow", "run"))
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    with pytest.raises(JobSubmissionRefused, match="pull_policy.*always"):
        await resolve_sandbox(
            SandboxSelection(provider=provider),
            settings=Settings(),
            storage=storage,
            task=task,
            session=AsyncMock(),
            image_publisher=publisher,
        )
    publisher.assert_not_awaited()
