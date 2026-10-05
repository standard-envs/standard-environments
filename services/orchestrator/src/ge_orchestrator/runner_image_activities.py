"""Prepare runner images on fresh managed workers; sign verified digests locally."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import signal
import tempfile
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

from google.auth.transport.requests import Request
from temporalio import activity
from temporalio.exceptions import ApplicationError

from ge_api.services.temporal_control import dataset_workflow_client
from ge_core.config import get_settings
from ge_core.runner_contract import repo_root
from ge_core.runner_images import (
    RunnerImagePublication,
    RunnerImageRequest,
    repository_of,
    verify_image,
)
from ge_core.runner_publications import (
    public_key,
    publication_authority,
    sign_publication,
    signing_key,
    verify_publication,
)

from .runner_build_executor import remote_build
from .runner_cloud_build import controller_credentials


async def command(
    argv: list[str], *, cwd: Path, env: dict[str, str]
) -> tuple[int, str, str]:
    """Heartbeat while subprocesses run; cancellation kills their entire group."""
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    task = asyncio.create_task(process.communicate())
    try:
        while not task.done():
            activity.heartbeat(argv[0])
            await asyncio.wait({task}, timeout=10)
        out, err = await task
        return (
            process.returncode or 0,
            out.decode(errors="replace"),
            err.decode(errors="replace"),
        )
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


class RunnerImageActivities:
    """Build execution stays off API and evaluation activity workers."""

    def __init__(self) -> None:
        """Serialize this worker's builds without occupying database connections."""
        self._lock = asyncio.Lock()
        self._publications = dataset_workflow_client(get_settings().temporal)

    async def _inspect(
        self,
        request: RunnerImageRequest,
        reference: str,
        root: Path,
        env: dict[str, str],
        *,
        trusted_only: bool = False,
    ) -> str | None:
        """Authenticate private registry inspection with fresh controller ADC."""
        host = request.repository.split("/", 1)[0]
        if not (urlsplit("//" + host).hostname or "").endswith("-docker.pkg.dev"):
            return await self._inspect_registry(
                request, reference, root, env, trusted_only=trusted_only
            )
        credentials = await asyncio.to_thread(
            controller_credentials, get_settings().runner_publication.cloud_build
        )
        await asyncio.to_thread(credentials.refresh, Request())
        if not isinstance(credentials.token, str) or not credentials.token:
            raise RuntimeError("runner registry authentication returned no token")
        config_root = Path(env.get("DOCKER_CONFIG", str(Path.home() / ".docker")))
        config_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(prefix="inspect-", dir=config_root) as scratch:
            auth = base64.b64encode(
                f"oauth2accesstoken:{credentials.token}".encode()
            ).decode()
            config = Path(scratch) / "config.json"
            with open(
                config, "x", opener=lambda path, flags: os.open(path, flags, 0o600)
            ) as output:
                json.dump({"auths": {host: {"auth": auth}}}, output)
            return await self._inspect_registry(
                request,
                reference,
                root,
                {**env, "DOCKER_CONFIG": scratch},
                trusted_only=trusted_only,
            )

    async def _inspect_registry(
        self,
        request: RunnerImageRequest,
        reference: str,
        root: Path,
        env: dict[str, str],
        *,
        trusted_only: bool = False,
    ) -> str | None:
        """A missing tag needs a build; outages never masquerade as absence."""
        code, out, error = await command(
            [
                "docker",
                "buildx",
                "imagetools",
                "inspect",
                reference,
                "--format",
                "{{json .Manifest}}",
            ],
            cwd=root,
            env=env,
        )
        if code:
            if (
                "manifest unknown" in error.lower()
                or f"{reference}: not found" in error
            ):
                return None
            raise RuntimeError("runner image registry inspection failed")
        digest = json.loads(out).get("digest", "")
        if not isinstance(digest, str) or not re.fullmatch(
            r"sha256:[0-9a-f]{64}", digest
        ):
            raise ValueError("runner manifest has no immutable digest")
        immutable = f"{request.repository}@{digest}"
        if (
            trusted_only
            and await self._publications.runner_publication(
                request.provider, request.repository, request.contract, immutable
            )
            is None
        ):
            return None
        code, out, _ = await command(
            [
                "docker",
                "buildx",
                "imagetools",
                "inspect",
                immutable,
                "--format",
                "{{json .Image}}",
            ],
            cwd=root,
            env=env,
        )
        if code:
            raise RuntimeError("runner image metadata inspection failed")
        # Live buildx inspection of the published linux/amd64 runner returns
        # a flat .Image config, including when .Manifest is an image index.
        verify_image(request, json.loads(out))
        return immutable

    def _authorize_build(self, request: RunnerImageRequest) -> None:
        """Bind requests to this deployment's provider repository and workflow."""
        from ge_core.runner_build_admission import verify_build_admission

        try:
            verify_build_admission(request)
        except ValueError as exc:
            raise ApplicationError(str(exc), non_retryable=True) from exc
        settings = get_settings()
        provider_settings = getattr(settings, request.provider, None)
        references = [getattr(provider_settings, "runner_image", None)]
        repositories = {
            repository_of(reference) for reference in references if reference
        }
        if request.repository not in repositories:
            raise ApplicationError(
                "runner build destination is not the deployment's configured "
                f"{request.provider} repository",
                non_retryable=True,
            )
        if activity.info().workflow_id != request.workflow_id:
            raise ApplicationError(
                "runner build workflow identity differs from its request",
                non_retryable=True,
            )

    async def _acquire(self) -> None:
        """Keep queued build activities alive while another holds the slot."""
        while True:
            activity.heartbeat("waiting for runner build slot")
            try:
                await asyncio.wait_for(self._lock.acquire(), timeout=10)
                return
            except TimeoutError:
                continue

    async def _checkout_source(
        self,
        request: RunnerImageRequest,
        root: Path,
        checkout: Path,
        env: dict[str, str],
    ) -> None:
        """Authorize the deployed revision or merged main before executing source."""
        code, deployed_commit, _ = await command(
            ["git", "rev-parse", "HEAD"], cwd=root, env=env
        )
        if code:
            raise RuntimeError("runner deployed source revision lookup failed")
        code, _, _ = await command(
            [
                "git",
                "clone",
                "--quiet",
                "--shared",
                "--no-checkout",
                str(root),
                str(checkout),
            ],
            cwd=root,
            env=env,
        )
        if code:
            raise RuntimeError("runner snapshot clone failed")
        if deployed_commit.strip() != request.source_commit:
            code, origin, _ = await command(
                ["git", "remote", "get-url", "origin"], cwd=root, env=env
            )
            if code or not origin.strip():
                raise RuntimeError("runner trusted source origin lookup failed")
            approved_main = "refs/ge/runner-authorized-main"
            code, _, _ = await command(
                [
                    "git",
                    "fetch",
                    "--quiet",
                    "--no-tags",
                    origin.strip(),
                    f"+refs/heads/main:{approved_main}",
                ],
                cwd=checkout,
                env=env,
            )
            if code:
                raise RuntimeError("runner trusted main fetch failed")
            code, _, _ = await command(
                [
                    "git",
                    "merge-base",
                    "--is-ancestor",
                    request.source_commit,
                    approved_main,
                ],
                cwd=checkout,
                env=env,
            )
            if code:
                raise ApplicationError(
                    "runner source revision is neither deployed "
                    "nor merged into trusted main",
                    non_retryable=True,
                )
        code, _, _ = await command(
            ["git", "checkout", "--quiet", "--detach", request.source_commit],
            cwd=checkout,
            env=env,
        )
        if code:
            raise ApplicationError(
                "runner source revision is unavailable on the build host",
                non_retryable=True,
            )

    @activity.defn(name="runner_image_prepare")
    async def prepare(self, request: RunnerImageRequest) -> RunnerImagePublication:
        """Publish only verified images from the requester's committed toolchain."""
        root = repo_root()
        if root is None:
            raise ApplicationError(
                "build worker has no repository checkout", non_retryable=True
            )
        self._authorize_build(request)
        env = dict(os.environ)
        env["DOCKER_HOST"] = "unix:///var/run/docker.sock"
        env["DOCKER_CONTEXT"] = "default"
        env.pop("GE_RUNNER_CONTRACT", None)
        env.pop("GE_RUNNER_METADATA", None)
        await self._acquire()
        try:
            self._authorize_build(request)
            try:
                verification = public_key()
                if request.authority != publication_authority(verification):
                    raise ValueError(
                        "runner publication configuration: "
                        "request has another authority"
                    )
                existing = await self._inspect(
                    request, request.tag, root, env, trusted_only=True
                )
                if existing:
                    receipt = await self._publications.runner_publication(
                        request.provider, request.repository, request.contract, existing
                    )
                    if receipt is not None and verify_publication(
                        receipt, verification
                    ):
                        return receipt
                signer = signing_key(request)
                build_root = get_settings().runner_build_work_dir
                if not build_root.is_absolute():
                    build_root = root / build_root
                build_root.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(
                    prefix="ge-runner-build-", dir=build_root
                ) as scratch:
                    checkout = Path(scratch) / "source"
                    await self._checkout_source(request, root, checkout, env)
                    pushed = await remote_build(request, checkout, env, command)
                    if (
                        repository_of(pushed) != request.repository
                        or "@sha256:" not in pushed
                    ):
                        raise ValueError("runner build returned a foreign image")
                    verified = await self._inspect(request, pushed, root, env)
                    if verified is None:
                        raise RuntimeError("published runner image disappeared")
                    if verified != pushed:
                        raise ValueError(
                            "runner inspection substituted the pushed digest"
                        )
                    publication = sign_publication(request, verified, signer)
                    await self._publications.record_runner_publication(publication)
                    return publication
            except ValueError as exc:
                raise ApplicationError(str(exc), non_retryable=True) from exc
        finally:
            self._lock.release()
