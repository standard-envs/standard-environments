"""Make a dataset's local-only images pullable by a Batch VM (ticket 312).
Per image: mapped -> skip; registry tag -> record; on host -> push; else build."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import signal
import tomllib
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal, Protocol
from urllib.parse import urlsplit

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.canonical_datasets import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
)
from ge_api.db.tables.dataset_pipelines import DatasetPipelineDefinition
from ge_api.db.tables.tasks import Task
from ge_api.services import dataset_queue
from ge_api.services.images import (
    ImagePathReserved,
    ResolvedImage,
    parse_reference,
    record_image,
    refuse_cleaned_package,
)
from ge_api.services.sandbox import (
    ImageLiveness,
    registry_image_map,
)
from ge_api.services.task_runtime import inspect_image_references
from ge_api.settings import ApiSettings
from ge_core.bundle import admission_view
from ge_core.config import Settings
from ge_core.harbor.image_sources import ImageSourceError, inspect_image_sources
from ge_core.harbor.local_image_staging import (
    LocalImageUnavailable,
    validate_digest_aliases,
)
from ge_core.harbor.source_approval import approved_source_images
from ge_core.models.catalog import ImageDigestSource, ImageOrigin
from ge_core.models.review import ReviewState
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import TooLarge
from ge_core.thread_work import joined

AMD64 = "amd64"
Action = Literal["mapped", "record", "push", "build", "build_on_run"]
_NOT_FOUND_MARKS = ("not found", "manifest_unknown", "name_unknown", "no such manifest")
#: A missing tool or credential helper also says "not found"; not an image verdict.
# No image reference names `docker-credential` (0 of 8,168 jobs, checked 2026-10-29).
_INFRA_NOT_FOUND_MARKS = (
    "executable file not found",
    "error getting credentials",
    "command not found",
    "docker-credential",
)
# Registry/build-host outages, not image-specific planning results: they abort a
# readiness sweep (179; PR 230 review), and a held job waits them out (458).
CONNECTIVITY_ERRORS = frozenset(
    {
        "command_timeout",
        "command_start_failed",
        "registry_unreachable",
        "build_host_unreachable",
    }
)
#: One registry lookup is cut off at this many seconds and tried again: a lookup that
#: gets no reply from the registry never returns on its own, and buildx has no timeout.
_LOOKUP_TIMEOUT = 25
_LOOKUP_ATTEMPTS = 3
# `cat portfolio.toml` failed: only a confirmed missing file is "no portfolio".
# Any other failure (permission denied, not-a-directory, symlink loop) must not
# read as absent and become vacuously ready (179; PR 230 review).
_PORTFOLIO_ABSENT_MARKS = ("no such file or directory", "no such file")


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
    """Reports progress every `interval` seconds; cancellation reaches the command."""

    def __init__(self, inner: Shell, beat: Heartbeat, *, interval: float = 30) -> None:
        self._inner = inner
        self._beat = beat
        self._interval = interval

    async def run(self, command: str, *, timeout: float = 600) -> ShellResult:
        task = asyncio.ensure_future(self._inner.run(command, timeout=timeout))
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=self._interval)
                if done:
                    return task.result()
                self._beat(command[:80])
        except asyncio.CancelledError:
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
            raise


async def _kill_command(process: asyncio.subprocess.Process) -> None:
    """Kill the group and drain both pipes so buffered output cannot stall reaping."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    await joined(asyncio.create_task(process.communicate()))


async def _run_argv(argv: list[str], *, timeout: float) -> ShellResult:
    """Keep ownership of the process group through startup and cancellation."""
    spawning = asyncio.create_task(
        asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
    )
    try:
        process = await joined(spawning)
    except asyncio.CancelledError:
        # Cancelling asyncio's pipe setup directly would kill just the leader.
        if not spawning.cancelled() and spawning.exception() is None:
            await _kill_command(spawning.result())
        raise
    except OSError as exc:
        # A missing binary or an OS resource error (EMFILE/ENOMEM) is an
        # infra failure, not a registry result; normalize it so callers see
        # the fail-open / retry / abort contract, not a raw 500 (PR 230 review).
        raise ImagePublishError("command_start_failed", str(exc)[:200]) from exc
    try:
        out, err = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError) as exc:
        await _kill_command(process)
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise ImagePublishError("command_timeout", " ".join(argv)[:200]) from None
    return ShellResult(process.returncode or 0, out.decode(), err.decode())


@dataclass(frozen=True)
class ImagePlan:
    """A publication action carrying its automatic-export catalog identity."""

    reference: str
    action: Action
    registry_ref: str
    digest: str | None = None
    build_dir: str | None = None
    dataset: str | None = None
    dataset_dir: str | None = None


@dataclass(frozen=True)
class ImageOutcome:
    reference: str
    action: Action
    mapped: str


def registry_ref_for(registry: str, reference: str) -> str:
    """Keeps the full repository path, so `a/x-env` and `b/x-env` never collide."""
    repository, tag, host = parse_reference(reference)
    path = repository.removeprefix(f"{host}/") if host else repository
    mapped = f"{registry}/{path}"
    try:
        refuse_cleaned_package(mapped)
    except ImagePathReserved as exc:
        raise ImagePublishError("registry_path_reserved", str(exc)) from exc
    return f"{mapped}:{tag or 'latest'}"


def build_flag_for(reference: str) -> str:
    """`build.sh --agent|--grader` by the dataset image naming convention."""
    name = parse_reference(reference)[0].rsplit("/", 1)[-1]
    if name.endswith("-env"):
        return "--agent"
    if name.endswith("-grader"):
        return "--grader"
    return ""


def contained_dataset_dir(catalog_root: PurePosixPath, dataset_dir: str) -> str:
    """The catalog directory for `dataset_dir`; never above `catalog_root`."""
    relative = PurePosixPath(dataset_dir)
    if (
        not relative.parts
        or relative.is_absolute()
        or any(part in ("..", ".") for part in relative.parts)
    ):
        raise ImagePublishError("catalog_path_forbidden", dataset_dir)
    return str(catalog_root / relative)


def _dataset_suffix_pattern(dataset: str) -> str:
    """`%/<dataset>` for LIKE, with the name's own wildcards escaped so `foo%`
    cannot match unrelated datasets (PR 230 review); pair with escape="\\\\"."""
    escaped = dataset.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%/{escaped}"


def _require_digest_aliases(images: dict[str, str]) -> None:
    """Refuse a mapping whose repository digest alias or target has no valid digest."""
    try:
        validate_digest_aliases(images)
    except LocalImageUnavailable as exc:
        raise ImagePublishError("image_digest_mismatch", str(exc)) from exc


def _require_inspected_digest(reference: str, registry_ref: str, digest: str) -> None:
    """Check a declared pin and the digest inspected at its registry target."""
    repository, _, _ = parse_reference(registry_ref)
    _require_digest_aliases({reference: f"{repository}@{digest}"})


async def record_registry_image(
    session: AsyncSession, local_ref: str, registry_ref: str, digest: str
) -> str:
    """One `environment_images` row: the local name -> what the VM pulls."""
    repository, tag, host = parse_reference(registry_ref)
    if host is None:
        raise ImagePublishError("registry_ref_invalid", registry_ref)
    _require_inspected_digest(local_ref, registry_ref, digest)
    _, local_tag, _ = parse_reference(local_ref)
    try:
        await record_image(
            session,
            ResolvedImage(
                reference=local_ref,
                repository=repository,
                tag=tag or local_tag,
                registry_host=host,
                resolved_digest=digest,
                digest_source=ImageDigestSource.REGISTRY_DIGEST,
            ),
            origin=ImageOrigin.PLATFORM,
            make_current=True,
        )
    except ImagePathReserved as exc:
        raise ImagePublishError("registry_path_reserved", str(exc)) from exc
    return f"{repository}@{digest}"


class DatasetImagePublisher:
    """Plan registry records and catalog-backed host publications."""

    def __init__(
        self,
        *,
        registry: str,
        catalog_root: PurePosixPath,
        build_shell: Shell,
        registry_shell: Shell | None = None,
        build_timeout: float = 3 * 3600,
        lookup_attempts: int = _LOOKUP_ATTEMPTS,
    ) -> None:
        self._registry = registry
        self._catalog_root = catalog_root
        self._build = build_shell
        self._registry_shell = registry_shell or LocalShell()
        self._build_timeout = build_timeout
        self._lookup_attempts = lookup_attempts

    async def registry_digest(self, registry_ref: str) -> str | None:
        """The ref's registry digest, None when the registry lacks it; a timed-out
        lookup is tried again `lookup_attempts` times in all, then `command_timeout`."""
        command = (
            "docker buildx imagetools inspect "
            f"{shlex.quote(registry_ref)} --format '{{{{.Manifest.Digest}}}}'"
        )
        for attempt in range(1, self._lookup_attempts + 1):
            try:
                result = await self._registry_shell.run(
                    command, timeout=_LOOKUP_TIMEOUT
                )
            except ImagePublishError as exc:
                if exc.code != "command_timeout" or attempt == self._lookup_attempts:
                    raise
            else:
                break
        if result.ok:
            digest = result.stdout.strip()
            if not digest.startswith("sha256:"):
                raise ImagePublishError("registry_digest_unreadable", result.stdout)
            return digest
        if result.code == 127:
            # The probe binary (docker) is missing on this host: an infra failure,
            # not an absent image. Without this, the broad "not found" marker below
            # would read "docker: not found" as a gone image and wrongly refuse a
            # submission instead of failing open (179; PR 230 review).
            raise ImagePublishError("command_start_failed", result.stderr.strip()[:200])
        stderr = result.stderr.lower()
        absent = any(mark in stderr for mark in _NOT_FOUND_MARKS)
        if absent and not any(mark in stderr for mark in _INFRA_NOT_FOUND_MARKS):
            return None
        raise ImagePublishError("registry_unreachable", result.stderr.strip()[:300])

    async def _host_architecture(self, reference: str) -> str | None:
        inspect = await self._build.run(
            f"docker image inspect {shlex.quote(reference)} "
            "--format '{{.Architecture}}'",
            timeout=60,
        )
        return inspect.stdout.strip() if inspect.ok else None

    def _require_amd64(self, reference: str, arch: str) -> None:
        if arch != AMD64:
            raise ImagePublishError(
                "image_wrong_arch", f"{reference} is {arch}; the estate runs {AMD64}"
            )

    async def plan(
        self,
        reference: str,
        dataset_dir: str,
        *,
        dataset: str,
        session: AsyncSession,
        mapped: dict[str, str] | None = None,
        force: bool = False,
    ) -> ImagePlan:
        """Plan one image, checking its catalog association independently."""
        result = await anext(
            self.plans(
                [reference],
                dataset_dir,
                dataset=dataset,
                session=session,
                mapped=mapped,
                force=force,
            )
        )
        if isinstance(result, ImagePublishError):
            raise result
        return result

    # Planning and apply share the catalog policy; inventory uses its lookup too.
    # Keeping them together preserves one owner for the apply-time revocation check.
    async def plans(
        self,
        references: list[str],
        dataset_dir: str,
        *,
        dataset: str,
        session: AsyncSession,
        mapped: dict[str, str] | None = None,
        force: bool = False,
    ) -> AsyncIterator[ImagePlan | ImagePublishError]:
        """Plan one pass using an internally checked, pass-scoped association."""
        if not references:
            return
        catalog_backed = await _catalog_associated(session, dataset, dataset_dir)
        force = force and catalog_backed

        async def plan_reference(reference: str) -> ImagePlan:
            """Plan one reference under this pass's checked association."""
            current = None if force else (mapped or {}).get(reference)
            if current:
                _require_digest_aliases({reference: current})
                current_digest = await self.registry_digest(current)
                if current_digest is not None:
                    _require_inspected_digest(reference, current, current_digest)
                    return ImagePlan(
                        reference,
                        "mapped",
                        current,
                        dataset=dataset,
                        dataset_dir=dataset_dir,
                    )
            registry_ref = registry_ref_for(self._registry, reference)
            if not force or "@" in reference:
                digest = await self.registry_digest(registry_ref)
                # This probe reads a tag, which may be another version, so only an exact
                # match is recorded; otherwise Docker pulls the pin at runtime.
                if digest is not None and (
                    "@" not in reference or reference.endswith(f"@{digest}")
                ):
                    _require_inspected_digest(reference, registry_ref, digest)
                    return ImagePlan(
                        reference,
                        "record",
                        registry_ref,
                        digest=digest,
                        dataset=dataset,
                        dataset_dir=dataset_dir,
                    )
            if "@" in reference:
                # With no registry copy Docker pulls the pin, so nothing publishes.
                return ImagePlan(
                    reference,
                    "mapped",
                    reference,
                    dataset=dataset,
                    dataset_dir=dataset_dir,
                )
            if not catalog_backed:
                raise ImagePublishError(
                    "image_unbuildable",
                    f"{reference}: no live registry image and {dataset} "
                    "has no matching active catalog",
                )
            arch = await self._host_architecture(reference)
            if arch is not None:
                self._require_amd64(reference, arch)
                return ImagePlan(
                    reference,
                    "push",
                    registry_ref,
                    dataset=dataset,
                    dataset_dir=dataset_dir,
                )
            build_dir = contained_dataset_dir(self._catalog_root, dataset_dir)
            probe = await self._build.run(
                f"test -x {shlex.quote(build_dir + '/build.sh')}", timeout=30
            )
            if probe.ok:
                return ImagePlan(
                    reference,
                    "build",
                    registry_ref,
                    build_dir=build_dir,
                    dataset=dataset,
                    dataset_dir=dataset_dir,
                )
            raise ImagePublishError(
                "image_unbuildable",
                f"{reference}: not in the registry, not on the build host, "
                f"and {build_dir}/build.sh is missing",
            )

        for reference in references:
            try:
                yield await plan_reference(reference)
            except ImagePublishError as exc:
                yield exc

    async def apply(
        self,
        plan: ImagePlan,
        session: AsyncSession,
        *,
        heartbeat: Heartbeat | None = None,
    ) -> ImageOutcome:
        """Apply a plan after rechecking authorization for host publication."""
        tick = heartbeat or (lambda _: None)
        if plan.action in ("build", "push") and "@" in plan.reference:
            raise ImagePublishError(
                "image_digest_mismatch",
                f"{plan.reference}: cannot publish an unverified digest-pinned image",
            )
        if plan.action in ("build", "push"):
            if (
                not plan.dataset
                or not plan.dataset_dir
                or not await _catalog_associated(
                    session, plan.dataset, plan.dataset_dir
                )
            ):
                raise ImagePublishError(
                    "image_unbuildable",
                    "active catalog association required for host publication",
                )
            if plan.action == "build" and plan.build_dir != contained_dataset_dir(
                self._catalog_root, plan.dataset_dir
            ):
                raise ImagePublishError(
                    "image_unbuildable",
                    "build directory does not match the active catalog",
                )
        if plan.action == "mapped":
            _require_digest_aliases({plan.reference: plan.registry_ref})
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
            arch = await self._host_architecture(plan.reference)
            if arch is None:
                raise ImagePublishError(
                    "image_build_failed", f"build.sh did not produce {plan.reference}"
                )
            self._require_amd64(plan.reference, arch)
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


def _registry_scope(reference: str, *, iam_repository: bool = False) -> str:
    """Artifact Registry IAM repository identity is independent of endpoint ports."""
    authority, separator, path = reference.partition("/")
    host = urlsplit("//" + authority).hostname or ""
    if host.endswith("-docker.pkg.dev"):
        canonical = (host + separator + path).rstrip("/")
        return "/".join(canonical.split("/")[:3]) if iam_repository else canonical
    return reference.rstrip("/")


def batch_registry(settings: ApiSettings, core: Settings) -> str:
    """Signed runner authority requires a separate catalog registry write scope."""
    runner = core.gcpbatch.runner_image or ""
    if core.runner_publication.public_key_file is not None:
        registry = settings.image_registry
        from ge_core.runner_images import repository_of

        scopes = (
            {_registry_scope(repository_of(runner), iam_repository=True)}
            if runner
            else set()
        )
        catalog_scope = _registry_scope(registry) if registry else ""
        if not registry or any(
            catalog_scope == scope
            or catalog_scope.startswith(scope + "/")
            or scope.startswith(catalog_scope.rstrip("/") + "/")
            for scope in scopes
        ):
            raise ImagePublishError(
                "image_registry_runner_scope",
                "set GE_API_IMAGE_REGISTRY outside the runner registry repository; "
                "catalog builders require separate registry credentials",
            )
        return registry
    if settings.image_registry:
        return settings.image_registry
    if "/" not in runner:
        raise ImagePublishError(
            "image_registry_unset",
            "set GE_API_IMAGE_REGISTRY or GE_GCPBATCH__RUNNER_IMAGE",
        )
    return runner.rsplit("/", 1)[0]


def _tail(text: str, lines: int = 15) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


async def _dataset_catalog_roots(session: AsyncSession, dataset: str) -> list[str]:
    """Active roots backed by an imported task in the org or named catalog."""
    identity = (
        CanonicalDatasetPublication.name == dataset
        if "/" in dataset
        else Task.org == dataset
    )
    rows = (
        await session.execute(
            sa.select(
                DatasetPipelineDefinition.dataset_root,
                DatasetPipelineDefinition.catalog_dataset_id,
            )
            .join(
                CanonicalDatasetPublication,
                CanonicalDatasetPublication.name
                == DatasetPipelineDefinition.catalog_dataset_id,
            )
            .join(
                CanonicalDatasetTask,
                CanonicalDatasetTask.dataset_id
                == CanonicalDatasetPublication.dataset_id,
            )
            .join(
                Task,
                sa.and_(
                    Task.task_id == CanonicalDatasetTask.task_id,
                    Task.digest == CanonicalDatasetTask.task_digest,
                ),
            )
            .where(DatasetPipelineDefinition.active.is_(True), identity)
            .distinct()
        )
    ).all()
    named = {
        root for root, name in rows if name == dataset or name.endswith(f"/{dataset}")
    }
    return list(named or {root for root, _name in rows})


def _stored_task_scope(dataset: str) -> sa.ColumnElement[bool]:
    """A catalog name's current publication members, by pinned id and digest;
    a bare org is every task in it, the scope held jobs and `--all` use."""
    if "/" not in dataset:
        return Task.org == dataset
    current = (
        sa.select(CanonicalDatasetPublication.dataset_id)
        .where(
            CanonicalDatasetPublication.name == dataset,
            CanonicalDatasetPublication.is_current.is_(True),
        )
        .scalar_subquery()
    )
    return sa.exists().where(
        CanonicalDatasetTask.task_id == Task.task_id,
        CanonicalDatasetTask.task_digest == Task.digest,
        CanonicalDatasetTask.dataset_id == current,
    )


async def _catalog_associated(
    session: AsyncSession, dataset: str, dataset_dir: str
) -> bool:
    """A single active catalog association, not per-reference provenance."""
    roots = await _dataset_catalog_roots(session, dataset)
    return len(roots) == 1 and roots[0] == dataset_dir


async def dataset_dir_for(session: AsyncSession, dataset: str) -> str:
    """A task org's catalog dir: its matched active definition, else the org."""
    roots = await _dataset_catalog_roots(session, dataset)
    if len(roots) > 1:
        raise ImagePublishError(
            "catalog_dataset_ambiguous", f"{dataset}: {', '.join(sorted(roots))}"
        )
    return roots[0] if roots else dataset


async def dataset_image_references(
    session: AsyncSession,
    storage: ObjectStorage,
    *,
    dataset: str,
    dataset_dir: str,
    catalog_root: PurePosixPath,
    build_shell: Shell,
    bundle_root: Path,
    heartbeat: Heartbeat | None = None,
) -> list[str]:
    references, _builds, _approved = await _dataset_image_inventory(
        session,
        storage,
        dataset=dataset,
        dataset_dir=dataset_dir,
        catalog_root=catalog_root,
        build_shell=build_shell,
        bundle_root=bundle_root,
        heartbeat=heartbeat,
    )
    return references


async def _dataset_image_inventory(
    session: AsyncSession,
    storage: ObjectStorage,
    *,
    dataset: str,
    dataset_dir: str,
    catalog_root: PurePosixPath,
    build_shell: Shell,
    bundle_root: Path,
    heartbeat: Heartbeat | None = None,
) -> tuple[list[str], list[str], dict[str, str]]:
    """`portfolio.toml` images plus every image the dataset's stored bundles name."""
    tick = heartbeat or (lambda _: None)
    refs: list[str] = []
    dataset_root = contained_dataset_dir(catalog_root, dataset_dir)
    portfolio_path = dataset_root + "/portfolio.toml"
    # Distinguish a missing directory from a missing portfolio inside one.
    root_q, path_q = shlex.quote(dataset_root), shlex.quote(portfolio_path)
    portfolio = await build_shell.run(
        f"if [ -d {root_q} ]; then cat {path_q}; "
        "else echo catalog_dir_missing >&2; exit 3; fi",
        timeout=30,
    )
    if portfolio.ok:
        try:
            images = tomllib.loads(portfolio.stdout).get("images") or []
        except tomllib.TOMLDecodeError as exc:
            raise ImagePublishError(
                "portfolio_invalid", f"{portfolio_path}: {exc}"
            ) from exc
        if not isinstance(images, list) or not all(isinstance(i, str) for i in images):
            raise ImagePublishError("portfolio_invalid", f"{portfolio_path}: images")
        refs.extend(images)
    elif "catalog_dir_missing" in portfolio.stderr:
        stored = await session.scalar(
            sa.select(
                sa.exists().where(
                    _stored_task_scope(dataset), Task.archive_digest.is_not(None)
                )
            )
        )
        registered = await _dataset_catalog_roots(session, dataset)
        # A registered catalog going missing is still a structural failure.
        if dataset_dir != dataset or not stored or registered:
            raise ImagePublishError("catalog_dir_missing", dataset_root)
    elif not any(m in portfolio.stderr.lower() for m in _PORTFOLIO_ABSENT_MARKS):
        # Present but unreadable (permission, ENOTDIR, symlink loop, ...): must
        # not pass as absent -> vacuously ready (179; PR 230 review).
        raise ImagePublishError(
            "portfolio_unreadable",
            f"{portfolio_path}: {portfolio.stderr.strip()[:200]}",
        )
    required, source_aliases, builds, approved = await _stored_image_inventory(
        session, storage, dataset=dataset, bundle_root=bundle_root, heartbeat=tick
    )
    return (
        list(
            dict.fromkeys(
                [*(ref for ref in refs if ref not in source_aliases), *required]
            )
        ),
        builds,
        approved,
    )


async def _stored_image_inventory(
    session: AsyncSession,
    storage: ObjectStorage,
    *,
    dataset: str,
    bundle_root: Path,
    heartbeat: Heartbeat | None = None,
) -> tuple[list[str], set[str], list[str], dict[str, str]]:
    """Collect stored task images and source builds with typed inventory refusals."""
    pinned = sa.exists().where(
        CanonicalDatasetTask.task_id == Task.task_id,
        CanonicalDatasetTask.task_digest == Task.digest,
    )
    source_runnable = sa.and_(
        Task.state == ReviewState.ACCEPTED,
        sa.or_(Task.superseded_by_task_id.is_(None), pinned),
    )
    rows = (
        await session.execute(
            sa.select(
                source_runnable,
                Task.archive_digest,
                Task.runtime_image_references,
                Task.runtime_image_policy,
            )
            .where(_stored_task_scope(dataset), Task.archive_digest.is_not(None))
            .distinct()
        )
    ).all()
    required: list[str] = []
    source_aliases: set[str] = set()
    builds: list[str] = []
    approved: dict[str, str] = {}
    for index, (runnable, digest, refs, policy) in enumerate(rows, start=1):
        if policy == "on_demand" and not runnable:
            continue
        if policy != "on_demand" and refs is not None:
            required.extend(refs)
            continue
        try:
            async with admission_view(storage, digest) as root:
                sources = await asyncio.to_thread(inspect_image_sources, root)
                if sources is None:
                    required.extend(
                        await asyncio.to_thread(inspect_image_references, root)
                    )
                elif runnable:
                    source_aliases.update(sources.aliases)
                    source_aliases.update(sources.base_images)
                    source_aliases.update(sources.external_images)
                    try:
                        dependencies = await asyncio.to_thread(
                            approved_source_images, root, sources
                        )
                    except ImageSourceError as exc:
                        raise ImagePublishError(
                            "source_image_approval", f"{digest}: {exc}"
                        ) from exc
                    approved.update(
                        (f"{digest}/source/{alias}", target)
                        for alias, target in dependencies.items()
                    )
                    builds.extend(
                        f"{digest}/{recipe.key}" for recipe in sources.recipes
                    )
        except ImageSourceError as exc:
            raise ImagePublishError("source_image_invalid", f"{digest}: {exc}") from exc
        except TooLarge as exc:
            raise ImagePublishError(
                "bundle_inventory_too_large", f"{digest}: {exc}"
            ) from exc
        if heartbeat and index % 25 == 0:
            heartbeat(f"{dataset}: {index}/{len(rows)} bundles inventoried")
    return list(dict.fromkeys(required)), source_aliases, builds, approved


async def dataset_source_builds(
    session: AsyncSession, storage: ObjectStorage, *, dataset: str, bundle_root: Path
) -> list[str]:
    _refs, _aliases, builds, _approved = await _stored_image_inventory(
        session, storage, dataset=dataset, bundle_root=bundle_root
    )
    return builds


async def unmapped_references(
    session: AsyncSession, references: list[str]
) -> list[str]:
    _, unmapped = await registry_image_map(session, references)
    return unmapped


async def current_mapping(
    session: AsyncSession, references: list[str]
) -> dict[str, str]:
    """Return registry bindings once each alias and target names a valid digest."""
    mapping, _ = await registry_image_map(session, references)
    _require_digest_aliases(mapping)
    return mapping


@dataclass(frozen=True)
class ImageReadiness:
    reference: str
    ready: bool
    #: `"mapped"` when ready; the action that would publish it otherwise; `None`
    #: with `detail` set when the image cannot even be planned (unbuildable).
    action: Action | None
    detail: str | None = None
    registry_ref: str | None = None


@dataclass(frozen=True)
class DatasetReadiness:
    dataset: str
    images: tuple[ImageReadiness, ...]

    @property
    def ready(self) -> bool:
        """A dataset with no referenced images is trivially ready."""
        return all(image.ready for image in self.images)

    @property
    def not_ready(self) -> tuple[ImageReadiness, ...]:
        return tuple(image for image in self.images if not image.ready)


async def dataset_images_ready(
    session: AsyncSession,
    storage: ObjectStorage,
    publisher: DatasetImagePublisher,
    *,
    dataset: str,
    dataset_dir: str,
    catalog_root: PurePosixPath,
    build_shell: Shell,
    bundle_root: Path,
    heartbeat: Heartbeat | None = None,
    force: bool = False,
    planning: bool = False,
) -> DatasetReadiness:
    """Report live registry readiness or the publication each reference needs.
    Planning propagates errors; force changes only shared-image plans."""
    references, builds, approved = await _dataset_image_inventory(
        session,
        storage,
        dataset=dataset,
        dataset_dir=dataset_dir,
        catalog_root=catalog_root,
        build_shell=build_shell,
        bundle_root=bundle_root,
        heartbeat=heartbeat,
    )
    if (
        not planning
        and not references
        and not await _dataset_is_known(session, dataset)
    ):
        # A typo names no images and would otherwise read as vacuously ready,
        # silently passing the CI/launcher gate (179; PR 230 review).
        raise ImagePublishError(
            "dataset_unknown",
            f"{dataset}: no such dataset (no images, stored tasks, or pipeline)",
        )
    mapping = await current_mapping(session, references)
    images: list[ImageReadiness] = []
    plans = publisher.plans(
        references,
        dataset_dir,
        dataset=dataset,
        session=session,
        mapped=mapping,
        force=force,
    )
    for reference in references:
        plan = await anext(plans)
        if isinstance(plan, ImagePublishError):
            if planning or plan.code in CONNECTIVITY_ERRORS:
                raise plan
            images.append(ImageReadiness(reference, False, None, plan.code))
        else:
            images.append(
                ImageReadiness(
                    reference,
                    plan.action == "mapped",
                    plan.action,
                    registry_ref=plan.registry_ref,
                )
            )
    probed: dict[str, str | None] = {}
    for reference, target in approved.items():
        if target not in probed:
            probed[target] = await publisher.registry_digest(target)
        ready = probed[target] == target.rsplit("@", 1)[1]
        images.append(
            ImageReadiness(
                reference,
                ready,
                "mapped" if ready else None,
                target,
                registry_ref=target,
            )
        )
    images.extend(
        ImageReadiness(build, True, "build_on_run", registry_ref="bundle")
        for build in builds
    )
    return DatasetReadiness(dataset, tuple(images))


async def _dataset_is_known(session: AsyncSession, dataset: str) -> bool:
    """A real dataset has an active pipeline definition or at least one stored task;
    a misspelled name has neither and must not read as ready (179; PR 230 review)."""
    pipeline = await session.scalar(
        sa.select(sa.literal(1))
        .where(
            DatasetPipelineDefinition.active.is_(True),
            sa.or_(
                DatasetPipelineDefinition.catalog_dataset_id == dataset,
                DatasetPipelineDefinition.catalog_dataset_id.like(
                    _dataset_suffix_pattern(dataset), escape="\\"
                ),
            ),
        )
        .limit(1)
    )
    if pipeline is not None:
        return True
    task = await session.scalar(
        sa.select(sa.literal(1))
        .select_from(Task)
        .where(_stored_task_scope(dataset))
        .limit(1)
    )
    return task is not None


class _ProbeBudget:
    """Bounds submit-time registry probes, which run while a request holds a DB
    connection: at most `slots` batches at once, each within `seconds` (PR 230)."""

    def __init__(self, slots: int, seconds: float) -> None:
        self.slots, self.seconds, self.active = slots, seconds, 0

    def try_take(self) -> bool:
        # Synchronous check-and-take: atomic in the event loop, never queues.
        if self.active >= self.slots:
            return False
        self.active += 1
        return True

    def release(self) -> None:
        self.active -= 1


_SUBMIT_PROBES = _ProbeBudget(
    slots=4, seconds=dataset_queue.IMAGE_LIVENESS_TIMEOUT.total_seconds()
)


def image_liveness_via(publisher: DatasetImagePublisher) -> ImageLiveness:
    """A submit-time liveness check: a ref counts dead only when the registry
    affirmatively lacks it; an unreachable registry fails open, never refusing (179)."""

    async def probe(references: set[str]) -> set[str]:
        dead: set[str] = set()
        for reference in references:
            if await publisher.registry_digest(reference) is None:
                dead.add(reference)
        return dead

    return _fail_open(probe)


def _fail_open(probe: ImageLiveness) -> ImageLiveness:
    async def check(references: set[str]) -> set[str]:
        if not _SUBMIT_PROBES.try_take():
            return set()  # every slot busy: fail open, never queue on a held connection
        try:
            return await asyncio.wait_for(
                probe(references), timeout=_SUBMIT_PROBES.seconds
            )
        except (ImagePublishError, TimeoutError):
            return set()  # registry trouble or a slow registry: fail open
        finally:
            _SUBMIT_PROBES.release()

    return check


def image_liveness_from_settings(
    api: ApiSettings, core: Settings
) -> ImageLiveness | None:
    """The submit-time liveness checker, or None when the flag is off or the
    publisher cannot be built -- misconfiguration must never break a submit."""
    if not api.image_liveness_check:
        return None
    if api.image_liveness_via_dataset_queue:
        # Imported here: temporal_control imports this module.
        from ge_api.services.temporal_control import dataset_workflow_client

        return _fail_open(dataset_workflow_client(core.temporal).probe_liveness)
    try:
        # docker/gcloud live on the build host when one is configured, so the
        # registry probe runs there too, not on the API/worker host.
        shell: Shell = (
            SshShell(api.image_build_host) if api.image_build_host else LocalShell()
        )
        publisher = DatasetImagePublisher(
            registry=batch_registry(api, core),
            catalog_root=PurePosixPath(api.dataset_catalog_root),
            build_shell=shell,
            registry_shell=shell,
            # One capped attempt: a submit-time probe fails open and must not wait.
            lookup_attempts=1,
        )
    except Exception:  # noqa: BLE001 -- misconfiguration must not break submits
        return None
    return image_liveness_via(publisher)


def image_liveness_strict(
    publisher: DatasetImagePublisher, heartbeat: Heartbeat | None = None
) -> ImageLiveness:
    """Inventory-time liveness: a registry error propagates (Temporal retries the
    whole inventory) rather than failing open, so a confirmed-dead image is always
    dropped and republished, never masked by a sibling's error (179; PR 230 review)."""
    tick = heartbeat or (lambda _: None)

    async def check(references: set[str]) -> set[str]:
        dead: set[str] = set()
        for reference in references:
            tick(reference)  # long sequential probes must not starve the heartbeat
            if await publisher.registry_digest(reference) is None:
                dead.add(reference)
        return dead

    return check


ImagePublishStarter = Callable[[str], Awaitable[str | None]]

__all__ = [
    "AMD64",
    "Action",
    "DatasetImagePublisher",
    "DatasetReadiness",
    "Heartbeat",
    "ImageReadiness",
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
    "contained_dataset_dir",
    "current_mapping",
    "dataset_dir_for",
    "dataset_image_references",
    "dataset_images_ready",
    "image_liveness_via",
    "record_registry_image",
    "registry_ref_for",
    "unmapped_references",
]
