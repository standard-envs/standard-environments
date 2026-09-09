"""Derive task-owned prebuilt images without executing task code."""

import stat
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import yaml

from ge_core.harbor.native_launch import NativeLaunchRefused, validate_native_images


def _read_control(root: Path, relative: str, *, optional: bool = False) -> str | None:
    path = root / relative
    for part in (path, *path.parents):
        if part.is_symlink():
            raise NativeLaunchRefused("native task control files cannot use symlinks")
        if part == root:
            break
    try:
        mode = path.stat()
    except FileNotFoundError:
        if optional:
            return None
        raise NativeLaunchRefused(f"native task is missing {relative}") from None
    if not stat.S_ISREG(mode.st_mode) or mode.st_size > 1024 * 1024:
        raise NativeLaunchRefused(
            "native task control file is not a bounded regular file"
        )
    return path.read_text(encoding="utf-8")


class _UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(key, deep=deep) for key, _ in node.value]
        if any(not isinstance(key, str) for key in keys) or len(set(keys)) != len(keys):
            raise NativeLaunchRefused("native task compose has ambiguous mapping keys")
        return super().construct_mapping(node, deep=deep)


def _table(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise NativeLaunchRefused("native task environment declarations must be tables")
    return value


def _phase_images(
    read: Callable[[str], str | None],
    directory: str,
    config: dict[str, Any],
    *,
    label: str,
) -> dict[str, str]:
    if config.get("extra_docker_compose_paths"):
        raise NativeLaunchRefused("native task extra compose files are unsupported")
    if read(f"{directory}/docker-compose.yml") is not None:
        raise NativeLaunchRefused("native task uses unsupported compose filename")
    prebuilt = config.get("docker_image")
    images = {label: prebuilt} if isinstance(prebuilt, str) and prebuilt else {}
    text = read(f"{directory}/docker-compose.yaml")
    if text is not None:
        document = yaml.load(text, Loader=_UniqueLoader)
        if not isinstance(document, dict) or "include" in document:
            raise NativeLaunchRefused("native task compose includes are unsupported")
        services = document.get("services")
        if not isinstance(services, dict):
            raise NativeLaunchRefused("native task compose services must be a mapping")
        for name, service in services.items():
            if not isinstance(service, dict) or {"build", "extends"} & service.keys():
                raise NativeLaunchRefused(
                    "native task compose requires explicit prebuilt images"
                )
            key = (
                label
                if name == "main"
                else f"{directory if label == 'main' else label}/{name}"
            )
            image = service.get("image", images.get(key))
            if image == "${PREBUILT_IMAGE_NAME}":
                image = prebuilt
            if not isinstance(image, str) or not image or "$" in image:
                raise NativeLaunchRefused("native task compose image is unresolved")
            images[key] = image
    if label not in images:
        raise NativeLaunchRefused(f"native task {label} requires a prebuilt image")
    return images


def native_task_images(root: Path) -> tuple[tuple[str, str], ...]:
    """Account for prebuilt main, separate verifier and task Compose overrides."""
    return _native_task_images(
        lambda relative: _read_control(root, relative, optional=True)
    )


def native_task_images_from_files(
    files: Mapping[str, bytes],
) -> tuple[tuple[str, str], ...]:
    """Inspect bounded task controls supplied by a verified CAS manifest."""

    def read(relative: str) -> str | None:
        payload = files.get(relative)
        if payload is None:
            return None
        if len(payload) > 1024 * 1024:
            raise NativeLaunchRefused("native task control file exceeds size limit")
        return payload.decode("utf-8")

    return _native_task_images(read)


def _native_task_images(
    read: Callable[[str], str | None],
) -> tuple[tuple[str, str], ...]:
    try:
        text = read("task.toml")
        if text is None:
            raise NativeLaunchRefused("native task is missing task.toml")
        raw = tomllib.loads(text)
        images = _phase_images(
            read, "environment", _table(raw.get("environment")), label="main"
        )
        verifier = _table(raw.get("verifier"))
        if verifier.get("environment_mode") not in {None, "shared", "separate"}:
            raise NativeLaunchRefused("native task verifier mode is unsupported")
        if (
            verifier.get("environment_mode") == "separate"
            or verifier.get("environment") is not None
        ):
            images.update(
                _phase_images(
                    read, "tests", _table(verifier.get("environment")), label="verifier"
                )
            )
        return validate_native_images(tuple(images.items()))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise NativeLaunchRefused(f"native task image contract refused: {exc}") from exc
