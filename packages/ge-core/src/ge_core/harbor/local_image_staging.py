"""Stage a job's frozen digest-pinned images into the local Docker daemon
before Harbor starts, so a bare `docker_image` tag never falls back to Docker Hub."""

from __future__ import annotations

import json
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ge_core.harbor.image_sources import ImageSourceError
from ge_core.harbor.source_approval import image_digest, normalized_image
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


def _inspect(local: str, *, run: Runner) -> subprocess.CompletedProcess[str]:
    """`<os>/<arch> <RepoDigests JSON>` for a local image name."""
    return _run(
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


def _present(local: str, digest: str, *, run: Runner) -> bool:
    """The local tag already is the frozen digest, built for the runner platform."""
    inspected = _inspect(local, run=run)
    return (
        inspected.returncode == 0
        and inspected.stdout.startswith(CENTRAL_REGISTRY_PLATFORM)
        and digest in inspected.stdout
    )


def _is_central(remote: str, repository: str) -> bool:
    """Central refs keep the trusted path; any other ref must be digest-pinned."""
    try:
        require_registry_digest(remote, repository)
        return True
    except ValueError:
        pass
    try:
        image_digest(remote)
    except ImageSourceError as exc:
        raise LocalImageUnavailable(f"image {remote!r} is not digest-pinned") from exc
    return False


def _verify_pulled(local: str, remote: str, *, run: Runner) -> None:
    """Fail closed unless `local` is now `remote`'s exact repository@digest,
    for the runner platform; Docker may record docker.io under a familiar name."""
    inspected = _inspect(local, run=run)
    platform, _, recorded = inspected.stdout.strip().partition(" ")
    try:
        carried = {normalized_image(entry) for entry in json.loads(recorded) or []}
    except (ValueError, TypeError, ImageSourceError):
        carried = set()
    if (
        inspected.returncode != 0
        or platform != CENTRAL_REGISTRY_PLATFORM
        or normalized_image(remote) not in carried
    ):
        found = inspected.stdout.strip() or inspected.stderr.strip()
        raise LocalImageUnavailable(
            f"{local}: pulled image does not carry {remote} ({found})"
        )


def stage_local_images(
    images: Mapping[str, str],
    *,
    run: Runner = subprocess.run,
    repository: str = CENTRAL_REPOSITORY,
    registry_host: str | None = None,
    registry_token_path: str | None = None,
) -> list[str]:
    """Pull and tag every `local -> registry@digest` pair the daemon lacks; a
    non-central pull is verified against its digest before Harbor sees it."""
    central = {remote: _is_central(remote, repository) for remote in images.values()}
    # Review (PR 652): a present image is matched on digest and platform, not
    # repository. A manifest digest fixes the content, so the same digest under
    # another repository is the same image; only a fresh pull is checked by name.
    wanted = [
        (local, remote)
        for local, remote in sorted(images.items())
        if not _present(local, remote.rsplit("@", 1)[1], run=run)
    ]
    if not wanted:
        return []
    staged: list[str] = []
    with tempfile.TemporaryDirectory(prefix="ge-local-registry-") as config_dir:
        docker = ["docker"]
        token = Path(registry_token_path) if registry_token_path else None
        if (
            registry_host
            and token is not None
            and token.is_file()
            and any(central[remote] for _, remote in wanted)
        ):
            docker = ["docker", "--config", config_dir]
            _login(docker, host=registry_host, token_path=token, run=run)
        for local, remote in wanted:
            # The worker's registry token is for the central repository only.
            client = docker if central[remote] else ["docker"]
            pulled = _run(
                [
                    *client,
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
                    f"{local}: pull of {remote} from its registry failed: {detail}"
                )
            # `docker tag` refuses a digest target; a pinned ref is its own name.
            if local != remote:
                tagged = _run([*client, "tag", remote, local], run=run, timeout=60)
                if tagged.returncode != 0:
                    raise LocalImageUnavailable(
                        f"{local}: tagging {remote} failed: {tagged.stderr.strip()}"
                    )
            if not central[remote]:
                _verify_pulled(local, remote, run=run)
            staged.append(local)
    return staged


def frozen_images(environment_kwargs: Mapping[str, Any]) -> dict[str, str]:
    """The `images` mapping a job froze at submit, or empty."""
    images = environment_kwargs.get("images") or {}
    return {str(k): str(v) for k, v in images.items()}


__all__ = ["LocalImageUnavailable", "frozen_images", "stage_local_images"]
