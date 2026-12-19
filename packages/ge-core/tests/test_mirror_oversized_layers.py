"""A mirrored base with a layer the source mirror cannot serve is fetched from its
approved registry instead (job 0ab9480f, 2026-12-19)."""

from __future__ import annotations

import json

import pytest
from test_image_sources import source_task
from test_source_approval import BASE, approve

from ge_core.harbor import image_build
from ge_core.harbor.image_build import MIRROR_LAYER_LIMIT, TaskImageBuilder
from ge_core.harbor.image_sources import inspect_image_sources

MIRROR = "us-east1-docker.pkg.dev/p/ge-source-mirror/library/alpine@sha256:" + "a" * 64
CHILD = "sha256:" + "b" * 64


def _builder(tmp_path, monkeypatch, largest: int | None) -> TaskImageBuilder:
    """A builder whose mirror answers an index, then a linux/amd64 manifest whose
    largest layer is *largest* bytes (None: the registry refuses)."""
    root = source_task(tmp_path / "task", approved=False)
    (root / "environment/Dockerfile").write_text("FROM alpine:3.22\n")
    approve(root, {"alpine:3.22": BASE})
    builder = TaskImageBuilder(
        inspect_image_sources(root),
        "environment",
        tmp_path / "receipt",
        registry_images={"alpine:3.22": MIRROR},
    )
    monkeypatch.setattr(image_build, "host_platform", lambda: "linux/amd64")
    arm = {"os": "linux", "architecture": "arm64"}
    amd = {"os": "linux", "architecture": "amd64"}
    index = {
        "manifests": [
            {"digest": "sha256:" + "c" * 64, "platform": arm},
            {"digest": CHILD, "platform": amd},
        ]
    }

    async def command(*args, **kwargs):
        """Answer `imagetools inspect --raw` like the mirror does."""
        if largest is None:
            raise image_build.TaskImageBuildError("inspect failed")
        if args[-1] == MIRROR:
            return "WARNING: noise\n" + json.dumps(index)
        assert args[-1].endswith("@" + CHILD)
        return json.dumps({"layers": [{"size": 10}, {"size": largest}]})

    monkeypatch.setattr(builder, "command", command)
    return builder


@pytest.mark.asyncio
async def test_an_oversized_layer_moves_the_base_to_its_approved_registry(
    tmp_path, monkeypatch
):
    """The cybench/cybench layer the mirror answered 400 for is pulled from Docker
    Hub, and the daemon may reach Docker Hub for it."""
    builder = _builder(tmp_path, monkeypatch, MIRROR_LAYER_LIMIT + 1)
    try:
        await builder.unmirror_oversized()
        assert builder.registry_images == {"alpine:3.22": BASE}
        assert "registry-1.docker.io" in builder.network.policy.allowed_hosts
        events = [
            json.loads(line) for line in builder.evidence.read_text().splitlines()
        ]
        assert events[-1]["mirror_skipped"] == MIRROR
    finally:
        await builder.close()


@pytest.mark.parametrize("largest", [MIRROR_LAYER_LIMIT, None])
@pytest.mark.asyncio
async def test_a_servable_or_unreadable_base_stays_on_the_mirror(
    tmp_path, monkeypatch, largest
):
    """A layer within the limit, or a size the registry cannot give, stays mirrored."""
    builder = _builder(tmp_path, monkeypatch, largest)
    try:
        await builder.unmirror_oversized()
        assert builder.registry_images == {"alpine:3.22": MIRROR}
    finally:
        await builder.close()
