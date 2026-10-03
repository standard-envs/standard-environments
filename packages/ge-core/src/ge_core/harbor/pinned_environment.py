"""Harbor's Docker environment for the local lane, with every frozen image alias
pinned to its digest so a tag moved in the shared daemon is never read."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml
from harbor.environments.definition import should_use_prebuilt_docker_image
from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import EnvironmentConfig


def pin_overlay(
    pins: Mapping[str, str],
    compose_documents: Sequence[Mapping[str, Any]],
    *,
    main_builds: bool,
) -> dict[str, Any]:
    """A Compose overlay naming each alias's digest: a build context for every
    service that builds, and the image itself for a service that names an alias."""
    aliases = {alias: ref for alias, ref in pins.items() if alias != ref}
    contexts = {
        alias: f"docker-image://{ref}" for alias, ref in sorted(aliases.items())
    }
    services: dict[str, dict[str, Any]] = {}
    if aliases and main_builds:
        services["main"] = {"build": {"additional_contexts": contexts}}
    for document in compose_documents:
        declared = document.get("services")
        for name, body in declared.items() if isinstance(declared, dict) else ():
            if not isinstance(body, dict):
                continue
            if aliases and body.get("build"):
                services.setdefault(str(name), {})["build"] = {
                    "additional_contexts": contexts
                }
            image = body.get("image")
            if isinstance(image, str) and image in aliases:
                services.setdefault(str(name), {})["image"] = aliases[image]
    return {"services": services} if services else {}


class PinnedDockerEnvironment(DockerEnvironment):
    """`DockerEnvironment` whose builds and services use the job's frozen digests."""

    task_env_config: EnvironmentConfig
    _pin_overlay: Path | None = None

    def __init__(
        self, *args: Any, frozen_images: dict[str, str] | None = None, **kwargs: Any
    ) -> None:
        """`frozen_images` is the job's `alias -> repository@digest` map."""
        super().__init__(*args, **kwargs)
        self._pins = dict(frozen_images or {})

    @property
    def _docker_compose_paths(self) -> list[Path]:
        """Harbor's compose files, then the pin overlay so no task file overrides it."""
        paths = super()._docker_compose_paths
        return [*paths, self._pin_overlay] if self._pin_overlay else paths

    def _task_compose_documents(self) -> list[Mapping[str, Any]]:
        """The task's own compose files, parsed; an unreadable one pins nothing."""
        documents: list[Mapping[str, Any]] = []
        candidates = [
            self._environment_docker_compose_path,
            *self.extra_docker_compose_paths,
        ]
        for path in candidates:
            try:
                document = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError):
                continue
            if isinstance(document, dict):
                documents.append(document)
        return documents

    async def start(self, force_build: bool) -> None:
        """Pin the prebuilt image and write the overlay, then start as Harbor does."""
        image = self.task_env_config.docker_image
        if image in self._pins and self._pins[image] != image:
            pinned = self._pins[image]
            self.task_env_config = self.task_env_config.model_copy(
                update={"docker_image": pinned}
            )
            self._env_vars.prebuilt_image_name = pinned
        overlay = pin_overlay(
            self._pins,
            self._task_compose_documents(),
            main_builds=not should_use_prebuilt_docker_image(
                self.environment_dir,
                docker_image=self.task_env_config.docker_image,
                force_build=force_build,
            ),
        )
        if overlay:
            role = self.environment_dir.name
            path = self.trial_paths.trial_dir / f"pinned-images-{role}.json"
            path.write_text(json.dumps(overlay, indent=1, sort_keys=True))
            self._pin_overlay = path
        await super().start(force_build)
