"""Make a dataset's local-only images pullable by a Batch VM (ticket 312).

Per image: mapped already -> nothing; tag in the registry -> record; built on
the build host -> push + record; only a `build.sh` -> build + push + record.
"""

from __future__ import annotations

import asyncio
import shlex
import tomllib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal, Protocol

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.catalog import EnvironmentImage
from ge_api.db.tables.dataset_pipelines import DatasetPipelineDefinition
from ge_api.db.tables.tasks import Task
from ge_api.services.images import parse_reference
from ge_api.services.sandbox import local_image_references, registry_image_map
from ge_api.settings import ApiSettings
from ge_core.bundle import materialise_bundle
from ge_core.config import Settings
from ge_core.models.catalog import ImageDigestSource, ImageOrigin
from ge_core.ports.storage import ObjectStorage

AMD64 = "amd64"
Action = Literal["mapped", "record", "push", "build"]
_NOT_FOUND_MARKS = ("not found", "MANIFEST_UNKNOWN", "NAME_UNKNOWN", "no such manifest")


class ImagePublishError(RuntimeError):
    """A named refusal; `code` is stable, `detail` is for the operator."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class ShellResult:
    code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.code == 0


class Shell(Protocol):
    async def run(self, command: str, *, timeout: float = 600) -> ShellResult: ...


Heartbeat = Callable[[str], None]


class LocalShell:
    async def run(self, command: str, *, timeout: float = 600) -> ShellResult:
        return await _run_argv(["sh", "-c", command], timeout=timeout)


class SshShell:
    """Runs each command on a build host that has docker, the catalog and gcloud."""

    def __init__(self, host: str) -> None:
        self.host = host

    async def run(self, command: str, *, timeout: float = 600) -> ShellResult:
        argv = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            self.host,
            "--",
            command,
        ]
        result = await _run_argv(argv, timeout=timeout)
        if result.code == 255:
            raise ImagePublishError(
                "build_host_unreachable", f"ssh {self.host}: {result.stderr.strip()}"
            )
        return result


class HeartbeatingShell:
    """Wraps a shell so a long command reports progress every `interval` seconds."""

    def __init__(self, inner: Shell, beat: Heartbeat, *, interval: float = 30) -> None:
        self._inner = inner
        self._beat = beat
        self._interval = interval

    async def run(self, command: str, *, timeout: float = 600) -> ShellResult:
        task = asyncio.ensure_future(self._inner.run(command, timeout=timeout))
        while True:
            done, _ = await asyncio.wait({task}, timeout=self._interval)
            if done:
                return task.result()
            self._beat(command[:80])


async def _run_argv(argv: list[str], *, timeout: float) -> ShellResult:
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        stdin=asyncio.subprocess.DEVNULL,
    )
    try:
        out, err = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise ImagePublishError("command_timeout", " ".join(argv)[:200]) from None
    return ShellResult(process.returncode or 0, out.decode(), err.decode())


@dataclass(frozen=True)
class ImagePlan:
    reference: str
    action: Action
    registry_ref: str
    digest: str | None = None
    build_dir: str | None = None


@dataclass(frozen=True)
class ImageOutcome:
    reference: str
    action: Action
    mapped: str


def registry_ref_for(registry: str, reference: str) -> str:
    repository, tag, _ = parse_reference(reference)
    return f"{registry}/{repository.rsplit('/', 1)[-1]}:{tag or 'latest'}"


def build_flag_for(reference: str) -> str:
    """`build.sh --agent|--grader` by the dataset image naming convention."""
    name = parse_reference(reference)[0].rsplit("/", 1)[-1]
    if name.endswith("-env"):
        return "--agent"
    if name.endswith("-grader"):
        return "--grader"
    return ""


async def record_registry_image(
    session: AsyncSession, local_ref: str, registry_ref: str, digest: str
) -> str:
    """One `environment_images` row: the local name -> what the VM pulls."""
    repository, tag, host = parse_reference(registry_ref)
    if host is None:
        raise ImagePublishError("registry_ref_invalid", registry_ref)
    _, local_tag, _ = parse_reference(local_ref)
    row = await session.scalar(
        sa.select(EnvironmentImage).where(
            EnvironmentImage.reference == local_ref,
            EnvironmentImage.resolved_digest == digest,
        )
    )
    if row is None:
        session.add(
            EnvironmentImage(
                reference=local_ref,
                repository=repository,
                tag=tag or local_tag,
                registry_host=host,
                resolved_digest=digest,
                digest_source=ImageDigestSource.REGISTRY_DIGEST,
                image_origin=ImageOrigin.PLATFORM,
            )
        )
    return f"{repository}@{digest}"


class DatasetImagePublisher:
    def __init__(
        self,
        *,
        registry: str,
        catalog_root: PurePosixPath,
        build_shell: Shell,
        registry_shell: Shell | None = None,
        build_timeout: float = 3 * 3600,
    ) -> None:
        self._registry = registry
        self._catalog_root = catalog_root
        self._build = build_shell
        self._registry_shell = registry_shell or LocalShell()
        self._build_timeout = build_timeout

    async def registry_digest(self, registry_ref: str) -> str | None:
        result = await self._registry_shell.run(
            "docker buildx imagetools inspect "
            f"{shlex.quote(registry_ref)} --format '{{{{.Manifest.Digest}}}}'",
            timeout=120,
        )
        if result.ok:
            digest = result.stdout.strip()
            if not digest.startswith("sha256:"):
                raise ImagePublishError("registry_digest_unreadable", result.stdout)
            return digest
        if any(mark in result.stderr for mark in _NOT_FOUND_MARKS):
            return None
        raise ImagePublishError("registry_unreachable", result.stderr.strip()[:300])

    async def plan(
        self, reference: str, dataset_dir: str, *, mapped: set[str] | None = None
    ) -> ImagePlan:
        registry_ref = registry_ref_for(self._registry, reference)
        if reference in (mapped or set()):
            return ImagePlan(reference, "mapped", registry_ref)
        digest = await self.registry_digest(registry_ref)
        if digest is not None:
            return ImagePlan(reference, "record", registry_ref, digest=digest)
        inspect = await self._build.run(
            f"docker image inspect {shlex.quote(reference)} "
            "--format '{{.Architecture}}'",
            timeout=60,
        )
        if inspect.ok:
            arch = inspect.stdout.strip()
            if arch != AMD64:
                raise ImagePublishError(
                    "image_wrong_arch",
                    f"{reference} is {arch}; the estate runs {AMD64}",
                )
            return ImagePlan(reference, "push", registry_ref)
        build_dir = str(self._catalog_root / dataset_dir)
        probe = await self._build.run(
            f"test -x {shlex.quote(build_dir + '/build.sh')}", timeout=30
        )
        if probe.ok:
            return ImagePlan(reference, "build", registry_ref, build_dir=build_dir)
        raise ImagePublishError(
            "image_unbuildable",
            f"{reference}: not in the registry, not on the build host, "
            f"and {build_dir}/build.sh is missing",
        )

    async def apply(
        self,
        plan: ImagePlan,
        session: AsyncSession,
        *,
        heartbeat: Heartbeat | None = None,
    ) -> ImageOutcome:
        tick = heartbeat or (lambda _: None)
        if plan.action == "mapped":
            return ImageOutcome(plan.reference, "mapped", plan.registry_ref)
        digest = plan.digest
        if plan.action == "build":
            assert plan.build_dir is not None
            tick(f"building {plan.reference}")
            flag = build_flag_for(plan.reference)
            built = await self._build.run(
                f"cd {shlex.quote(plan.build_dir)} && ./build.sh {flag}".rstrip(),
                timeout=self._build_timeout,
            )
            if not built.ok:
                raise ImagePublishError(
                    "image_build_failed", _tail(built.stderr or built.stdout)
                )
        if plan.action in ("build", "push"):
            tick(f"pushing {plan.registry_ref}")
            source, target = shlex.quote(plan.reference), shlex.quote(plan.registry_ref)
            pushed = await self._build.run(
                f"docker tag {source} {target} && docker push {target}", timeout=3600
            )
            if not pushed.ok:
                raise ImagePublishError(
                    "image_push_failed", _tail(pushed.stderr or pushed.stdout)
                )
            digest = await self.registry_digest(plan.registry_ref)
            if digest is None:
                raise ImagePublishError(
                    "image_push_unverified", f"{plan.registry_ref} absent after push"
                )
        assert digest is not None
        mapped = await record_registry_image(
            session, plan.reference, plan.registry_ref, digest
        )
        return ImageOutcome(plan.reference, plan.action, mapped)


def batch_registry(settings: ApiSettings, core: Settings) -> str:
    """`host/project/repo` images are pushed to; derived from the runner image."""
    if settings.image_registry:
        return settings.image_registry
    runner = core.gcpbatch.runner_image or ""
    if "/" not in runner:
        raise ImagePublishError(
            "image_registry_unset",
            "set GE_API_IMAGE_REGISTRY or GE_GCPBATCH__RUNNER_IMAGE",
        )
    return runner.rsplit("/", 1)[0]


def _tail(text: str, lines: int = 15) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


async def dataset_dir_for(session: AsyncSession, dataset: str) -> str:
    """Catalog directory for a task org: the pipeline definition's, else the org."""
    root = await session.scalar(
        sa.select(DatasetPipelineDefinition.dataset_root).where(
            sa.or_(
                DatasetPipelineDefinition.catalog_dataset_id == dataset,
                DatasetPipelineDefinition.catalog_dataset_id.like(f"%/{dataset}"),
            )
        )
    )
    return root or dataset


async def dataset_image_references(
    session: AsyncSession,
    storage: ObjectStorage,
    *,
    dataset: str,
    dataset_dir: str,
    catalog_root: PurePosixPath,
    build_shell: Shell,
    bundle_root: Path,
    sample: int = 3,
) -> list[str]:
    """`portfolio.toml` images plus what a sample of stored bundles names."""
    refs: list[str] = []
    portfolio = await build_shell.run(
        f"cat {shlex.quote(str(catalog_root / dataset_dir / 'portfolio.toml'))}",
        timeout=30,
    )
    if portfolio.ok:
        try:
            images = tomllib.loads(portfolio.stdout).get("images") or []
        except tomllib.TOMLDecodeError:
            images = []
        refs.extend(i for i in images if isinstance(i, str))
    digests = await session.scalars(
        sa.select(Task.archive_digest)
        .where(Task.org == dataset, Task.archive_digest.is_not(None))
        .distinct()
        .limit(sample)
    )
    for digest in digests:
        if digest is None:
            continue
        root = await materialise_bundle(storage, digest, bundle_root)
        refs.extend(local_image_references(root))
    return list(dict.fromkeys(refs))


async def unmapped_references(
    session: AsyncSession, references: list[str]
) -> list[str]:
    _, unmapped = await registry_image_map(session, references)
    return unmapped


ImagePublishStarter = Callable[[str], Awaitable[str | None]]

__all__ = [
    "AMD64",
    "Action",
    "DatasetImagePublisher",
    "Heartbeat",
    "HeartbeatingShell",
    "ImageOutcome",
    "ImagePlan",
    "ImagePublishError",
    "ImagePublishStarter",
    "LocalShell",
    "Shell",
    "ShellResult",
    "SshShell",
    "batch_registry",
    "build_flag_for",
    "dataset_dir_for",
    "dataset_image_references",
    "record_registry_image",
    "registry_ref_for",
    "unmapped_references",
]
