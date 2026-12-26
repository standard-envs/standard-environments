import json

import pytest
from test_image_sources import source_task

from ge_core.harbor.image_sources import ImageSourceError, inspect_image_sources
from ge_core.harbor.source_approval import (
    approved_mirrors,
    approved_source_images,
    build_source_policy,
    normalized_image,
    pinned_image,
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


def test_a_refused_approval_names_the_missing_and_the_unused_rows(tmp_path):
    """Both lists, each sorted, in the sentence a refused launch shows."""
    root = source_task(tmp_path, approved=False)
    approve(root, {"foreign:2": BASE, "foreign:1": BASE})
    with pytest.raises(ImageSourceError) as refused:
        approved_source_images(root, inspect_image_sources(root))
    assert str(refused.value) == (
        "source image approvals do not match task dependencies: "
        "missing=['alpine:3.22'], foreign=['foreign:1', 'foreign:2']"
    )


def test_a_tagged_digest_approval_pins_and_builds_by_its_digest(tmp_path):
    """A tag beside the digest pins as firmly as the digest alone, and every build
    path gets the tagless form BuildKit's source policy allows (an import FROM too)."""
    tagged = "docker.io/library/alpine:3.22@sha256:" + "a" * 64
    root = source_task(tmp_path, approved=False)
    approve(root, {"alpine:3.22": tagged})
    approved = approved_source_images(root, inspect_image_sources(root))
    assert approved == {"alpine:3.22": BASE}
    rules = build_source_policy({"alpine:3.22": tagged}, [])["rules"]
    allowed = {r["selector"]["identifier"] for r in rules if r["action"] == "ALLOW"}
    assert f"docker-image://{approved['alpine:3.22']}" in allowed
    assert not any("alpine:3.22@" in value for value in allowed)


@pytest.mark.parametrize(
    ("reference", "pinned"),
    [
        (
            "alpine:3.20@sha256:" + "b" * 64,
            "docker.io/library/alpine@sha256:" + "b" * 64,
        ),
        (
            "reg.io:5000/team/env:v1@sha256:" + "b" * 64,
            "reg.io:5000/team/env@sha256:" + "b" * 64,
        ),
        (
            "reg.io:5000/team/env@sha256:" + "b" * 64,
            "reg.io:5000/team/env@sha256:" + "b" * 64,
        ),
    ],
)
def test_pinned_image_drops_only_the_tag(reference, pinned):
    """A registry port is not a tag, and a familiar name expands as Docker's does."""
    assert pinned_image(reference) == pinned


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
    assert policy["rules"][0] == {
        "action": "CONVERT",
        "selector": {"identifier": "docker-image://docker.io/library/alpine:3.22"},
        "updates": {"identifier": f"docker-image://{BASE}"},
    }
    assert policy["rules"][1] == {"action": "DENY", "selector": {"identifier": "*"}}
    assert {rule["selector"]["identifier"] for rule in policy["rules"][2:]} == {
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


async def test_image_only_role_imports_approved_digest_inside_builder(
    tmp_path, monkeypatch
):
    from test_task_image_build import network_command_result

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
        return network_command_result(args)

    monkeypatch.setattr(builder, "command", command)
    try:
        assert await builder.build(10) == {"main": builder.images["tests/main"]}
        assert not any(call[0] == "pull" for call in calls)
        assert (
            builder.root / "import-tests-main/Dockerfile"
        ).read_text() == f"FROM {BASE}\n"
        assert any(call[:2] == ("buildx", "build") for call in calls)
        assert not any("shared-verifier:latest" in call for call in calls)
    finally:
        await builder.close()


@pytest.mark.docker
@pytest.mark.parametrize("approved", [False, True])
async def test_real_policy_checks_hidden_inherited_onbuild_image(tmp_path, approved):
    import asyncio

    from ge_core.harbor.image_build import (
        BUILDKIT_IMAGE,
        TaskImageBuilder,
        TaskImageBuildError,
    )
    from ge_core.harbor.source_client import build_client_environment

    root = source_task(tmp_path / "task")
    builder = TaskImageBuilder(
        inspect_image_sources(root), "tests", tmp_path / "receipt.jsonl"
    )
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    alias = "alpine:3.22" if approved else "unapproved.invalid/hidden:latest"
    (fixture / "Dockerfile").write_text(
        f"FROM scratch\nONBUILD COPY --from={alias} /etc/alpine-release /release\n"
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
            env=await build_client_environment(builder.root),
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
            json.dumps(
                build_source_policy(
                    builder.registry_images if approved else {},
                    [f"oci-layout://*@{digest}"],
                )
            )
        )
        (fixture / "Dockerfile").write_text("FROM inherited:1\n")
        arguments = (
            "buildx",
            "build",
            "--builder",
            builder.name,
            "--build-context",
            f"inherited:1=oci-layout://{layout}@{digest}",
        )
        if approved:
            output_layout = tmp_path / "approved-output"
            await builder.command(
                *arguments,
                "--output",
                f"type=oci,dest={output_layout},tar=false",
                str(fixture),
            )
            # Inspect the exported filesystem, not only the build command flags.
            import io
            import tarfile

            found = []
            for blob in (output_layout / "blobs/sha256").iterdir():
                try:
                    with tarfile.open(fileobj=io.BytesIO(blob.read_bytes())) as archive:
                        for member in archive:
                            if member.name == "release":
                                found.append(archive.extractfile(member).read())
                except tarfile.ReadError:
                    pass
            assert len(found) == 1 and found[0].startswith(b"3.22.")
        else:
            with pytest.raises(TaskImageBuildError):
                await builder.command(*arguments, str(fixture))
            receipt = builder.evidence.read_text()
            assert "unapproved.invalid/hidden:latest" in receipt
            assert "denied by policy" in receipt
    finally:
        await builder.close()


@pytest.mark.parametrize(
    ("alias", "expected"),
    [
        ("alpine", "docker.io/library/alpine:latest"),
        ("library/alpine:3.22", "docker.io/library/alpine:3.22"),
        ("docker.io/alpine:3.22", "docker.io/library/alpine:3.22"),
        ("index.docker.io/alpine", "docker.io/library/alpine:latest"),
        ("org/repo:Upper_Tag", "docker.io/org/repo:Upper_Tag"),
        ("localhost:5000/repo", "localhost:5000/repo:latest"),
        (
            "registry.example/org/repo@sha256:" + "a" * 64,
            "registry.example/org/repo@sha256:" + "a" * 64,
        ),
    ],
    ids=[
        "implicit-library-and-latest",
        "implicit-registry",
        "implicit-library",
        "legacy-registry-alias",
        "case-sensitive-tag",
        "registry-port",
        "digest-pinned",
    ],
)
def test_policy_normalizes_literal_docker_names(alias, expected):
    assert normalized_image(alias) == expected


@pytest.mark.parametrize(
    "alias",
    [
        "alpine*",
        "a?pine",
        "[ab]lpine",
        "../base",
        "a//b",
        "UPPER",
        "alpine:",
        "alpine@sha256:abc",
    ],
)
def test_policy_rejects_nonliteral_or_invalid_names(alias):
    with pytest.raises(ImageSourceError):
        build_source_policy({alias: BASE}, [])


def test_equivalent_aliases_cannot_have_conflicting_approvals():
    with pytest.raises(ImageSourceError, match="conflicting approvals"):
        build_source_policy(
            {
                "alpine": BASE,
                "docker.io/library/alpine:latest": BASE.replace("a" * 64, "b" * 64),
            },
            [],
        )


@pytest.mark.docker
async def test_approved_external_alias_does_not_replace_another_recipes_stage(tmp_path):
    from test_source_registry_identity import docker

    from ge_core.harbor.image_build import TaskImageBuilder

    root = source_task(tmp_path / "task", approved=False)
    (root / "environment/Dockerfile").write_text(
        'FROM scratch AS compile\nLABEL origin="local-stage"\nFROM compile\n'
    )
    (root / "tests/Dockerfile").write_text("FROM compile\n")
    approve(root, {"compile": BASE})
    builder = TaskImageBuilder(
        inspect_image_sources(root), "environment", tmp_path / "receipt.jsonl"
    )
    try:
        images = await builder.build(120)
        value = await docker(
            "image",
            "inspect",
            "--format",
            '{{index .Config.Labels "origin"}}',
            images["main"],
        )
        assert value.strip() == "local-stage"
    finally:
        await builder.close()


def test_conversion_cannot_redirect_another_approved_digest():
    with pytest.raises(ImageSourceError, match="approved digest cannot be remapped"):
        build_source_policy(
            {"base:latest": BASE, BASE: BASE.replace("a" * 64, "b" * 64)}, []
        )


def test_selected_mirror_must_still_be_a_literal_valid_image():
    with pytest.raises(ImageSourceError, match="invalid literal"):
        approved_mirrors(
            {"alpine": BASE}, {"alpine": BASE.replace("library/", "library//")}
        )


@pytest.mark.parametrize(
    "target",
    [None, "docker/dockerfile:1.6", "docker.io/docker/dockerfile@sha256:" + "b" * 64],
)
def test_native_frontend_needs_exact_immutable_approval(tmp_path, target):
    root = source_task(tmp_path, approved=False)
    recipe = root / "environment/Dockerfile"
    recipe.write_text("# syntax=docker/dockerfile:1.6\nFROM alpine:3.22\n")
    original = recipe.read_bytes()
    images = {"alpine:3.22": BASE}
    if target is not None:
        images["docker/dockerfile:1.6"] = target
    approve(root, images)
    sources = inspect_image_sources(root)
    if target is None or "@sha256:" not in target:
        with pytest.raises(ImageSourceError):
            approved_source_images(root, sources)
    else:
        assert approved_source_images(root, sources) == images
        policy = build_source_policy(images, [])
        assert any(
            rule.get("updates", {}).get("identifier") == "docker-image://" + target
            for rule in policy["rules"]
        )
    assert recipe.read_bytes() == original


def test_frontend_build_arg_cannot_override_reviewed_directive(tmp_path):
    root = source_task(tmp_path)
    (root / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    build:\n      context: .\n"
        "      args:\n        BUILDKIT_SYNTAX: evil/frontend:latest\n"
    )
    with pytest.raises(ImageSourceError, match="frontends are not supported"):
        approved_source_images(root, inspect_image_sources(root))


@pytest.mark.parametrize("frontend_approved", [False, True])
def test_frontend_alias_requires_remote_approval_without_losing_local_order(
    tmp_path, frontend_approved
):
    root = source_task(tmp_path, approved=False)
    task = root / "task.toml"
    task.write_text(task.read_text().replace("task-base:1", "docker/dockerfile:1.6"))
    (root / "environment/Dockerfile").write_text(
        "# syntax=docker/dockerfile:1.6\nFROM alpine:3.22\n"
    )
    (root / "tests/Dockerfile").write_text("FROM docker/dockerfile:1.6\n")
    images = {"alpine:3.22": BASE}
    if frontend_approved:
        images["docker/dockerfile:1.6"] = (
            "docker.io/docker/dockerfile@sha256:" + "b" * 64
        )
    approve(root, images)
    sources = inspect_image_sources(root)
    assert sources.base_images == ("alpine:3.22", "docker/dockerfile:1.6")
    assert [r.key for r in sources.ordered("tests")] == [
        "environment/main",
        "tests/main",
    ]
    if frontend_approved:
        assert approved_source_images(root, sources) == images
    else:
        with pytest.raises(ImageSourceError, match="missing=.*docker/dockerfile"):
            approved_source_images(root, sources)


@pytest.mark.parametrize("host", ["docker.io", "index.docker.io"])
@pytest.mark.parametrize("key", ["docker.io", "index.docker.io"])
def test_registry_mirror_preserves_approved_digest_and_alias(host, key):
    """Docker Hub namespaces resolve to our registry without changing content."""
    from ge_core.harbor.source_approval import mirror_source_images

    prefix = "us-east1-docker.pkg.dev/project/mirror"
    original = {
        "base:1": host + "/library/node@sha256:" + "b" * 64,
        "tool:1": "ghcr.io/org/tool@sha256:" + "c" * 64,
    }
    selected = mirror_source_images(original, {key: prefix})
    assert selected == {
        "base:1": prefix + "/library/node@sha256:" + "b" * 64,
        "tool:1": original["tool:1"],
    }
    assert approved_mirrors(original, selected) == selected
    assert mirror_source_images(original, {}) == original


@pytest.mark.parametrize("prefix", ["", "/", " ", "https://bad/path"])
def test_registry_mirror_rejects_invalid_target(prefix):
    """An operator typo refuses resolution rather than weakening approvals."""
    from ge_core.harbor.source_approval import mirror_source_images

    with pytest.raises(ImageSourceError):
        mirror_source_images({"base": BASE}, {"docker.io": prefix})


@pytest.mark.parametrize(
    "host", ["", "docker.io/library", "https://docker.io", "docker"]
)
def test_registry_mirror_rejects_invalid_host_key(host):
    """Malformed host keys cannot silently bypass the selected mirror."""
    from ge_core.harbor.source_approval import mirror_source_images

    with pytest.raises(ImageSourceError):
        mirror_source_images({"base": BASE}, {host: "mirror.example/cache"})


def test_registry_mirror_refuses_conflicting_host_aliases():
    """Equivalent registry keys cannot select different copies by dictionary order."""
    from ge_core.harbor.source_approval import mirror_source_images

    with pytest.raises(ImageSourceError, match="conflicting mirrors"):
        mirror_source_images(
            {"base": BASE},
            {
                "docker.io": "mirror.example/one",
                "index.docker.io": "mirror.example/two",
            },
        )
