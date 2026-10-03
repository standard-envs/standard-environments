"""Stage a job's frozen central-registry images into the local Docker daemon
before Harbor starts, so a bare `docker_image` tag never falls back to Docker Hub."""

from __future__ import annotations

import json
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ge_core.harbor.image_sources import ImageSourceError
from ge_core.harbor.source_approval import normalized_image
from ge_core.models.sandbox_images import (
    CENTRAL_REGISTRY_PLATFORM,
    CENTRAL_REPOSITORY,
    require_registry_digest,
)

Runner = Callable[..., subprocess.CompletedProcess[str]]


class LocalImageUnavailable(RuntimeError):
    """The daemon lacks a frozen image and it could not be staged from the registry."""


def _verb(argv: Sequence[str]) -> str:
    rest = [a for a in argv[1:] if a != "--config"]
    return rest[1] if argv[1] == "--config" and len(rest) > 1 else rest[0]


def _run(
    argv: Sequence[str], *, run: Runner, timeout: float, input: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Every Docker failure mode is one worker-classified `LocalImageUnavailable`,
    so a stalled pull or a missing binary never nacks as retryable transport."""
    try:
        return run(
            list(argv),
            input=input,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise LocalImageUnavailable(
            f"docker {_verb(argv)} timed out after {timeout:g}s: {argv[-1]}"
        ) from exc
    except OSError as exc:
        raise LocalImageUnavailable(
            f"docker {_verb(argv)} could not run: {exc}"
        ) from exc


def _login(docker: list[str], *, host: str, token_path: Path, run: Runner) -> None:
    """Worker-owned registry login into a private config dir; tasks never see it."""
    try:
        token = token_path.read_text().strip()
    except OSError as exc:
        raise LocalImageUnavailable(f"registry token unreadable: {exc}") from exc
    result = _run(
        [*docker, "login", "--username", "oauth2accesstoken", "--password-stdin", host],
        run=run,
        timeout=60,
        input=token,
    )
    if result.returncode != 0:
        raise LocalImageUnavailable(
            f"registry login to {host} failed: {result.stderr.strip()}"
        )


def _present(local: str, remote: str, *, run: Runner) -> bool:
    """The local tag already is the frozen `repository@digest`, for the runner
    platform; the pinned environment starts that exact reference."""
    inspected = _run(
        [
            "docker",
            "image",
            "inspect",
            local,
            "--format",
            "{{.Os}}/{{.Architecture}} {{json .RepoDigests}}",
        ],
        run=run,
        timeout=60,
    )
    platform, _, recorded = inspected.stdout.strip().partition(" ")
    try:
        carried = {normalized_image(entry) for entry in json.loads(recorded) or []}
        wanted = normalized_image(remote)
    except (ValueError, TypeError, ImageSourceError):
        return False
    return (
        inspected.returncode == 0
        and platform == CENTRAL_REGISTRY_PLATFORM
        and wanted in carried
    )


def stage_local_images(
    images: Mapping[str, str],
    *,
    run: Runner = subprocess.run,
    repository: str = CENTRAL_REPOSITORY,
    registry_host: str | None = None,
    registry_token_path: str | None = None,
) -> list[str]:
    """Pull and tag every `local -> registry@digest` pair the daemon lacks."""
    for remote in images.values():
        try:
            require_registry_digest(remote, repository)
        except ValueError as exc:
            raise LocalImageUnavailable(str(exc)) from exc
    wanted = [
        (local, remote)
        for local, remote in sorted(images.items())
        if not _present(local, remote, run=run)
    ]
    if not wanted:
        return []
    staged: list[str] = []
    with tempfile.TemporaryDirectory(prefix="ge-local-registry-") as config_dir:
        docker = ["docker"]
        token = Path(registry_token_path) if registry_token_path else None
        if registry_host and token is not None and token.is_file():
            docker = ["docker", "--config", config_dir]
            _login(docker, host=registry_host, token_path=token, run=run)
        for local, remote in wanted:
            pulled = _run(
                [
                    *docker,
                    "pull",
                    "--quiet",
                    "--platform",
                    CENTRAL_REGISTRY_PLATFORM,
                    remote,
                ],
                run=run,
                timeout=1800,
            )
            if pulled.returncode != 0:
                detail = (pulled.stderr or pulled.stdout).strip()
                raise LocalImageUnavailable(
                    f"{local}: pull of {remote} from the central registry failed: "
                    f"{detail}"
                )
            tagged = _run([*docker, "tag", remote, local], run=run, timeout=60)
            if tagged.returncode != 0:
                raise LocalImageUnavailable(
                    f"{local}: tagging {remote} failed: {tagged.stderr.strip()}"
                )
            staged.append(local)
    return staged


def frozen_images(environment_kwargs: Mapping[str, Any]) -> dict[str, str]:
    """The `images` mapping a job froze at submit, or empty."""
    images = environment_kwargs.get("images") or {}
    return {str(k): str(v) for k, v in images.items()}


__all__ = ["LocalImageUnavailable", "frozen_images", "stage_local_images"]
