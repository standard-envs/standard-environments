"""Harbor Docker environment with opt-in, task-scoped source image preparation."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import EnvironmentConfig

from ge_core.harbor.compose_networks import validate_compose_networks
from ge_core.harbor.image_build import TaskImageBuilder
from ge_core.harbor.image_sources import inspect_image_sources


def task_build_role(environment_dir: Path) -> tuple[Path, str]:
    """The task folder and build role of a directory Harbor starts: `environment`,
    `tests`, or a step's own verifier folder `steps/<name>/tests`."""
    if environment_dir.parent.parent.name == "steps":
        root = environment_dir.parent.parent.parent
        return root, environment_dir.relative_to(root).as_posix()
    return environment_dir.parent, environment_dir.name


class SourceDockerEnvironment(DockerEnvironment):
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
        # Only the files Harbor loads meet its egress sidecar; admission agrees.
        loaded = {
            self._environment_docker_compose_path,
            *self.extra_docker_compose_paths,
        }
        for path in [
            self.environment_dir / "docker-compose.yaml",
            self.environment_dir / "docker-compose.yml",
            *self.extra_docker_compose_paths,
        ]:
            validate_compose_networks(
                path, egress_controlled=self._enable_egress_control and path in loaded
            )
        root, role = task_build_role(self.environment_dir)
        if not (root / "task.toml").is_file():
            await super().start(force_build)
            return
        sources = inspect_image_sources(root)
        if sources is None or (
            not sources.ordered(role)
            and not any(key.startswith(role + "/") for key in sources.image_services)
        ):
            await super().start(force_build)
            return
        self._source_builder = builder = TaskImageBuilder(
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
            images = await builder.build(self.task_env_config.build_timeout_sec)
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
