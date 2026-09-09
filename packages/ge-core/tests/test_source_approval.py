import json

import pytest
from test_image_sources import source_task

from ge_core.harbor.image_sources import ImageSourceError, inspect_image_sources
from ge_core.harbor.source_approval import (
    approved_mirrors,
    approved_source_images,
    build_source_policy,
)

BASE = "docker.io/library/alpine@sha256:" + "a" * 64


def approve(root, images=None):
    with (root / "task.toml").open("a") as stream:
        stream.write("\n[metadata.ge.source_images]\n")
        for alias, image in (
            images if images is not None else {"alpine:3.22": BASE}
        ).items():
            stream.write(f"{json.dumps(alias)} = {json.dumps(image)}\n")


def test_local_recipe_alias_is_not_an_external_approval(tmp_path):
    root = source_task(tmp_path, approved=False)
    approve(root)
    sources = inspect_image_sources(root)
    assert approved_source_images(root, sources) == {"alpine:3.22": BASE}
    assert len(sources.ordered("tests")) == 2


@pytest.mark.parametrize(
    "images", [{}, {"foreign:1": BASE}, {"alpine:3.22": "alpine:latest"}]
)
def test_missing_foreign_or_mutable_approval_is_refused(tmp_path, images):
    root = source_task(tmp_path, approved=False)
    approve(root, images)
    with pytest.raises(ImageSourceError):
        approved_source_images(root, inspect_image_sources(root))


def test_mirror_must_preserve_reviewed_content():
    approved = {"base:latest": BASE}
    mirror = "us-east1-docker.pkg.dev/project/shared/base@sha256:" + "a" * 64
    assert approved_mirrors(approved, {"base:latest": mirror}) == {
        "base:latest": mirror
    }
    for selected in ({}, {"base:latest": BASE.replace("a" * 64, "b" * 64)}):
        with pytest.raises(ImageSourceError, match="task approval"):
            approved_mirrors(approved, selected)


def test_image_only_consumer_requires_its_own_approval(tmp_path):
    root = source_task(tmp_path, approved=False)
    (root / "environment/docker-compose.yaml").write_text(
        "services:\n  db:\n    image: database:latest\n"
    )
    approve(root)
    with pytest.raises(ImageSourceError, match="database:latest"):
        approved_source_images(root, inspect_image_sources(root))


def test_policy_defaults_to_denial_and_only_allows_approved_sources():
    policy = build_source_policy(
        {"alpine:3.22": BASE}, ["oci-layout://owned@sha256:abc"]
    )
    assert policy["rules"][0] == {"action": "DENY", "selector": {"identifier": "*"}}
    assert {rule["selector"]["identifier"] for rule in policy["rules"][1:]} == {
        "local://*",
        f"docker-image://{BASE}",
        "oci-layout://owned@sha256:abc",
    }


@pytest.mark.parametrize(
    "recipe",
    [
        "# syntax=docker/dockerfile:latest\nFROM alpine:3.22\n",
        "FROM alpine:3.22\nADD https://example.com/run.sh /run.sh\n",
        "FROM alpine:3.22\nONBUILD RUN echo hidden\n",
    ],
)
def test_executable_sources_outside_supported_closure_are_refused(tmp_path, recipe):
    root = source_task(tmp_path, approved=False)
    approve(root)
    (root / "environment/Dockerfile").write_text(recipe)
    with pytest.raises(ImageSourceError):
        approved_source_images(root, inspect_image_sources(root))


def test_literal_syntax_directive_in_heredoc_is_not_executed(tmp_path):
    root = source_task(tmp_path, approved=False)
    approve(root)
    (root / "environment/Dockerfile").write_text(
        "FROM alpine:3.22\nCOPY <<EOF /example.Dockerfile\n"
        "# syntax=untrusted/frontend:latest\nFROM ignored:1\nEOF\n"
    )
    assert approved_source_images(root, inspect_image_sources(root)) == {
        "alpine:3.22": BASE
    }


async def test_image_only_role_uses_approved_digest(tmp_path, monkeypatch):
    from ge_core.harbor.image_build import TaskImageBuilder

    root = source_task(tmp_path, approved=False)
    (root / "tests/Dockerfile").unlink()
    with (root / "task.toml").open("a") as stream:
        stream.write('[verifier.environment]\ndocker_image="shared-verifier:latest"\n')
    approve(root, {"alpine:3.22": BASE, "shared-verifier:latest": BASE})
    builder = TaskImageBuilder(
        inspect_image_sources(root), "tests", tmp_path / "receipt.jsonl"
    )
    calls = []

    async def command(*args, **kwargs):
        calls.append(args)
        return ""

    monkeypatch.setattr(builder, "command", command)
    try:
        assert await builder.build(10) == {"main": BASE}
        assert ("pull", BASE) in calls
        assert not any("shared-verifier:latest" in call for call in calls)
    finally:
        await builder.close()


@pytest.mark.docker
async def test_real_policy_denies_hidden_inherited_onbuild_image(tmp_path):
    import asyncio

    from ge_core.harbor.image_build import (
        BUILDKIT_IMAGE,
        TaskImageBuilder,
        TaskImageBuildError,
    )
    from ge_core.harbor.provider_liveness import docker_client_environment

    root = source_task(tmp_path / "task")
    builder = TaskImageBuilder(
        inspect_image_sources(root), "tests", tmp_path / "receipt.jsonl"
    )
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    (fixture / "Dockerfile").write_text(
        "FROM scratch\n"
        "ONBUILD COPY --from=unapproved.invalid/hidden:latest /hidden /hidden\n"
    )
    layout = tmp_path / "inherited"
    try:
        builder.created = True
        builder.save()
        await builder.command(
            "buildx",
            "create",
            "--name",
            builder.name,
            "--driver",
            "docker-container",
            "--driver-opt",
            f"image={BUILDKIT_IMAGE}",
        )
        process = await asyncio.create_subprocess_exec(
            "docker",
            "buildx",
            "build",
            "--builder",
            builder.name,
            "--output",
            f"type=oci,dest={layout},tar=false",
            str(fixture),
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
        digest = json.loads((layout / "index.json").read_text())["manifests"][0][
            "digest"
        ]
        (builder.root / "source-policy.json").write_text(
            json.dumps(build_source_policy({}, [f"oci-layout://*@{digest}"]))
        )
        (fixture / "Dockerfile").write_text("FROM inherited:1\n")
        with pytest.raises(TaskImageBuildError):
            await builder.command(
                "buildx",
                "build",
                "--builder",
                builder.name,
                "--build-context",
                f"inherited:1=oci-layout://{layout}@{digest}",
                str(fixture),
            )
        receipt = builder.evidence.read_text()
        assert "unapproved.invalid/hidden:latest" in receipt
        assert "denied by policy" in receipt
    finally:
        await builder.close()
