"""Harbor's EC2 environment with GE's two additions: task Compose is checked before any
AWS call, and frozen images are pulled from the central registry onto the VM (KTD5)."""

from __future__ import annotations

import asyncio
import contextlib
import shlex
import tarfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

from harbor.environments.ec2 import EC2Environment
from harbor.environments.tar_transfer import extract_dir_from_file

from ge_core.aws_federation import session as federated_session
from ge_core.config import Ec2Settings
from ge_core.harbor.compose_networks import validate_compose_networks
from ge_core.models.sandbox_images import CENTRAL_REGISTRY_PLATFORM

_CLOUD_PLATFORM = "https://www.googleapis.com/auth/cloud-platform"
#: A pull token outlives the pulls it serves, then lapses; nothing on the VM keeps it.
_TOKEN_LIFETIME_SECONDS = 1800
#: Read size for a streamed download; only this much of an artifact is ever in memory.
_CHUNK_BYTES = 1 << 20
#: How much of a failed download's stderr is kept for its error message.
_STDERR_TAIL_BYTES = 8 << 10


def registry_token(puller: str) -> str:
    """A reader-only registry token, minted by impersonating the puller account."""
    import google.auth
    import google.auth.transport.requests
    from google.auth import impersonated_credentials

    source, _ = google.auth.default(scopes=[_CLOUD_PLATFORM])
    credentials = impersonated_credentials.Credentials(
        source_credentials=source,
        target_principal=puller,
        target_scopes=[_CLOUD_PLATFORM],
        lifetime=_TOKEN_LIFETIME_SECONDS,
    )
    credentials.refresh(google.auth.transport.requests.Request())
    return str(credentials.token)


class GeEc2Environment(EC2Environment):
    """`EC2Environment` that stages each frozen `local -> registry@digest` image."""

    _ec2_client: Any

    def __init__(
        self,
        *args: Any,
        frozen_images: dict[str, str] | None = None,
        registry_host: str | None = None,
        registry_puller: str | None = None,
        aws_role_arn: str | None = None,
        aws_web_identity_audience: str | None = None,
        token_source: Callable[[str], str] = registry_token,
        max_download_bytes: int = 4 << 30,
        **kwargs: Any,
    ) -> None:
        """Harbor's EC2 environment plus the images to stage, the role to use and the
        byte cap on one artifact download (`GE_EC2__MAX_ARTIFACT_MIB`)."""
        super().__init__(*args, **kwargs)
        self._max_download_bytes = max_download_bytes
        if not (aws_role_arn and aws_web_identity_audience):
            raise ValueError("the EC2 lane needs its worker role and identity audience")
        self._aws = Ec2Settings(
            region=self.region,
            role_arn=aws_role_arn,
            web_identity_audience=aws_web_identity_audience,
        )
        self._frozen_images = dict(frozen_images or {})
        if self._frozen_images and not (registry_host and registry_puller):
            raise ValueError("frozen EC2 images need a registry host and puller")
        self._registry_host = registry_host
        self._registry_puller = registry_puller
        self._token_source = token_source

    def _ec2(self) -> Any:
        """Harbor's EC2 client, on the keyless role instead of a named AWS profile."""
        if self._ec2_client is None:
            from botocore.config import Config

            self._ec2_client = federated_session(self._aws).client(
                "ec2", config=Config(retries={"max_attempts": 10, "mode": "standard"})
            )
        return self._ec2_client

    def _tar_stream_argv(self, remote_command: str) -> list[str]:
        """The SSH command whose stdout is the VM's tar stream for *remote_command*."""
        return [
            *self._ssh_base_cmd(stdin_null=True),
            f"bash -lc {shlex.quote(remote_command)}",
        ]

    async def _stream_tar(
        self, remote_command: str, staging: Path, *, timeout_sec: int, what: str
    ) -> None:
        """Copy the VM's tar stream into *staging* chunk by chunk, refusing it past
        `max_download_bytes`; Harbor read the whole stream into memory first."""
        process = await asyncio.create_subprocess_exec(
            *self._tar_stream_argv(remote_command),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert process.stdout is not None and process.stderr is not None
        stderr = bytearray()

        async def drain_stderr() -> None:
            """Keep only the tail of stderr, so a chatty failure stays bounded too."""
            assert process.stderr is not None
            while chunk := await process.stderr.read(_CHUNK_BYTES):
                stderr.extend(chunk)
                del stderr[:-_STDERR_TAIL_BYTES]

        async def copy() -> None:
            """Write stdout to *staging*, stopping once it passes the cap."""
            assert process.stdout is not None
            written = 0
            with staging.open("wb") as out:
                while chunk := await process.stdout.read(_CHUNK_BYTES):
                    written += len(chunk)
                    if written > self._max_download_bytes:
                        raise RuntimeError(
                            f"EC2 download of {what} exceeds max_download_bytes "
                            f"({self._max_download_bytes}); refused"
                        )
                    out.write(chunk)

        reader = asyncio.ensure_future(drain_stderr())
        try:
            await asyncio.wait_for(copy(), timeout=timeout_sec)
            code = await asyncio.wait_for(process.wait(), timeout=timeout_sec)
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            raise
        finally:
            await reader
        if code != 0:
            raise RuntimeError(
                f"Failed to download EC2 {what}: {stderr.decode(errors='replace')}"
            )

    async def _download_dir_from_host(
        self, host_dir: str, target_dir: Path | str
    ) -> None:
        """Harbor's directory download, streamed to disk under the byte cap."""
        target = Path(target_dir)
        target.mkdir(parents=True, exist_ok=True)
        staging = target.parent / f".{target.name}.download.tar"
        try:
            await self._stream_tar(
                f"cd {shlex.quote(host_dir)} && sudo tar cf - .",
                staging,
                timeout_sec=300,
                what=f"directory {host_dir}",
            )
            extract_dir_from_file(staging, target)
        finally:
            staging.unlink(missing_ok=True)

    async def _download_file_from_host(
        self, host_path: str, target_path: Path | str
    ) -> None:
        """Harbor's single-file download, streamed to disk under the byte cap."""
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        host = PurePosixPath(host_path)
        staging = target.parent / f".{target.name}.download.tar"
        try:
            await self._stream_tar(
                f"sudo tar cf - -C {shlex.quote(str(host.parent))} "
                f"{shlex.quote(host.name)}",
                staging,
                timeout_sec=120,
                what=f"file {host_path}",
            )
            with tarfile.open(staging, mode="r") as tar:
                member = next(iter(tar.getmembers()), None)
                if member is None:
                    raise RuntimeError(f"EC2 file archive was empty: {host_path}")
                member.name = target.name
                tar.extract(member, path=target.parent, filter="data")
        finally:
            staging.unlink(missing_ok=True)

    async def start(self, force_build: bool) -> None:
        """Refuse task Compose that reaches the host before a VM is launched."""
        for path in [
            self.environment_dir / "docker-compose.yaml",
            self.environment_dir / "docker-compose.yml",
        ]:
            validate_compose_networks(path)
        await super().start(force_build)

    async def _before_compose(self) -> None:
        """Pull and tag each frozen image between its own login and logout: a puller
        token lasts 30 minutes, and one pull may take as long."""
        if not self._frozen_images:
            return
        assert self._registry_host and self._registry_puller
        host = shlex.quote(f"https://{self._registry_host}")
        for local, remote in sorted(self._frozen_images.items()):
            await self._login(host)
            pull = (
                f"{self._docker_cmd} pull --quiet --platform "
                f"{CENTRAL_REGISTRY_PLATFORM} {shlex.quote(remote)}"
            )
            # A task naming the digest itself needs no local name; a digest is no tag.
            if local != remote:
                tag = f"{shlex.quote(remote)} {shlex.quote(local)}"
                pull += f" && {self._docker_cmd} tag {tag}"
            try:
                result = await self._ssh_exec(pull, timeout_sec=1800)
                if result.return_code != 0:
                    raise RuntimeError(
                        f"{local}: pull of {remote} on EC2 failed: "
                        f"{result.stderr or result.stdout}"
                    )
            finally:
                await self._logout(host)

    async def _login(self, host: str) -> None:
        """Log Docker in with a freshly minted puller token, passed on stdin only."""
        assert self._registry_puller
        token = await asyncio.to_thread(self._token_source, self._registry_puller)
        login = f"{self._docker_cmd} login -u oauth2accesstoken --password-stdin {host}"
        _, stderr, code = await self._ssh_raw(
            f"bash -lc {shlex.quote(login)}", stdin=token.encode(), timeout_sec=60
        )
        if code != 0:
            raise RuntimeError(
                f"registry login failed on EC2: {stderr.decode(errors='replace')}"
            )

    async def _logout(self, host: str) -> None:
        """Remove the token from the VM's Docker config, or refuse the trial."""
        result = await self._ssh_exec(
            f"{self._docker_cmd} logout {host}", timeout_sec=30
        )
        if result.return_code != 0:
            raise RuntimeError(
                "registry logout failed on EC2, so the puller token may remain; the "
                f"trial does not start: {result.stderr or result.stdout}"
            )


__all__ = ["GeEc2Environment", "registry_token"]
