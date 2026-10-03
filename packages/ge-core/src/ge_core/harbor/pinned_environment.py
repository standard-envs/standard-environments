"""Harbor's Docker environment for the local lane, with every frozen image alias
pinned to its digest so a tag moved in the shared daemon is never read."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from harbor.environments.base import ExecResult
from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import EnvironmentConfig


def effective_services(output: str) -> dict[str, Any]:
    """The services in `docker compose config --format json` output. Harbor returns
    stderr with stdout, so Compose's warnings come before the model."""
    for start in re.finditer(r"^\{", output, re.MULTILINE):
        try:
            model, _ = json.JSONDecoder().raw_decode(output, start.start())
        except ValueError:
            continue
        if isinstance(model, dict) and isinstance(model.get("services"), dict):
            return model["services"]
    raise RuntimeError(
        "docker compose config printed no service model; "
        "the job's frozen images cannot be pinned"
    )


def pin_overlay(
    aliases: Mapping[str, str], services: Mapping[str, Any]
) -> dict[str, Any]:
    """A Compose overlay over Compose's own resolved *services*: each alias as a
    named build context wherever a service builds, and as the image elsewhere."""
    contexts = {
        alias: f"docker-image://{ref}" for alias, ref in sorted(aliases.items())
    }
    declared = [service for service in services.values() if isinstance(service, dict)]
    # With `build`, `image` is the tag Compose writes: a digest is refused there,
    # and a service that only names that tag is running this job's own build.
    built = {
        service["image"]
        for service in declared
        if service.get("build") is not None and isinstance(service.get("image"), str)
    }
    pinned: dict[str, dict[str, Any]] = {}
    for name, service in services.items():
        if not isinstance(service, dict) or not aliases:
            continue
        image = service.get("image")
        if (build := service.get("build")) is not None:
            # A name the task gives a context of its own never reads the daemon's tag.
            own = build.get("additional_contexts") if isinstance(build, dict) else None
            open_names = {
                alias: context
                for alias, context in contexts.items()
                if not isinstance(own, dict) or alias not in own
            }
            if open_names:
                pinned[name] = {"build": {"additional_contexts": open_names}}
        elif isinstance(image, str) and image in aliases and image not in built:
            pinned[name] = {"image": aliases[image]}
    return {"services": pinned} if pinned else {}


class PinnedDockerEnvironment(DockerEnvironment):
    """`DockerEnvironment` whose builds and services use the job's frozen digests."""

    task_env_config: EnvironmentConfig
    _pin_overlay: Path | None = None
    _pin_pending = False

    def __init__(
        self, *args: Any, frozen_images: dict[str, str] | None = None, **kwargs: Any
    ) -> None:
        """`frozen_images` is the job's `alias -> repository@digest` map."""
        super().__init__(*args, **kwargs)
        frozen = frozen_images or {}
        self._aliases = {alias: ref for alias, ref in frozen.items() if alias != ref}

    @property
    def _docker_compose_paths(self) -> list[Path]:
        """Harbor's compose files, then the pin overlay so no task file overrides it."""
        paths = super()._docker_compose_paths
        return [*paths, self._pin_overlay] if self._pin_overlay else paths

    async def _run_docker_compose_command(
        self, command: list[str], *args: Any, **kwargs: Any
    ) -> ExecResult:
        """Write the pin overlay before a start's first compose command. Harbor
        ignores a failed `down`, so the pin stays pending until it is written."""
        if self._pin_pending:
            resolved = await super()._run_docker_compose_command(
                ["config", "--format", "json"], timeout_sec=120
            )
            overlay = pin_overlay(
                self._aliases, effective_services(resolved.stdout or "")
            )
            if overlay:
                role = self.environment_dir.name
                path = self.trial_paths.trial_dir / f"pinned-images-{role}.json"
                path.write_text(json.dumps(overlay, indent=1, sort_keys=True))
                self._pin_overlay = path
            self._pin_pending = False
        return await super()._run_docker_compose_command(command, *args, **kwargs)

    async def start(self, force_build: bool) -> None:
        """Pin the prebuilt image, then start as Harbor does; the overlay follows
        from the model Compose resolves once Harbor has written its own files."""
        image = self.task_env_config.docker_image
        if image in self._aliases:
            pinned = self._aliases[image]
            self.task_env_config = self.task_env_config.model_copy(
                update={"docker_image": pinned}
            )
            self._env_vars.prebuilt_image_name = pinned
        self._pin_overlay = None
        self._pin_pending = bool(self._aliases)
        await super().start(force_build)
