from pathlib import PurePosixPath

from ge_api.schemas import SandboxSelection
from ge_api.services.bundles import ingest_bundle
from ge_api.services.dataset_images import (
    DatasetImagePublisher,
    ShellResult,
    dataset_images_ready,
)
from ge_api.services.sandbox import resolve_run_group_sandboxes, resolve_sandbox
from ge_api.testing import write_bundle
from ge_core.config import Settings
from ge_core.ports.identity import Principal, Role


class PortfolioOnly:
    async def run(self, command, **kwargs):
        assert "portfolio.toml" in command
        return ShellResult(0, 'images = ["terminal-local:1"]', "")


class NoRegistryCommands:
    async def run(self, command, **kwargs):
        raise AssertionError(f"source builds must not publish or probe: {command}")


async def ingest_source_task(session, storage, root):
    root = write_bundle(root, name="terminal-fixture/task")
    toml = root / "task.toml"
    toml.write_text(
        toml.read_text()
        .replace("cpus = 1", "cpus = 2")
        .replace("[environment]\n", '[environment]\ndocker_image="terminal-local:1"\n')
        + '\n[metadata.ge]\nimage_policy="on_demand"\n'
    )
    (root / "environment/Dockerfile").write_text("FROM alpine:3.22\n")
    (root / "tests/Dockerfile").write_text("FROM terminal-local:1\nCOPY . /tests\n")
    result = await ingest_bundle(
        session,
        storage,
        Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR),
        root,
    )
    await session.flush()
    return result.task


async def test_publishing_source_inventory_never_pushes_or_probes_images(
    session, users, bundle_storage, tmp_path
):
    task = await ingest_source_task(session, bundle_storage, tmp_path / "task")
    assert task.runtime_image_policy == "on_demand"
    assert task.runtime_image_references == []
    readiness = await dataset_images_ready(
        session,
        bundle_storage,
        DatasetImagePublisher(
            registry="registry.example/test",
            catalog_root=PurePosixPath("/catalog"),
            build_shell=NoRegistryCommands(),
            registry_shell=NoRegistryCommands(),
        ),
        dataset="terminal-fixture",
        dataset_dir="terminal-fixture",
        catalog_root=PurePosixPath("/catalog"),
        build_shell=PortfolioOnly(),
        bundle_root=tmp_path / "materialized",
    )
    assert readiness.ready
    assert [i.action for i in readiness.images] == ["build_on_run", "build_on_run"]


async def test_individual_and_group_admission_ignore_stale_source_alias_index(
    session, users, bundle_storage, tmp_path, monkeypatch
):
    from test_aws_sandbox_preflight import configured

    from ge_core.models.review import ReviewState

    task = await ingest_source_task(session, bundle_storage, tmp_path / "task")
    task.state = ReviewState.ACCEPTED
    task.runtime_image_references = ["stale-local-alias:1"]
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *a, **kw: []
    )
    selection = SandboxSelection(provider="gcpbatch", project_id="p", region="r")
    _, individual = await resolve_sandbox(
        selection,
        settings=Settings(),
        storage=bundle_storage,
        task=task,
        bundle_root=tmp_path / "materialized",
        session=session,
    )
    grouped = await resolve_run_group_sandboxes(
        selection,
        settings=Settings(),
        tasks=[task],
        session=session,
        storage=bundle_storage,
        bundle_root=tmp_path / "materialized",
    )
    assert not individual.get("images")
    assert not grouped[0][1].get("images")
    provider, aws = await resolve_sandbox(
        SandboxSelection(provider="awsbatch"),
        settings=configured(),
        storage=bundle_storage,
        task=task,
        bundle_root=tmp_path / "materialized",
        session=session,
    )
    assert provider == "awsbatch"
    assert aws["images"] == {}
