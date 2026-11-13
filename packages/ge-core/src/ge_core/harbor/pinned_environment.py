"""Harbor's Docker environment for the local lane, with every frozen image alias
pinned to its digest so a tag moved in the shared daemon is never read."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from harbor.environments.base import ExecResult
from harbor.models.task.config import EnvironmentConfig

from ge_core.harbor.guarded_environment import GuardedDockerEnvironment
from ge_core.harbor.local_image_staging import (
    ImagePlatformUnavailable,
    emulation_notice,
    host_platform,
    local_image_platforms,
    platform_os_arch,
    validate_digest_aliases,
)

logger = logging.getLogger(__name__)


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


_IMAGE_CONTEXT = "docker-image://"


def _build_contexts(
    build: Any, aliases: Mapping[str, str], tags: Mapping[str, str]
) -> dict[str, str]:
    """The named contexts one build needs pinned: each alias the task gives no
    context of its own, and any context of its own that is itself an alias's tag."""
    declared = build.get("additional_contexts") if isinstance(build, dict) else None
    own: dict[Any, Any] = declared if isinstance(declared, dict) else {}
    found = {
        alias: _IMAGE_CONTEXT + ref
        for alias, ref in sorted(aliases.items())
        if alias not in own
    }
    for name, value in own.items():
        if isinstance(value, str) and value.startswith(_IMAGE_CONTEXT):
            tag = value.removeprefix(_IMAGE_CONTEXT)
            if tag in tags:
                found[name] = _IMAGE_CONTEXT + tags[tag]
    return found


def _image_mounts(service: Mapping[str, Any], tags: Mapping[str, str]) -> list[Any]:
    """The service's `type: image` mounts of an alias, repeated with the digest;
    Compose merges volumes by target, so each replaces the task's entry."""
    volumes = service.get("volumes")
    return [
        entry | {"source": tags[entry["source"]]}
        for entry in (volumes if isinstance(volumes, list) else [])
        if isinstance(entry, dict)
        and entry.get("type") == "image"
        and isinstance(entry.get("source"), str)
        and entry["source"] in tags
    ]


def _consumed(build: Any, contexts: Mapping[str, str]) -> set[str]:
    """The refs among a build's pinned *contexts* its Dockerfile names; every ref
    when the Dockerfile cannot be read, so a platform is never dropped."""
    refs = {ref.removeprefix(_IMAGE_CONTEXT) for ref in contexts.values()}
    if not isinstance(build, dict):
        return refs
    text = build.get("dockerfile_inline")
    if not isinstance(text, str):
        try:
            context = Path(str(build.get("context", ".")))
            text = (context / str(build.get("dockerfile", "Dockerfile"))).read_text(
                errors="replace"
            )
        except OSError:
            return refs
    args = build.get("args")
    for arg, value in (args if isinstance(args, dict) else {}).items():
        # An argument counts only where it selects an image: FROM or `--from=`.
        name = re.escape(str(arg))
        use = rf"\$(?:\{{{name}(?:[:\-][^}}]*)?\}}|{name}\b)"
        selects = [
            line
            for line in text.splitlines()
            if re.match(r"\s*FROM\b", line, re.I) or "--from=" in line.lower()
        ]
        if any(re.search(use, line) for line in selects):
            text += f"\n{value}"
    return {
        ref.removeprefix(_IMAGE_CONTEXT)
        for name, ref in contexts.items()
        if re.search(rf"(?<![\w./:@-]){re.escape(name)}(?![\w./:@-])", text)
    }


def _service_platform(
    name: str, refs: set[str], platforms: Mapping[str, str]
) -> str | None:
    """The one non-native platform the images a service builds from or runs need.
    Compose's `platform` sets both the build and the run platform."""
    needed = {platforms[ref] for ref in refs if ref in platforms}
    if len(needed) > 1:
        raise ImagePlatformUnavailable(
            f"service {name} uses images for different platforms "
            f"({', '.join(sorted(needed))}); one host cannot run them together"
        )
    return next(iter(needed), None)


def pin_overlay(
    aliases: Mapping[str, str],
    services: Mapping[str, Any],
    platforms: Mapping[str, str] | None = None,
    native: str | None = None,
) -> dict[str, Any]:
    """A Compose overlay over resolved *services*: each alias becomes its digest as
    a context, image and mount; *platforms* set `platform` unless it is *native*."""
    validate_digest_aliases(aliases)
    platforms = platforms or {}
    refs = set(aliases.values())
    declared = {
        name: service for name, service in services.items() if isinstance(service, dict)
    }
    # With `build`, `image` is the tag Compose writes: a digest is refused there,
    # and whatever else names that tag is using this job's own build.
    built = {
        service.get("image")
        for service in declared.values()
        if service.get("build") is not None and isinstance(service.get("image"), str)
    }
    tags = {alias: ref for alias, ref in aliases.items() if alias not in built}
    pinned: dict[str, dict[str, Any]] = {}
    for name, service in declared.items():
        pin: dict[str, Any] = {}
        image = service.get("image")
        if (build := service.get("build")) is not None:
            if contexts := _build_contexts(build, aliases, tags):
                pin["build"] = {"additional_contexts": contexts}
        elif isinstance(image, str) and image in tags:
            pin["image"] = tags[image]
        if mounts := _image_mounts(service, tags):
            pin["volumes"] = mounts
        used = {image} if isinstance(image, str) and image in refs else set()
        if "image" in pin:
            used.add(pin["image"])
        if "build" in pin:
            used |= _consumed(build, pin["build"]["additional_contexts"])
        platform = _service_platform(name, used, platforms)
        declared_platform = service.get("platform")
        if (
            platform
            and isinstance(declared_platform, str)
            and platform_os_arch(declared_platform) != platform
        ):
            raise ImagePlatformUnavailable(
                f"service {name} declares platform {declared_platform} but its "
                f"image is staged as {platform}"
            )
        if platform and platform != native:
            pin["platform"] = platform
        if pin:
            pinned[name] = pin
    return {"services": pinned} if pinned else {}


class PinnedDockerEnvironment(GuardedDockerEnvironment):
    """`DockerEnvironment` whose builds and services use the job's frozen digests."""

    task_env_config: EnvironmentConfig
    _pin_overlay: Path | None = None
    _pin_pending = False

    def __init__(
        self, *args: Any, frozen_images: dict[str, str] | None = None, **kwargs: Any
    ) -> None:
        """`frozen_images` is the job's `alias -> repository@digest` map."""
        frozen = frozen_images or {}
        validate_digest_aliases(frozen)
        super().__init__(*args, **kwargs)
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
            platforms = await asyncio.to_thread(
                local_image_platforms, list(self._aliases.values())
            )
            host = await asyncio.to_thread(host_platform)
            for ref, platform in platforms.items():
                if platform != host:
                    logger.warning(emulation_notice(ref, platform, host))
            overlay = pin_overlay(
                self._aliases,
                effective_services(resolved.stdout or ""),
                platforms,
                host,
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
