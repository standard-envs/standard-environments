"""Harbor Docker environment with opt-in, task-scoped source image preparation."""

from __future__ import annotations

import asyncio
import json
import logging
import tomllib
from pathlib import Path

from harbor.models.task.config import EnvironmentConfig

from ge_core.harbor.guarded_environment import (
    GuardedDockerEnvironment,
    task_environment_root,
)
from ge_core.harbor.image_build import TaskImageBuilder, make_task_image_builder
from ge_core.harbor.image_sources import ImageSources, inspect_image_sources


def source_build_clock(
    root: Path, role: str, sources: ImageSources, own_sec: float
) -> float:
    """A role's build clock: a verifier recipe FROM the task image rebuilds that
    image first, in the same build, so it gets the task's clock on top of its own."""
    if role == "environment" or not any(
        recipe.role == "environment" for recipe in sources.ordered(role)
    ):
        return own_sec
    raw = tomllib.loads((root / "task.toml").read_text(encoding="utf-8"))
    environment = EnvironmentConfig.model_validate(raw.get("environment") or {})
    return own_sec + environment.build_timeout_sec


def task_build_role(environment_dir: Path) -> tuple[Path, str]:
    """The task folder and build role of a directory Harbor starts: `environment`,
    `tests`, or a step's own verifier folder `steps/<name>/tests`."""
    return task_environment_root(environment_dir)


class SourceDockerEnvironment(GuardedDockerEnvironment):
    """Build admitted task recipes before starting guarded Docker environments."""

    task_env_config: EnvironmentConfig
    _source_builder: TaskImageBuilder | None = None
    _source_overlay: Path | None = None

    def __init__(
        self,
        *args,
        source_build_state: str | None = None,
        source_build_images: dict[str, str] | None = None,
        source_build_registry_hosts: list[str] | None = None,
        source_build_gcp_registry_host: str | None = None,
        source_build_registry_token_path: str | None = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self._source_state = Path(source_build_state) if source_build_state else None
        self._source_registry_hosts = tuple(source_build_registry_hosts or ())
        self._source_gcp_registry_host = source_build_gcp_registry_host
        self._source_registry_token_path = source_build_registry_token_path
        self._source_images = source_build_images

    @property
    def _docker_compose_paths(self) -> list[Path]:
        paths = super()._docker_compose_paths
        return [*paths, self._source_overlay] if self._source_overlay else paths

    async def start(self, force_build: bool) -> None:
        """Validate authored Compose before source builds and environment startup."""
        with self._noted_start():
            await self._start_from_sources(force_build)

    async def _start_from_sources(self, force_build: bool) -> None:
        """Build the role's recipes, if it has any, then start on their images."""
        # Review 4404991856: this check precedes builds; Guarded start checks again
        # after the awaited build because authored Compose paths remain live.
        await asyncio.to_thread(self._validate_task_compose)
        root, role = task_build_role(self.environment_dir)
        if not (root / "task.toml").is_file():
            await super().start(force_build)
            return
        # Finding shown invalid (headless review, 2026-11-10): `_validate_task_compose`
        # above already reads this tree in a worker thread; this read adds no new race.
        sources = await asyncio.to_thread(inspect_image_sources, root)
        if sources is None or (
            not sources.ordered(role)
            and not any(key.startswith(role + "/") for key in sources.image_services)
        ):
            await super().start(force_build)
            return
        self._source_builder = builder = await make_task_image_builder(
            TaskImageBuilder,
            sources,
            role,
            self.trial_paths.trial_dir / f"image-build-{role.replace('/', '-')}.jsonl",
            state=self._source_state,
            registry_images=self._source_images,
            cpus=self._effective_cpus,
            memory_mb=self._effective_memory_mb,
            registry_hosts=self._source_registry_hosts,
            gcp_registry_host=self._source_gcp_registry_host,
            registry_token_path=self._source_registry_token_path,
        )
        try:
            clock = await asyncio.to_thread(
                source_build_clock,
                root,
                role,
                sources,
                self.task_env_config.build_timeout_sec,
            )
            images = await builder.build(clock)
            overlay = builder.root / "compose-images.yaml"
            overlay.write_text(
                "services:\n"
                + "".join(
                    f"  {json.dumps(service)}:\n    image: {json.dumps(image)}\n"
                    "    build: !reset null\n    pull_policy: never\n"
                    for service, image in images.items()
                )
            )
            self._source_overlay = overlay
            if "main" in images:
                self.task_env_config = self.task_env_config.model_copy(
                    update={"docker_image": images["main"]}
                )
                self._env_vars.prebuilt_image_name = images["main"]
            await super().start(force_build=False)
        except BaseException:
            try:
                await asyncio.shield(self.stop(delete=True))
            except Exception:
                logging.getLogger(__name__).exception("source image cleanup failed")
            raise

    async def stop(self, delete: bool) -> None:
        try:
            await super().stop(delete=True if self._source_builder else delete)
        finally:
            if self._source_builder:
                await asyncio.shield(self._source_builder.close())
                self._source_builder = None
                self._source_overlay = None
