"""Prepare runner images from clean source snapshots using Beast's Docker."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import tempfile
from contextlib import suppress
from pathlib import Path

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
        settings = get_settings()
        references = (
            [settings.gcpbatch.runner_image]
            if request.provider == "gcpbatch"
            else [
                region.runner_image
                for region in settings.awsbatch.regions
                if settings.awsbatch.enabled and region.enabled
            ]
        )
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
        host = get_settings().runner_publication.docker_host
        env.pop("DOCKER_HOST", None)
        env.pop("DOCKER_CONTEXT", None)
        if host:
            env["DOCKER_HOST"] = host
        env.pop("GE_RUNNER_CONTRACT", None)
        env.pop("GE_RUNNER_METADATA", None)
        await self._acquire()
        try:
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
                build_root = get_settings().runner_publication.build_work_dir
                if not build_root.is_absolute():
                    build_root = root / build_root
                build_root.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(
                    prefix="ge-runner-build-", dir=build_root
                ) as scratch:
                    checkout = Path(scratch) / "source"
                    await self._checkout_source(request, root, checkout, env)
                    probe = (
                        "from ge_core.runner_contract import runner_contract_digest; "
                        "print(runner_contract_digest())"
                    )
                    code, out, _ = await command(
                        ["uv", "run", "--frozen", "python", "-c", probe],
                        cwd=checkout,
                        env=env,
                    )
                    if code or out.strip() != request.contract:
                        raise ApplicationError(
                            "committed runner toolchain differs from the request; "
                            "commit toolchain changes first",
                            non_retryable=True,
                        )
                    registry, repository = request.repository.rsplit("/", 1)
                    code, out, _ = await command(
                        [
                            "uv",
                            "run",
                            "--frozen",
                            "python",
                            "scripts/build_batch_runner_image.py",
                            "--registry",
                            registry,
                            "--repository",
                            repository,
                            "--provider",
                            request.provider,
                            "--image-version",
                            request.tag.rsplit(":", 1)[1],
                        ],
                        cwd=checkout,
                        env=env,
                    )
                    if code:
                        raise RuntimeError("runner image build failed")
                    pushed = next(
                        (
                            line[7:]
                            for line in reversed(out.splitlines())
                            if line.startswith("pushed ")
                        ),
                        "",
                    )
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
