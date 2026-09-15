import asyncio
import json
from uuid import uuid4

import pytest
from test_image_sources import source_task

from ge_core.harbor.image_build import BUILDKIT_IMAGE, TaskImageBuilder
from ge_core.harbor.image_sources import inspect_image_sources
from ge_core.harbor.provider_liveness import docker_client_environment

REGISTRY = (
    "registry@sha256:1be55279f18a2fe1a74edf2664cac61c1bea305b7b4642dab412e7affdcb3e33"
)


async def docker(*args):
    process = await asyncio.create_subprocess_exec(
        "docker",
        *args,
        env=docker_client_environment(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), 120)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == 0, output.decode()
    return output.decode()


@pytest.mark.docker
async def test_registry_tag_repoint_cannot_replace_reviewed_dependency(
    tmp_path, monkeypatch
):
    token = uuid4().hex
    registry, fixture_builder = f"ge265b-registry-{token}", f"ge265b-fixture-{token}"
    builder = None
    registry_created = fixture_created = network_created = False
    network = f"ge265b-network-{token}"
    try:
        await docker(
            "network", "create", "--internal", "--subnet", "11.23.46.0/24", network
        )
        network_created = True
        await docker(
            "run",
            "--detach",
            "--name",
            registry,
            "--network",
            network,
            "--network-alias",
            "registry.test",
            "--ip",
            "11.23.46.3",
            "--env",
            "REGISTRY_HTTP_ADDR=0.0.0.0:80",
            REGISTRY,
        )
        registry_created = True
        repository = "registry.test/approved-base"
        config = tmp_path / "buildkit.toml"
        config.write_text('[registry."registry.test"]\n  http = true\n')
        options = [
            "--driver",
            "docker-container",
            "--driver-opt",
            f"network={network}",
            "--driver-opt",
            f"image={BUILDKIT_IMAGE}",
            "--buildkitd-config",
            str(config),
        ]
        await docker("buildx", "create", "--name", fixture_builder, *options)
        fixture_created = True
        fixture = tmp_path / "fixture"
        fixture.mkdir()
        receipts = []
        for value in ("reviewed", "repointed"):
            (fixture / "Dockerfile").write_text(
                f'FROM scratch\nLABEL fixture.value="{value}"\n'
            )
            metadata = tmp_path / f"{value}.json"
            await docker(
                "buildx",
                "build",
                "--builder",
                fixture_builder,
                "--tag",
                repository + ":latest",
                "--push",
                "--provenance=false",
                "--metadata-file",
                str(metadata),
                str(fixture),
            )
            receipts.append(json.loads(metadata.read_text())["containerimage.digest"])
        assert receipts[0] != receipts[1]
        root = source_task(tmp_path / "task", approved=False)
        task = root / "task.toml"
        task.write_text(
            task.read_text().replace(
                "allowed_hosts=[", 'allowed_hosts=["registry.test",'
            )
        )
        with (root / "task.toml").open("a") as stream:
            stream.write(
                f'\n[metadata.ge.source_images]\n"approved-base:latest"="{repository}@{receipts[0]}"\n'
            )
        (root / "environment/Dockerfile").write_text("FROM approved-base:latest\n")
        builder = TaskImageBuilder(
            inspect_image_sources(root), "environment", tmp_path / "evidence.jsonl"
        )
        command = builder.command

        async def isolated_registry(*args, **kwargs):
            if args[:2] == ("buildx", "create"):
                await command("network", "connect", network, builder.network.proxy)
                args = (*args, "--buildkitd-config", str(config))
            return await command(*args, **kwargs)

        monkeypatch.setattr(builder, "command", isolated_registry)
        images = await builder.build(120)
        value = await docker(
            "image",
            "inspect",
            "--format",
            '{{index .Config.Labels "fixture.value"}}',
            images["main"],
        )
        assert value.strip() == "reviewed"
        events = [
            json.loads(line) for line in builder.evidence.read_text().splitlines()
        ]
        approval = next(event for event in events if event.get("status") == "approved")
        assert approval["images"] == {
            "approved-base:latest": f"{repository}@{receipts[0]}"
        }
        (tmp_path / "identity-receipt.json").write_text(
            json.dumps(
                {
                    "approved_digest": receipts[0],
                    "repointed_tag_digest": receipts[1],
                    "executed_label": value.strip(),
                }
            )
        )
    finally:
        if builder:
            await builder.close()
        if fixture_created:
            await docker("buildx", "rm", "--force", fixture_builder)
        if registry_created:
            await docker("rm", "--force", "--volumes", registry)
        if network_created:
            await docker("network", "rm", network)


def test_the_docker_default_platform_reaches_harbor(monkeypatch) -> None:
    """An amd64-only verifier image on an arm64 host builds only when the
    client's default platform travels with the other Docker client settings."""
    from ge_core import harbor_plugin_shim as shim
    from ge_core.harbor import provider_liveness

    monkeypatch.setenv("DOCKER_DEFAULT_PLATFORM", "linux/amd64")
    # The snapshot is process-global; other tests depend on who took it first.
    monkeypatch.setattr(provider_liveness, "_environment_snapshot", None)
    env = docker_client_environment()
    assert env["DOCKER_DEFAULT_PLATFORM"] == "linux/amd64"
    assert shim._DOCKER_CLIENT_ENV_NAMES == provider_liveness.DOCKER_CLIENT_ENV_NAMES  # noqa: SLF001
