"""A mirrored base with a layer the source mirror cannot serve is fetched from its
approved registry instead (job 0ab9480f, 2026-12-19)."""

from __future__ import annotations

import asyncio
import json

import pytest
from test_image_sources import source_task
from test_source_approval import BASE, approve

from ge_core.harbor import image_build
from ge_core.harbor.image_build import MIRROR_LAYER_LIMIT, TaskImageBuilder
from ge_core.harbor.image_sources import inspect_image_sources

MIRROR = "us-east1-docker.pkg.dev/p/ge-source-mirror/library/alpine@sha256:" + "a" * 64
ARM, AMD = "sha256:" + "c" * 64, "sha256:" + "b" * 64
OVER = MIRROR_LAYER_LIMIT + 1


def _builder(
    tmp_path, monkeypatch, sizes, *, fail=None, aliases=("alpine:3.22",)
) -> tuple[TaskImageBuilder, list[str]]:
    """A builder on an amd64 host whose mirror answers an index of an arm64 and an
    amd64 manifest with largest layers *sizes*; *fail* is raised on index call N."""
    root = source_task(tmp_path / "task", approved=False)
    (root / "environment/Dockerfile").write_text(
        "".join(f"FROM {alias} AS s{n}\n" for n, alias in enumerate(aliases))
        + "".join(
            f"COPY --from=s{n} /etc/os-release /{n}\n" for n in range(len(aliases) - 1)
        )
    )
    approve(root, dict.fromkeys(aliases, BASE))
    builder = TaskImageBuilder(
        inspect_image_sources(root),
        "environment",
        tmp_path / "receipt",
        registry_images=dict.fromkeys(aliases, MIRROR),
    )
    monkeypatch.setattr(image_build, "host_platform", lambda: "linux/amd64")
    index = {
        "manifests": [
            {"digest": ARM, "platform": {"os": "linux", "architecture": "arm64"}},
            {"digest": AMD, "platform": {"os": "linux", "architecture": "amd64"}},
            {"digest": "sha256:" + "d" * 64, "platform": {"os": "unknown"}},
        ]
    }  # fmt: skip
    calls: list[str] = []

    async def command(*args, **kwargs):
        """Answer `imagetools inspect --raw` like the mirror does."""
        ref = args[-1]
        calls.append(ref)
        if ref == MIRROR:
            if fail and calls.count(MIRROR) == fail[0]:
                raise fail[1]
            return "WARNING: noise\n" + json.dumps(index)
        digest = ref.rsplit("@", 1)[1]
        return json.dumps({"layers": [{"size": 10}, {"size": sizes[digest]}]})

    monkeypatch.setattr(builder, "command", command)
    return builder, calls


@pytest.mark.parametrize("sizes", [{ARM: 10, AMD: OVER}, {ARM: OVER, AMD: 10}])
@pytest.mark.asyncio
async def test_an_oversized_layer_on_any_platform_moves_the_base_upstream(
    tmp_path, monkeypatch, sizes
):
    """The cybench/cybench layer the mirror answered 400 for is pulled from Docker
    Hub, whichever platform a recipe pins, and the daemon may reach Docker Hub."""
    builder, _ = _builder(tmp_path, monkeypatch, sizes)
    try:
        await builder.unmirror_oversized()
        assert builder.registry_images == {"alpine:3.22": BASE}
        assert {"registry-1.docker.io"} <= set(builder.network.policy.allowed_hosts)
        events = [
            json.loads(line) for line in builder.evidence.read_text().splitlines()
        ]
        assert events[-1]["mirror_skipped"] == MIRROR
    finally:
        await builder.close()


@pytest.mark.parametrize(
    "fail",
    [None, (1, image_build.TaskImageBuildError("inspect failed")), (1, TimeoutError())],
)
@pytest.mark.asyncio
async def test_a_servable_or_unreadable_base_stays_on_the_mirror(
    tmp_path, monkeypatch, fail
):
    """Layers within the limit, or a registry that errors or times out, keep the
    mirror and leave the build running."""
    sizes = (
        {ARM: MIRROR_LAYER_LIMIT, AMD: 10} if fail is None else {ARM: OVER, AMD: OVER}
    )
    builder, _ = _builder(tmp_path, monkeypatch, sizes, fail=fail)
    try:
        await builder.unmirror_oversized()
        assert builder.registry_images == {"alpine:3.22": MIRROR}
    finally:
        await builder.close()


@pytest.mark.asyncio
async def test_aliases_of_one_image_are_sized_once_and_move_together(
    tmp_path, monkeypatch
):
    """A second read failing cannot split two aliases of one digest between the
    mirror and upstream, which approved_mirrors refuses as conflicting."""
    builder, calls = _builder(
        tmp_path,
        monkeypatch,
        {ARM: OVER, AMD: OVER},
        fail=(2, image_build.TaskImageBuildError("inspect failed")),
        aliases=("alpine:3.22", "alpine:3"),
    )
    try:
        await builder.unmirror_oversized()
        assert set(builder.registry_images.values()) == {BASE}
        assert calls.count(MIRROR) == 1
    finally:
        await builder.close()


@pytest.mark.asyncio
async def test_a_stalled_size_read_keeps_the_mirror_and_the_build_deadline(
    tmp_path, monkeypatch
):
    """A manifest read that outlasts the build's own deadline keeps the mirror and
    leaves that deadline to the build, instead of failing it as a setup timeout."""
    builder, _ = _builder(tmp_path, monkeypatch, {ARM: OVER, AMD: OVER})
    started = []

    async def stall(*args, **kwargs):
        """Hang like a registry that never answers, until the probe's own timeout."""
        if "imagetools" not in args:
            return ""
        await asyncio.sleep(0.2)
        raise TimeoutError

    async def start(command):
        """Stand in for the build network; reaching it means the deadline survived."""
        started.append(True)
        raise RuntimeError("stop after setup began")

    monkeypatch.setattr(builder, "command", stall)
    monkeypatch.setattr(builder.network, "start", start)
    try:
        with pytest.raises(image_build.TaskImageBuildSetupError) as raised:
            await builder.build(timeout=0.1)
        assert started and "timed out" not in str(raised.value)
        assert builder.registry_images == {"alpine:3.22": MIRROR}
    finally:
        await builder.close()
