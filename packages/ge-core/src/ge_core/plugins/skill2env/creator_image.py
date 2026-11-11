"""Build the bundled authoring tool on the ordinary execution host."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

from harbor.models.task.config import PackageInfo, TaskConfig

from ge_core.harbor.image_build import TaskImageBuilder, make_task_image_builder
from ge_core.harbor.image_sources import inspect_image_sources
from ge_core.harbor.source_approval import pinned_image
from ge_core.plugins.skill2env._upstream import generator
from ge_core.plugins.skill2env._upstream.task_config import (
    ENVIRONMENT_BUILD_TIMEOUT_SEC,
)
from ge_core.plugins.skill2env.contracts import creator_memory_limit_mb


@asynccontextmanager
async def creator_image(
    work: Path,
    override: str | None,
    *,
    cpus: int,
    memory_mb: int,
    build_allowed_hosts: Sequence[str],
) -> AsyncIterator[str]:
    """Keep the authoring image alive until authoring finishes."""
    if override:
        yield override
        return
    root = work / "creator-image"
    context = root / "environment"
    context.mkdir(parents=True)
    bundled = Path(generator.__file__).parent
    for source, destination in (
        ("generator.Dockerfile", "Dockerfile"),
        ("generator-package.json", "generator-package.json"),
        ("generator-package-lock.json", "generator-package-lock.json"),
    ):
        shutil.copyfile(bundled / source, context / destination)
    metadata = {
        "ge": {
            "image_policy": "on_demand",
            "build_network": {
                "mode": "allowlist" if build_allowed_hosts else "none",
                "allowed_hosts": list(build_allowed_hosts),
            },
        }
    }
    config = TaskConfig(task=PackageInfo(name="skill2env/creator"), metadata=metadata)
    (root / "task.toml").write_text(config.model_dump_toml())
    # Finding shown invalid (headless review, 2026-11-10): every async Compose parse
    # runs in a thread with no size carve-out, as the off-loop AST test requires.
    sources = await asyncio.to_thread(inspect_image_sources, root)
    assert sources is not None
    metadata["ge"]["source_images"] = {
        ref: pinned_image(ref) for ref in sources.base_images
    }
    (root / "task.toml").write_text(
        config.model_copy(update={"metadata": metadata}).model_dump_toml()
    )
    sources = replace(
        sources,
        recipes=tuple(
            replace(recipe, args={"CODEX_VERSION": generator.DEFAULT_CODEX_VERSION})
            for recipe in sources.recipes
        ),
    )
    builder = await make_task_image_builder(
        TaskImageBuilder,
        sources,
        "environment",
        work / "creator-image-build.jsonl",
        state=work / "creator-build-state",
        cpus=cpus,
        memory_mb=creator_memory_limit_mb(memory_mb, 1),
    )
    try:
        images = await builder.build(ENVIRONMENT_BUILD_TIMEOUT_SEC)
        yield images["main"]
    finally:
        await asyncio.shield(builder.close())
