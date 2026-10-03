"""Resolve a submission's sandbox selection into `(environment, kwargs)`.

All `gcpbatch` refusals happen here, at submit, while the caller is still on
the line: estate names unset on this deployment, a task the grader phase
cannot regrade, or a task store a Batch VM cannot read. Nothing about the
platform GCP credential is consulted -- that stays inside the worker's runner.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Any, Protocol, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.catalog import EnvironmentImage, TaskEnvironmentImage
from ge_api.schemas import SandboxSelection
from ge_api.services.jobs import JobSubmissionRefused
from ge_api.services.regrade import task_regrade_reasons
from ge_api.services.task_runtime import (
    COMPOSE_FILES,
    compose_built_services,
    inspect_image_references,
    inspect_task_runtime,
)
from ge_core.adapters.gcp_batch_runner import gpu_reasons, preflight_reasons
from ge_core.bundle import LegacyTarballBundle, admission_view
from ge_core.config import MeterSettings, RunnerEnvironment, Settings, StorageBackend
from ge_core.gcp_batch.gpus import task_gpu_requests
from ge_core.gcp_batch.manifest import CasLocation
from ge_core.harbor.image_sources import (
    ImageSourceError,
    ImageSources,
    inspect_image_sources,
)
from ge_core.harbor.source_approval import (
    approved_mirrors,
    approved_source_images,
    image_digest,
)
from ge_core.harbor.source_network import read_build_network_policy
from ge_core.models.catalog import ImageDigestSource
from ge_core.models.review import ReviewState
from ge_core.models.sandbox_images import CENTRAL_REPOSITORY, require_registry_digest
from ge_core.ports.storage import ObjectStorage
from ge_core.task_resources import task_resources
from ge_core.task_tree import TaskPath

logger = logging.getLogger(__name__)


@contextmanager
def _timed_stage(stage: str, *, context: str):
    """One INFO line per submit pre-flight stage with elapsed ms (427): the
    request took 76s with nothing logging where the time went."""
    started = time.monotonic()
    try:
        yield
    finally:
        elapsed_ms = round((time.monotonic() - started) * 1000)
        logger.info(
            "run-group preflight stage=%s context=%s elapsed_ms=%d",
            stage,
            context,
            elapsed_ms,
        )


GCPBATCH = RunnerEnvironment.GCPBATCH.value
EC2 = RunnerEnvironment.EC2.value


@asynccontextmanager
async def _admission(
    storage: ObjectStorage, archive_digest: str, lane: str
) -> AsyncIterator[TaskPath]:
    """`admission_view` for a batch lane: a legacy tarball is refused by name."""
    try:
        async with admission_view(storage, archive_digest) as root:
            yield root
    except LegacyTarballBundle as exc:
        raise JobSubmissionRefused(f"{lane} refused at submit: {exc}") from exc


#: Starts the dataset image publish workflow for a task org; returns
#: `(workflow_id, run_id)` so a caller can bind an await to the exact run
#: that started (422), or `None` when no publisher is configured.
ImagePublishStarter = Callable[[str], Awaitable[tuple[str, str | None] | None]]
#: Given registry refs (`repo@digest`), returns the subset no longer live in the
#: registry -- a stale `environment_images` row whose image was deleted (179).
ImageLiveness = Callable[[set[str]], Awaitable[set[str]]]


class ImagePublishPending(JobSubmissionRefused):
    """Raised instead of a plain refusal when the *only* reason is local-only
    images and the publish workflow just started (422): the caller should hold
    the job rather than fail the submission outright."""

    def __init__(
        self,
        *,
        dataset: str,
        workflow_id: str,
        run_id: str | None,
        environment_kwargs: dict[str, Any],
    ) -> None:
        super().__init__(f"waiting for image publish {workflow_id}")
        self.dataset = dataset
        self.workflow_id = workflow_id
        self.run_id = run_id
        self.environment_kwargs = environment_kwargs


class SandboxPreflightPending(JobSubmissionRefused):
    """A gcpbatch task whose images are mapped and frozen at submit but not yet
    probed for liveness (427); the worker probes those exact digests at claim."""

    def __init__(self, *, environment_kwargs: dict[str, Any]) -> None:
        super().__init__("gcpbatch image liveness deferred to worker preflight")
        self.environment_kwargs = environment_kwargs


async def _demote_stale(
    mapping: dict[str, str], liveness: ImageLiveness | None
) -> tuple[dict[str, str], list[str]]:
    """Drop mapped refs whose digest the registry no longer has, so the caller
    refuses them like an unmapped image instead of dying mid-trial (179)."""
    if not mapping or liveness is None:
        return mapping, []
    dead = await liveness(set(mapping.values()))
    if not dead:
        return mapping, []
    stale = [ref for ref, target in mapping.items() if target in dead]
    live = {ref: target for ref, target in mapping.items() if ref not in stale}
    return live, stale


async def demote_stale_images(
    mapping: dict[str, str], liveness: ImageLiveness | None
) -> tuple[dict[str, str], list[str]]:
    """Public entry point onto `_demote_stale` for the worker's deferred
    sandbox preflight (427): the registry liveness probe it runs at claim
    time instead of inside the submit request."""
    return await _demote_stale(mapping, liveness)


class StoredRunSubject(Protocol):
    @property
    def archive_digest(self) -> str | None: ...

    @property
    def org(self) -> str: ...

    #: `None` for a `DraftRunSubject` -- a task never published, let alone
    #: reviewed. Only a persisted `Task` row carries a real id here.
    @property
    def task_id(self) -> UUID | None: ...

    @property
    def state(self) -> ReviewState: ...


def local_image_references(root: TaskPath) -> list[str]:
    """Every bundle image that a VM cannot pull as written."""
    return list(inspect_image_references(root))


def _admission_sources(root: TaskPath, provider: str) -> ImageSources | None:
    """The task's source-build images, refused when its build policy is invalid."""
    try:
        sources = inspect_image_sources(root)
        if sources is not None:
            read_build_network_policy(root)
        return sources
    except ImageSourceError as exc:
        raise JobSubmissionRefused(
            f"{provider} refused at submit: invalid task image source: {exc}"
        ) from exc


def _approved_sources(
    root: TaskPath,
    sources: ImageSources,
    task: StoredRunSubject,
    provider: str,
    selected: dict[str, str] | None = None,
) -> dict[str, str]:
    """The approved base for each source recipe on *provider*."""
    if task.task_id is None or task.state is not ReviewState.ACCEPTED:
        raise JobSubmissionRefused(
            f"{provider} source builds require a published, accepted task version"
        )
    try:
        approved = approved_source_images(root, sources)
        return (
            approved
            if selected is None
            else approved_mirrors(approved, {**approved, **selected})
        )
    except ImageSourceError as exc:
        raise JobSubmissionRefused(f"{provider} source image approval: {exc}") from exc


async def _live_source_images(
    mapping: dict[str, str], liveness: ImageLiveness | None
) -> dict[str, str]:
    live, stale = await _demote_stale(mapping, liveness)
    if stale:
        raise JobSubmissionRefused(
            f"source image approval is no longer available: {', '.join(stale)}"
        )
    return live


def _require_source_build_bootstrap(settings: Settings) -> None:
    if not settings.gcpbatch.egress_sidecar_image:
        raise JobSubmissionRefused(
            "gcpbatch source builds require a configured trusted egress sidecar"
        )


async def registry_image_map(
    session: AsyncSession, references: list[str], *, task_id: UUID | None = None
) -> tuple[dict[str, str], list[str]]:
    """`(local ref -> registry@digest, unmapped refs)` from `environment_images`."""
    mapping, missing, _ambiguous = await registry_image_bindings(
        session, references, task_id=task_id
    )
    return mapping, missing


async def registry_image_bindings(
    session: AsyncSession, references: list[str], *, task_id: UUID | None = None
) -> tuple[dict[str, str], list[str], set[str]]:
    """`registry_image_map` plus the refs a task binds to more than one digest,
    which stay unmapped and must never fall back to a global lookup."""
    if not references:
        return {}, [], set()
    query = sa.select(EnvironmentImage)
    if task_id is not None:
        query = query.where(
            sa.exists().where(
                TaskEnvironmentImage.task_id == task_id,
                TaskEnvironmentImage.image_id == EnvironmentImage.image_id,
            )
        )
    rows = await session.scalars(
        query.where(
            EnvironmentImage.reference.in_(references),
            EnvironmentImage.registry_host.is_not(None),
            EnvironmentImage.resolved_digest.is_not(None),
            EnvironmentImage.digest_source == ImageDigestSource.REGISTRY_DIGEST,
        ).order_by(
            EnvironmentImage.resolved_at.desc().nulls_last(),
            EnvironmentImage.image_id.desc(),
        )
    )
    # Task bindings must be unambiguous; legacy publication lookups use newest first.
    mapping: dict[str, str] = {}
    ambiguous: set[str] = set()
    for row in rows:
        target = f"{row.repository}@{row.resolved_digest}"
        if (
            task_id is not None
            and row.reference in mapping
            and mapping[row.reference] != target
        ):
            ambiguous.add(row.reference)
        mapping.setdefault(row.reference, target)
    for reference in ambiguous:
        mapping.pop(reference, None)
    return mapping, [r for r in references if r not in mapping], ambiguous


def gateway_reach_reasons(meter: MeterSettings, environment: str) -> list[str]:
    """Why a container on `environment` could not dial the platform gateway."""
    host = meter.cloud_unreachable_host(environment)
    if host is None:
        return []
    return [
        f"gateway address {host} is not reachable from {environment} VMs; set "
        f"GE_METER__LITELLM_RUNTIME_BASE_URLS for {environment}"
    ]


async def _ec2_sandbox(
    task: StoredRunSubject,
    *,
    settings: Settings,
    storage: ObjectStorage | None,
    session: AsyncSession | None,
    gateway: str | None,
    catalog: asyncio.Lock | None = None,
) -> dict[str, Any]:
    """An `ec2` job's frozen images, size and the smallest instance row that fits;
    `catalog` serializes session use when a group admits tasks concurrently."""
    reasons = [f"lane is not configured: set {name}" for name in settings.ec2.missing()]
    if gateway == "litellm":
        reasons.extend(gateway_reach_reasons(settings.meter, EC2))
    if storage is None or task.archive_digest is None:
        reasons.append("task has no stored bundle to run")
    if session is None:
        reasons.append("image freezing requires the catalog session")
    if reasons:
        raise JobSubmissionRefused(f"{EC2} refused at submit: " + "; ".join(reasons))
    assert storage is not None and session is not None and task.archive_digest
    async with _admission(storage, task.archive_digest, EC2) as root:
        if _admission_sources(root, EC2) is not None:
            # Harbor would build it on the VM, whose group allows all egress.
            raise JobSubmissionRefused(
                f"{EC2} refused at submit: a source-built task image needs its build "
                "network enforced, which this lane cannot do; run it on gcpbatch"
            )
        # A role Dockerfile Harbor builds here is not refused: its base is frozen to a
        # registry digest below, and its RUN steps reach no network the task's own
        # test.sh lacks in that container (Codex PR 618 finding, reverted 2026-10-02).
        if built := compose_built_services(root):
            # No freeze reads a compose build context, so its base would be unpinned.
            raise JobSubmissionRefused(
                f"{EC2} refused at submit: Harbor builds on the VM, from an unpinned "
                f"base, {', '.join(built)}; publish a prebuilt image for it"
            )
        async with catalog or contextlib.nullcontext():
            kwargs = await _docker_images_from(root, task, session, lane=EC2)
            # Frozen digests size by identity, so a task with no id yet is sized too.
            image_bytes = await _recorded_image_bytes(
                session, list(kwargs.get("images", {}).values()), task_id=task.task_id
            )
        try:
            resources = task_resources(root, image_bytes=image_bytes)
        except ValueError as exc:
            raise JobSubmissionRefused(f"{EC2} refused at submit: {exc}") from exc
    if resources.disk_gib > settings.ec2.max_disk_gib:
        raise JobSubmissionRefused(
            f"{EC2} refused at submit: the task needs a {resources.disk_gib} GiB disk, "
            f"more than GE_EC2__MAX_DISK_GIB ({settings.ec2.max_disk_gib})"
        )
    size = settings.ec2.size_for(resources.vcpus, resources.memory_mib)
    if size is None:
        raise JobSubmissionRefused(
            f"{EC2} refused at submit: the task needs {resources.vcpus} vCPUs and "
            f"{resources.memory_mib} MiB, more than any GE_EC2__INSTANCE_TYPES row"
        )
    # `machine_type` and `disk_gb` are the job row's columns, read back for the lane.
    return {
        **kwargs,
        "resources": resources.model_dump(),
        "machine_type": size.name,
        "disk_gb": resources.disk_gib,
    }


async def resolve_sandbox(
    selection: SandboxSelection | None,
    *,
    settings: Settings,
    storage: ObjectStorage,
    task: StoredRunSubject,
    session: AsyncSession | None = None,
    image_publisher: ImagePublishStarter | None = None,
    image_liveness: ImageLiveness | None = None,
    gateway: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """The `(environment, environment_kwargs)` pair a job row records."""
    if selection is None:
        # A request that names no sandbox runs on the configured runner; when
        # that runner is Docker it freezes exactly like an explicit selection.
        environment = settings.runner.environment.value
        if environment == EC2:
            return EC2, await _ec2_sandbox(
                task,
                settings=settings,
                storage=storage,
                session=session,
                gateway=gateway,
            )
        if environment != RunnerEnvironment.DOCKER.value:
            return environment, {}
        return environment, await _docker_frozen_images(
            task, storage=storage, session=session
        )
    if selection.provider == "docker":
        return RunnerEnvironment.DOCKER.value, await _docker_frozen_images(
            task, storage=storage, session=session
        )
    if selection.provider == EC2:
        return EC2, await _ec2_sandbox(
            task, settings=settings, storage=storage, session=session, gateway=gateway
        )

    kwargs: dict[str, Any] = dict(selection.kwargs())
    # The UI names only the provider; the estate comes from configuration.
    for key, value in (
        ("project_id", settings.gcpbatch.project),
        ("region", settings.gcpbatch.region),
    ):
        if not kwargs.get(key) and value:
            kwargs[key] = value
    task_cas = (
        CasLocation(bucket=settings.storage.bucket, project=settings.storage.project)
        if settings.storage.backend is StorageBackend.GCS
        and settings.storage.bucket
        and settings.storage.project
        else None
    )
    reasons = preflight_reasons(
        settings.gcpbatch, task_cas=task_cas, environment_kwargs=kwargs
    )
    if gateway == "litellm":
        reasons.extend(gateway_reach_reasons(settings.meter, GCPBATCH))
    if task.archive_digest is None:
        reasons.append("task has no stored bundle to run")
    else:
        async with _admission(storage, task.archive_digest, GCPBATCH) as root:
            toml_path = root / "task.toml"
            if not toml_path.is_file():
                reasons.append("task bundle has no task.toml")
            else:
                reasons.extend(task_regrade_reasons(toml_path.read_text()))
                kwargs.update(_task_gpus(toml_path.read_text()))
                reasons.extend(gpu_reasons(settings.gcpbatch, kwargs))
            sources = (
                _admission_sources(root, GCPBATCH) if toml_path.is_file() else None
            )
            approved = (
                _approved_sources(root, sources, task, GCPBATCH)
                if sources is not None
                else None
            )
            local_refs = [] if sources is not None else local_image_references(root)
        if approved is not None:
            kwargs["images"] = await _live_source_images(approved, image_liveness)
            _require_source_build_bootstrap(settings)
        if local_refs and session is None:
            reasons.append("image mapping needs a database session")
        elif local_refs:
            assert session is not None
            mapping, unmapped = await registry_image_map(session, local_refs)
            mapping, stale = await _demote_stale(mapping, image_liveness)
            unmapped = [*unmapped, *stale]
            if unmapped:
                # A clean `reasons` here means images are the *only* refusal
                # (422): hold the job for the publish instead of failing it.
                only_images_refused = not reasons
                unmapped_reasons, started = await _unmapped_reasons(
                    unmapped, task.org, image_publisher
                )
                if only_images_refused and started is not None:
                    raise ImagePublishPending(
                        dataset=task.org,
                        workflow_id=started[0],
                        run_id=started[1],
                        environment_kwargs=dict(kwargs),
                    )
                reasons.extend(unmapped_reasons)
            if mapping:
                kwargs["images"] = {**kwargs.get("images", {}), **mapping}
    if reasons:
        raise JobSubmissionRefused("gcpbatch refused at submit: " + "; ".join(reasons))
    return GCPBATCH, kwargs


def _retain_runtime(
    task: StoredRunSubject, root: TaskPath
) -> tuple[str | None, bool | None, list[str] | None]:
    """Index one task's runtime facts from its admission files and retain them."""
    try:
        requirements = inspect_task_runtime(root)
    except Exception as exc:  # noqa: BLE001 -- unindexable stays "not indexed"
        logger.warning(
            "runtime index at submit failed for %s: %s", task.org, type(exc).__name__
        )
        return None, None, None
    refs = list(requirements.image_references)
    for attribute, value in (
        ("runtime_verifier_environment_mode", requirements.verifier_environment_mode),
        ("runtime_has_explicit_steps", requirements.has_explicit_steps),
        ("runtime_image_references", refs),
        ("runtime_image_policy", requirements.image_policy),
    ):
        if hasattr(task, attribute):
            setattr(task, attribute, value)
    return requirements.verifier_environment_mode, requirements.has_explicit_steps, refs


def _task_gpus(task_toml: str) -> dict[str, Any]:
    """The `gpus` sandbox kwarg for a task's declared GPUs; empty when it needs none.
    A task.toml Harbor cannot read is refused here, never admitted as a CPU task."""
    try:
        requests = task_gpu_requests(task_toml)
    except ValueError as exc:
        raise JobSubmissionRefused(
            f"gcpbatch refused at submit: task.toml GPUs unreadable: {exc}"
        ) from exc
    if not requests:
        return {}
    return {
        "gpus": {phase: req.model_dump(mode="json") for phase, req in requests.items()}
    }


#: Compose pull policies that keep a staged image; anything else re-pulls.
_FROZEN_PULL_POLICIES = frozenset({"missing", "if_not_present", "never"})


def _compose_pull_policies(root: TaskPath) -> dict[str, str]:
    """`service -> pull_policy` for every compose service that would re-pull."""
    import yaml

    offending: dict[str, str] = {}
    for name in COMPOSE_FILES:
        path = root / name
        if not path.is_file():
            continue
        try:
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            continue
        services = document.get("services") if isinstance(document, dict) else None
        if not isinstance(services, dict):
            continue
        for service, body in services.items():
            policy = body.get("pull_policy") if isinstance(body, dict) else None
            if isinstance(policy, str) and policy not in _FROZEN_PULL_POLICIES:
                offending[str(service)] = policy
    return offending


async def bound_references(
    session: AsyncSession, references: list[str], *, task_id: UUID
) -> set[str]:
    """Refs this task version is linked to at all, resolved or not; ingest
    persists unresolved links too (`_link_images`), and those never fall back."""
    if not references:
        return set()
    rows = await session.scalars(
        sa.select(EnvironmentImage.reference)
        .join(
            TaskEnvironmentImage,
            TaskEnvironmentImage.image_id == EnvironmentImage.image_id,
        )
        .where(
            TaskEnvironmentImage.task_id == task_id,
            EnvironmentImage.reference.in_(references),
        )
    )
    return set(rows)


async def _docker_frozen_images(
    task: StoredRunSubject,
    *,
    storage: ObjectStorage | None,
    session: AsyncSession | None,
) -> dict[str, Any]:
    """Bare `docker_image` tags -> pinned central-registry references, so the
    Docker lane stages them instead of letting Docker fall back to Docker Hub."""
    if storage is None or task.archive_digest is None:
        return {}
    if session is None:
        raise JobSubmissionRefused(
            "docker refused at submit: image freezing requires the catalog session"
        )
    async with AsyncExitStack() as stack:
        try:
            root = await stack.enter_async_context(
                admission_view(storage, task.archive_digest)
            )
        except FileNotFoundError as exc:
            # No such object: the worker cannot materialise it either, so Harbor
            # never sees a bare tag. Anything else is transient and must not admit
            # a job the worker could later run unfrozen (Codex security, PR 345).
            logger.warning("docker image freeze skipped for %s: %s", task.org, exc)
            return {}
        except Exception as exc:  # noqa: BLE001 -- refused, never admitted unfrozen
            raise JobSubmissionRefused(
                "docker refused at submit: task bundle unreadable while freezing "
                f"images ({type(exc).__name__}); retry the submission"
            ) from exc
        return await _docker_images_from(root, task, session)


def _require_stageable(reference: str, lane: str, subject: str) -> None:
    """The local Docker lane stages any digest-pinned image and verifies the pull;
    every other host lane (ec2) pulls only pinned central-registry images."""
    try:
        if lane == RunnerEnvironment.DOCKER.value:
            image_digest(reference)
        else:
            require_registry_digest(reference, CENTRAL_REPOSITORY)
    except (ImageSourceError, ValueError) as exc:
        need = (
            "is not digest-pinned"
            if lane == RunnerEnvironment.DOCKER.value
            else f"is not a pinned central registry image, which the {lane} lane "
            "requires; mirror it into the central registry (the docker lane "
            "stages a pinned public image as it is)"
        )
        raise JobSubmissionRefused(
            f"{lane} refused at submit: {subject} {need}"
        ) from exc


async def _docker_images_from(
    root: TaskPath,
    task: StoredRunSubject,
    session: AsyncSession,
    *,
    lane: str = RunnerEnvironment.DOCKER.value,
) -> dict[str, Any]:
    """Freeze every image a host lane's Harbor pulls to its central-registry digest."""
    policies = _compose_pull_policies(root)
    if policies:
        raise JobSubmissionRefused(
            f"{lane} refused at submit: "
            + "; ".join(
                f"compose service {service!r} sets pull_policy {policy!r}, which "
                "re-pulls a frozen image from its registry at run time"
                for service, policy in sorted(policies.items())
            )
        )
    sources = _admission_sources(root, lane)
    if sources is not None:
        # The local lane has no source builder (build_job_runner): Harbor builds
        # the Dockerfile itself, so its approved bases are staged like any image;
        # approval already requires a digest, which the worker pulls and verifies.
        # Review (PR 652): aliases share one daemon, as central approvals already did;
        # only an operator's own docker stack runs this lane (the hosted VM allows
        # gcpbatch and ec2), so a reviewed task retagging another's base mid-build
        # needs both on one local daemon at once; a follow-up pins build contexts.
        approved = _approved_sources(root, sources, task, lane)
        for base, target in sorted(approved.items()):
            _require_stageable(target, lane, f"approved source for {base!r}")
        return {"images": approved}
    refs = local_image_references(root)
    images, missing, ambiguous = await registry_image_bindings(
        session, refs, task_id=task.task_id
    )
    for pinned in inspect_image_references(root, include_pinned=True):
        if pinned in refs:
            continue
        # Review (PR 652): a pinned ref is the author's reviewed choice, not a source
        # approval; gcpbatch already pulls it as written, the docker worker pulls only
        # that digest, checks its RepoDigest, and lends the token to central refs only.
        _require_stageable(pinned, lane, f"image {pinned!r}")
        images[pinned] = pinned
    if ambiguous:
        raise JobSubmissionRefused(
            f"{lane} refused at submit: "
            + "; ".join(
                f"image {ref!r} is bound to more than one central registry digest "
                "for this task version"
                for ref in sorted(ambiguous)
            )
        )
    if missing and task.task_id is not None:
        # Only refs this version never bound fall back to the newest published
        # digest; a bound-but-unresolved link stays this version's, unfrozen.
        bound = await bound_references(session, missing, task_id=task.task_id)
        if bound:
            raise JobSubmissionRefused(
                f"{lane} refused at submit: "
                + "; ".join(
                    f"image {ref!r} is bound to this task version without a "
                    "central registry digest; publish and re-review the version"
                    for ref in sorted(bound)
                )
            )
        fallback, missing = await registry_image_map(session, missing)
        images.update(fallback)
    if missing:
        raise JobSubmissionRefused(
            f"{lane} refused at submit: "
            + "; ".join(
                f"image {ref!r} has no recorded central registry digest; "
                "publish it with `ge-ingest dataset-images publish`"
                for ref in missing
            )
        )
    return {"images": images} if images else {}


async def resolve_run_group_sandboxes(
    selection: SandboxSelection,
    *,
    settings: Settings,
    tasks: list[StoredRunSubject],
    session: AsyncSession,
    image_publisher: ImagePublishStarter | None = None,
    image_liveness: ImageLiveness | None = None,
    gateway: str | None = None,
    storage: ObjectStorage | None = None,
) -> list[tuple[str, dict[str, Any]] | ImagePublishPending | SandboxPreflightPending]:
    """Resolve a group from indexed facts; a task never indexed is indexed now
    from its stored bundle when `storage` is given, never admitted blind (166).

    A per-task `ImagePublishPending` entry (422) means that one task's only
    refusal was local-only images and its publish started; the caller holds
    that task's job instead of failing the whole group. A per-task
    `SandboxPreflightPending` entry (427) carries that task's frozen images,
    whose liveness the worker probes at claim instead of this call."""
    if selection.provider == "docker":
        return [
            (
                RunnerEnvironment.DOCKER.value,
                await _docker_frozen_images(task, storage=storage, session=session),
            )
            for task in tasks
        ]
    if selection.provider == EC2:
        # Bundle reads overlap, bounded as on gcpbatch; the session is taken in turn.
        reads, catalog = asyncio.Semaphore(_ADMISSION_READS), asyncio.Lock()

        async def admit(task: StoredRunSubject) -> dict[str, Any]:
            """One task's EC2 admission inside the group's read bound."""
            async with reads:
                return await _ec2_sandbox(
                    task,
                    settings=settings,
                    storage=storage,
                    session=session,
                    gateway=gateway,
                    catalog=catalog,
                )

        # All admissions settle before a refusal is raised; none outlives the request.
        settled = await asyncio.gather(
            *(admit(task) for task in tasks), return_exceptions=True
        )
        if failed := next((o for o in settled if isinstance(o, BaseException)), None):
            raise failed
        return [(EC2, cast(dict[str, Any], kwargs)) for kwargs in settled]

    kwargs: dict[str, Any] = dict(selection.kwargs())
    for key, value in (
        ("project_id", settings.gcpbatch.project),
        ("region", settings.gcpbatch.region),
    ):
        if not kwargs.get(key) and value:
            kwargs[key] = value
    task_cas = (
        CasLocation(bucket=settings.storage.bucket, project=settings.storage.project)
        if settings.storage.backend is StorageBackend.GCS
        and settings.storage.bucket
        and settings.storage.project
        else None
    )
    reasons = preflight_reasons(
        settings.gcpbatch, task_cas=task_cas, environment_kwargs=kwargs
    )
    if gateway == "litellm":
        reasons.extend(gateway_reach_reasons(settings.meter, GCPBATCH))
    if reasons:
        raise JobSubmissionRefused("gcpbatch refused at submit: " + "; ".join(reasons))

    # Every stored task's admission files are read, concurrently; the bundle,
    # never a stale row, decides source approval (297), and nothing else is read.
    stored = [task for task in tasks if storage is not None and task.archive_digest]
    reads = asyncio.Semaphore(_ADMISSION_READS)

    async def inspect(task: StoredRunSubject) -> _GroupFacts:
        assert storage is not None and task.archive_digest is not None
        async with reads:
            return await _group_facts(task, storage)

    with _timed_stage("admission_files", context=f"{len(stored)} tasks"):
        outcomes = await asyncio.gather(
            *(inspect(task) for task in stored), return_exceptions=True
        )
    facts = dict(zip(map(id, stored), outcomes, strict=True))
    task_refs: list[list[str]] = []
    task_images: dict[str, dict[str, str]] = {}
    task_gpus: dict[str, dict[str, Any]] = {}
    for task in tasks:
        found = facts.get(id(task))
        if isinstance(found, BaseException):
            raise found
        if found is not None and found.gpus:
            refused = gpu_reasons(settings.gcpbatch, {**kwargs, **found.gpus})
            if refused:
                raise JobSubmissionRefused(
                    "gcpbatch refused at submit: " + "; ".join(refused)
                )
            task_gpus[task.archive_digest or ""] = found.gpus
        mode = getattr(task, "runtime_verifier_environment_mode", None)
        has_steps = getattr(task, "runtime_has_explicit_steps", None)
        refs = getattr(task, "runtime_image_references", None)
        sources = None
        live_refs: list[str] | None = None
        if found is not None:
            sources, live_refs = found.sources, found.refs
            if found.approved is not None:
                # 427: frozen now; their liveness is probed at claim, not here.
                task_images[task.archive_digest or ""] = found.approved
                _require_source_build_bootstrap(settings)
            if mode is None or has_steps is None or refs is None:
                mode, has_steps, refs = found.runtime
        elif getattr(task, "runtime_image_policy", None) == "on_demand":
            raise JobSubmissionRefused(
                "source image approval requires the immutable stored bundle"
            )
        if mode is None or has_steps is None or refs is None:
            if settings.gcpbatch.require_task_runtime_metadata or sources is not None:
                raise JobSubmissionRefused(
                    "gcpbatch refused at submit: task runtime metadata is not indexed"
                )
            if task.archive_digest is None:
                raise JobSubmissionRefused(
                    "gcpbatch refused at submit: task has no stored bundle to run"
                )
            task_refs.append([])
            continue
        task_reasons: list[str] = []
        if task.archive_digest is None:
            task_reasons.append("task has no stored bundle to run")
        if has_steps:
            task_reasons.append(
                "task has [[steps]]; Harbor regrade does not support multi-step tasks"
            )
        if mode != "separate":
            task_reasons.append(
                "task verifier resolves to shared mode; the grader phase needs "
                '[verifier] environment_mode = "separate" so it can grade from '
                "recorded artifacts"
            )
        if task_reasons:
            raise JobSubmissionRefused(
                "gcpbatch refused at submit: " + "; ".join(task_reasons)
            )
        task_refs.append(list(refs if live_refs is None else live_refs))

    all_refs = list(dict.fromkeys(ref for refs in task_refs for ref in refs))
    with _timed_stage("image_map", context=f"{len(tasks)} tasks, {len(all_refs)} refs"):
        mapping, _unmapped = await registry_image_map(session, all_refs)
    # 427: the mapping is frozen on the job here; only its liveness probe
    # (up to 30 s a call) moves to the worker's claim.
    resolved: list[
        tuple[str, dict[str, Any]] | ImagePublishPending | SandboxPreflightPending
    ] = []
    for task, refs in zip(tasks, task_refs, strict=True):
        unmapped = [ref for ref in refs if ref not in mapping]
        if unmapped:
            # Every other per-task and group-wide reason already raised above,
            # so this task's only refusal is local-only images (422).
            unmapped_reasons, started = await _unmapped_reasons(
                unmapped, task.org, image_publisher
            )
            if started is None:
                raise JobSubmissionRefused(
                    "gcpbatch refused at submit: " + "; ".join(unmapped_reasons)
                )
            resolved.append(
                ImagePublishPending(
                    dataset=task.org,
                    workflow_id=started[0],
                    run_id=started[1],
                    environment_kwargs={
                        **kwargs,
                        **task_gpus.get(task.archive_digest or "", {}),
                    },
                )
            )
            continue
        child_kwargs = {**kwargs, **task_gpus.get(task.archive_digest or "", {})}
        child_images = dict(task_images.get(task.archive_digest or "", {}))
        child_images.update({ref: mapping[ref] for ref in refs})
        if child_images:
            child_kwargs["images"] = child_images
            resolved.append(SandboxPreflightPending(environment_kwargs=child_kwargs))
        else:
            resolved.append((GCPBATCH, child_kwargs))
    return resolved


#: Concurrent admission-file reads per run-group submit (40 apex tasks: 1.6 s).
_ADMISSION_READS = 16


@dataclass(frozen=True, slots=True)
class _GroupFacts:
    sources: ImageSources | None
    approved: dict[str, str] | None
    refs: list[str]
    runtime: tuple[str | None, bool | None, list[str] | None]
    gpus: dict[str, Any]


async def _group_facts(task: StoredRunSubject, storage: ObjectStorage) -> _GroupFacts:
    assert task.archive_digest is not None
    async with _admission(storage, task.archive_digest, GCPBATCH) as root:
        sources = _admission_sources(root, GCPBATCH)
        approved = (
            _approved_sources(root, sources, task, GCPBATCH)
            if sources is not None
            else None
        )
        refs = [] if sources is not None else local_image_references(root)
        indexed = None not in (
            getattr(task, "runtime_verifier_environment_mode", None),
            getattr(task, "runtime_has_explicit_steps", None),
            getattr(task, "runtime_image_references", None),
        )
        runtime = (None, None, None) if indexed else _retain_runtime(task, root)
        toml_path = root / "task.toml"
        gpus = _task_gpus(toml_path.read_text()) if toml_path.is_file() else {}
    return _GroupFacts(sources, approved, refs, runtime, gpus)


async def _unmapped_reasons(
    unmapped: list[str], dataset: str, publisher: ImagePublishStarter | None
) -> tuple[list[str], tuple[str, str | None] | None]:
    """Name each local-only image, and start publishing them when a publisher
    exists. The second return is `(workflow_id, run_id)` when a publish
    actually started, so a caller can hold the job on it (422)."""
    started: tuple[str, str | None] | None = None
    failure: str | None = None
    if publisher is not None:
        try:
            with _timed_stage("publish_start", context=dataset):
                started = await publisher(dataset)
        except Exception as exc:  # noqa: BLE001 -- the refusal must still name the images
            failure = f"{type(exc).__name__}: {exc}"[:200]
    reasons = [
        f"image {ref!r} is local-only with no pushed registry digest; a Batch VM "
        "cannot pull it"
        for ref in unmapped
    ]
    if started is not None:
        reasons.append(
            f"publishing {dataset!r} images now (workflow {started[0]}); "
            "resubmit when it completes"
        )
    else:
        reasons.append(
            f"run `ge-ingest dataset-images publish {dataset}`"
            + (f" (auto-publish unavailable: {failure})" if failure else "")
        )
    return reasons, started


async def _recorded_image_bytes(
    session: AsyncSession | None, references: Sequence[str], *, task_id: UUID | None
) -> int:
    """Sum this task's images' recorded sizes (best-effort; 0 for the unknown),
    so a VM lane's disk reservation covers what the host will actually pull."""
    if session is None or not references:
        return 0
    pinned = {
        reference: reference.rpartition("@")[::2]
        for reference in references
        if re.fullmatch(r".+@sha256:[0-9a-f]{64}", reference)
    }
    immutable = sa.or_(
        sa.false(),
        *(
            sa.or_(
                EnvironmentImage.reference == reference,
                sa.and_(
                    EnvironmentImage.resolved_digest == digest,
                    EnvironmentImage.repository == repository,
                ),
            )
            for reference, (repository, digest) in pinned.items()
        ),
    )
    rows = await session.scalars(
        sa.select(EnvironmentImage).where(
            EnvironmentImage.size_bytes.is_not(None),
            sa.or_(
                immutable,
                sa.and_(
                    EnvironmentImage.reference.in_(set(references) - pinned.keys()),
                    sa.exists().where(
                        TaskEnvironmentImage.task_id == task_id,
                        TaskEnvironmentImage.image_id == EnvironmentImage.image_id,
                    ),
                ),
            ),
        )
    )
    sizes: dict[str, int] = {}
    for row in rows:
        assert row.size_bytes is not None
        # Size came from inspecting reference; first RepoDigest may name a copy.
        identity = (
            pinned[row.reference][1]
            if row.reference in pinned
            else row.resolved_digest or row.reference
        )
        sizes[identity] = max(sizes.get(identity, 0), row.size_bytes)
    return sum(sizes.values())
