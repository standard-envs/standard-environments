"""Resolve a submission's sandbox selection into `(environment, kwargs)`.

All `gcpbatch` refusals happen here, at submit, while the caller is still on
the line: estate names unset on this deployment, a task the grader phase
cannot regrade, or a task store a Batch VM cannot read. Nothing about the
platform GCP credential is consulted for those checks. Local source bootstrap
freezes the configured helper with application ADC; runners own execution.
"""

from __future__ import annotations

import asyncio
import logging
import time
import tomllib
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from functools import partial
from itertools import chain
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task
from ge_api.schemas import SandboxSelection
from ge_api.services.image_bindings import (
    bound_references,
    pulled_at_runtime,
    registry_image_bindings,
    registry_image_map,
)
from ge_api.services.jobs import (
    AdmitTaskVersion,
    DraftRunSubject,
    ImagePublishPlan,
    JobSubmissionRefused,
    image_publish_hold,
)
from ge_api.services.owner_trust import (
    privileged_environment_approved,
    privileged_verifier_approved,
)
from ge_api.services.regrade import config_regrade_reasons, regrade_reasons
from ge_api.services.run_admission import source_build_admitted
from ge_api.services.run_group_lanes import start_sh_lane_refusal
from ge_api.services.sandbox_image_admission import (
    MAX_GROUP_IMAGE_BYTES,
    MAX_GROUP_IMAGE_REFS,
    MAX_GROUP_IMAGE_WORK,
    GroupImageBudget,
    ImageAdmissionLimits,
    docker_frozen_new_references,
)
from ge_api.services.sandbox_image_admission import (
    DockerImageFacts as _DockerImageFacts,
)
from ge_api.services.sandbox_image_admission import (
    GroupFacts as _GroupFacts,
)
from ge_api.services.stored_dataset_rounds import ask_task_modes
from ge_api.services.task_runtime import (
    inspect_image_references,
    inspect_task_runtime,
    registry_digest_reference,
)
from ge_api.services.task_storage import TaskStorageUnreachable, task_storage_reachable
from ge_cli_core.repo_manifest import LAUNCHER
from ge_core.adapters.gcp_batch_runner import gpu_reasons, preflight_reasons
from ge_core.bundle import CorruptBundleObject, LegacyTarballBundle, admission_view
from ge_core.config import MeterSettings, RunnerEnvironment, Settings, StorageBackend
from ge_core.gcp_batch.egress import sidecar_local_name
from ge_core.gcp_batch.gpus import task_gpu_requests
from ge_core.gcp_batch.machine_types import launch_type, machine_shape
from ge_core.gcp_batch.manifest import GRADED_IN_PLACE, CasLocation
from ge_core.gcp_batch.shape import (
    ENVIRONMENT_COMPOSE,
    InvalidHostKernelMin,
    agent_phase_need,
    declared_task,
    parse_host_kernel_min,
    raised_for_unbounded,
    raw_host_kernel_min,
    with_compose,
)
from ge_core.harbor.compose_networks import VerifierApprovalRequired
from ge_core.harbor.image_sources import (
    EXECUTED_COMPOSE_FILE,
    MAX_IMAGE_REFS,
    ImageReferenceBudgetError,
    ImageSourceError,
    ImageSources,
    ImageWorkBudget,
    UnresolvedComposeBuildArgument,
    executed_build_roles,
    image_work_budget,
    inspect_image_sources,
    parse_compose,
)
from ge_core.harbor.source_approval import (
    approved_mirrors,
    approved_source_images,
    image_digest,
    mirror_source_images,
    normalized_image,
)
from ge_core.harbor.source_network import read_build_network_policy
from ge_core.harbor.task_compose import validate_task_compose
from ge_core.models.review import ReviewState
from ge_core.ports.gateway_route import GatewayRouteLifecycle
from ge_core.ports.storage import ObjectStorage
from ge_core.process_logging import info_line
from ge_core.storage_stream import TooLarge
from ge_core.task_tree import TaskPath

logger = logging.getLogger(__name__)
#: The stage lines reach the log under the API's WARNING root, so the log of a slow
#: launch names the stage that took its time.
_stage_line = info_line(f"{__name__}.stage")


@contextmanager
def _timed_stage(stage: str, *, context: str):
    """One INFO line per submit pre-flight stage with elapsed ms (427): the
    request took 76s with nothing logging where the time went."""
    started = time.monotonic()
    try:
        yield
    finally:
        elapsed_ms = round((time.monotonic() - started) * 1000)
        _stage_line.info(
            "run-group preflight stage=%s context=%s elapsed_ms=%d",
            stage,
            context,
            elapsed_ms,
        )


GCPBATCH = RunnerEnvironment.GCPBATCH.value
#: What a start.sh launch gets when it names no machine (the principal's sizes,
#: 2026-12-24): task.toml, which gave it 2 vCPUs, does not size its agents.
START_SH_MACHINE = "e2-custom-8-16384"
START_SH_DISK_GB = 100


class _GroupImageBudget(GroupImageBudget):
    """Apply sandbox's configured limits to one group ledger."""

    def __init__(self) -> None:
        """Snapshot limits before group inspection begins."""
        super().__init__(
            ImageAdmissionLimits(
                MAX_GROUP_IMAGE_WORK, MAX_GROUP_IMAGE_REFS, MAX_GROUP_IMAGE_BYTES
            )
        )


class TaskComposeRunRefused(JobSubmissionRefused):
    """A readable task's Compose configuration cannot run on the lane."""

    failure_reason = "environment_configuration"


async def _validate_task_compose_off_loop(
    root: TaskPath, *, allow_privileged_verifier: bool = False
) -> bool:
    """Keep the admission view open until the validator leaves its worker thread."""
    validate = (
        partial(validate_task_compose, allow_privileged_verifier=True)
        if allow_privileged_verifier
        else validate_task_compose
    )
    worker = asyncio.create_task(asyncio.to_thread(validate, root))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:  # noqa: BLE001 -- cancellation wins after draining
                break
        if not worker.cancelled():
            worker.exception()
        raise


async def require_task_compose(
    root: TaskPath,
    lane: str,
    *,
    approve_verifier: Callable[[], Awaitable[bool]] | None,
    approve_environment: Callable[[], Awaitable[bool]] | None = None,
) -> None:
    """Check agent and verifier host privileges independently."""
    try:
        try:
            privileged = await _validate_task_compose_off_loop(root)
        except VerifierApprovalRequired as exc:
            if approve_verifier is None or not await approve_verifier():
                raise TaskComposeRunRefused(f"{lane} refused task: {exc}") from exc
            privileged = await _validate_task_compose_off_loop(
                root, allow_privileged_verifier=True
            )
    except ValueError as exc:
        raise TaskComposeRunRefused(f"{lane} refused task: {exc}") from exc
    if privileged and (approve_environment is None or not await approve_environment()):
        raise TaskComposeRunRefused(
            f"{lane} refused task: privileged agent services require review, a curated "
            "benchmark or a task without unreviewed ancestry from another contributor"
        )


async def _enter_view(
    stack: AsyncExitStack, storage: ObjectStorage, archive_digest: str
) -> TaskPath:
    """The task's admission view; an outage reaching the store is a 503, not a 500."""
    try:
        with task_storage_reachable(storage):
            return await stack.enter_async_context(
                admission_view(storage, archive_digest)
            )
    except TooLarge as exc:
        raise JobSubmissionRefused(f"task bundle refused at submit: {exc}") from exc


@asynccontextmanager
async def _admission(
    storage: ObjectStorage, archive_digest: str, lane: str
) -> AsyncIterator[TaskPath]:
    """`admission_view` for a batch lane: a legacy tarball is refused by name."""
    async with AsyncExitStack() as stack:
        try:
            root = await _enter_view(stack, storage, archive_digest)
        except LegacyTarballBundle as exc:
            raise JobSubmissionRefused(f"{lane} refused at submit: {exc}") from exc
        yield root


#: Starts the dataset image publish workflow for a task org; returns
#: `(workflow_id, run_id)` so a caller can bind an await to the exact run
#: that started (422), or `None` when no publisher is configured.
ImagePublishStarter = Callable[[str], Awaitable[tuple[str, str | None] | None]]
#: Given registry refs (`repo@digest`), returns the subset no longer live in the
#: registry -- a stale `environment_images` row whose image was deleted (179).
ImageLiveness = Callable[[set[str]], Awaitable[set[str]]]


@dataclass(frozen=True, slots=True)
class DeferredPublisher:
    """Plan the hold during sandbox resolution and contact Temporal after admission."""

    publisher: ImagePublishStarter

    def hold(
        self, dataset: str, environment: str, kwargs: dict[str, Any], refusal: str
    ) -> ImagePublishPending:
        """Keep the diagnostic for a publish that cannot start after admission."""
        from ge_api.services.temporal_control import images_workflow_id

        async def start() -> str:
            """Start or join the dataset's publish and return its workflow ID."""
            started, failure = await _start_publish(dataset, self.publisher)
            if started is None:
                why = f" (auto-publish unavailable: {failure})" if failure else ""
                raise JobSubmissionRefused(refusal + why)
            return started[0]

        workflow_id = images_workflow_id(dataset)
        return ImagePublishPending(
            dataset=dataset,
            workflow_id=workflow_id,
            run_id=None,
            environment_kwargs=kwargs,
            environment=environment,
            plan=ImagePublishPlan(workflow_id, start),
        )


def defer_publish(publisher: ImagePublishStarter | None) -> DeferredPublisher | None:
    """Keep publication disabled when the launch has no publisher."""
    return DeferredPublisher(publisher) if publisher is not None else None


type Publisher = ImagePublishStarter | DeferredPublisher | None


class ImagePublishPending(JobSubmissionRefused):
    """A sandbox waiting for its dataset's image workflow, planned or started."""

    def __init__(
        self,
        *,
        dataset: str,
        workflow_id: str,
        run_id: str | None,
        environment_kwargs: dict[str, Any],
        environment: str = RunnerEnvironment.GCPBATCH.value,
        plan: ImagePublishPlan | None = None,
    ) -> None:
        """*environment* is the lane the held job is created on."""
        super().__init__(f"waiting for image publish {workflow_id}")
        self.environment = environment
        self.dataset = dataset
        self.workflow_id = workflow_id
        self.run_id = run_id
        self.plan = plan
        self.environment_kwargs = environment_kwargs


class UnrecordedImages(JobSubmissionRefused):
    """A Docker task whose only refusal is Compose images with no recorded digest:
    a dataset publish can fix it, so the caller may hold the job on one instead."""

    def __init__(self, message: str, environment_kwargs: dict[str, Any]) -> None:
        """*environment_kwargs* are the images this submit already froze or pinned."""
        super().__init__(message)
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


async def _approve_subject_verifier(
    session: AsyncSession | None, task: StoredRunSubject
) -> bool:
    """A draft runs its own bytes and cannot borrow the slot's approval."""
    return getattr(task, "draft_revision_id", None) is None and (
        await privileged_verifier_approved(session, task.task_id, task.archive_digest)
    )


def local_image_references(root: TaskPath) -> list[str]:
    """Every bundle image that a VM cannot pull as written."""
    return list(_inspect_image_references(root))


def _inspect_image_references(
    root: TaskPath, *, include_pinned: bool = False
) -> tuple[str, ...]:
    """Refuse unresolved Compose dependencies before any image mapping."""
    try:
        return inspect_image_references(root, include_pinned=include_pinned)
    except (ImageReferenceBudgetError, UnresolvedComposeBuildArgument) as exc:
        raise JobSubmissionRefused(f"image analysis refused at submit: {exc}") from exc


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


def _admission_images(
    root: TaskPath, provider: str, trusted_runtime: bool, *, inspect: bool = True
) -> tuple[ImageSources | None, list[str]]:
    """The task's source images under frozen pull policies, else its local image
    references; every Compose parse admission needs, in one call for one thread."""
    sources = _admission_sources(root, provider) if inspect else None
    _require_frozen_pull_policies(root, sources, provider, trusted_runtime)
    return sources, [] if sources is not None else local_image_references(root)


def _source_image_references(sources: ImageSources | None) -> tuple[str, ...]:
    """Return the source images, recipe dependencies and frontends admission read."""
    if sources is None:
        return ()
    return tuple(
        chain(
            sources.external_images,
            (dep for recipe in sources.recipes for dep in recipe.dependencies),
            (
                recipe.frontend
                for recipe in sources.recipes
                if recipe.frontend is not None
            ),
        )
    )


def _approved_sources(
    root: TaskPath,
    sources: ImageSources,
    state: ReviewState,
    provider: str,
    selected: dict[str, str] | None = None,
    *,
    trusted_runtime: bool = False,
) -> dict[str, str]:
    """Approve source bases for tasks in *state*: accepted tasks, author-scoped versions
    and drafts, or exactly retained private creations; it parses every step recipe."""
    if not source_build_admitted(state, trusted_runtime):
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


def _mirrored_sources(
    approved: dict[str, str], registries: dict[str, str]
) -> dict[str, str]:
    """Refuse invalid operator mirror mappings before a job is allocated."""
    try:
        return mirror_source_images(approved, registries)
    except ImageSourceError as exc:
        raise JobSubmissionRefused(f"source image mirror: {exc}") from exc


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


def gateway_reach_reasons(meter: MeterSettings, environment: str) -> list[str]:
    """Why a container on `environment` could not dial the platform gateway."""
    host = meter.cloud_unreachable_host(environment)
    if host is None:
        return []
    return [
        f"gateway address {host} is not reachable from {environment} VMs; set "
        f"GE_METER__LITELLM_RUNTIME_BASE_URLS for {environment}"
    ]


def gateway_when_reachable(
    lifecycle: GatewayRouteLifecycle | None, meter: MeterSettings, environment: str
) -> GatewayRouteLifecycle | None:
    """*lifecycle* unless a cloud lane could not dial the gateway, else None, which
    leaves an order that did not ask for it direct; local Docker is never checked."""
    unreachable = environment != RunnerEnvironment.DOCKER.value and bool(
        gateway_reach_reasons(meter, environment)
    )
    return None if unreachable else lifecycle


def _trusted_runtime(task: StoredRunSubject, trusted_ids: set[UUID]) -> bool:
    """Whether *task* builds on demand unreviewed: a trusted id, or a draft revision,
    which the draft routes admit only for its own submitter."""
    # Review note: a draft skips the server schema check on purpose. That check guards
    # bundle shape, not the build; `_approved_sources` and the build-network read run on
    # the draft's own bytes at every launch, and a malformed draft fails its own run.
    return getattr(task, "draft_revision_id", None) is not None or (
        task.task_id in trusted_ids
    )


async def _require_generated_validation(
    session: AsyncSession | None,
    tasks: Sequence[StoredRunSubject],
    storage: ObjectStorage | None = None,
) -> set[UUID]:
    """Require exact creation or validation receipts before running generated bytes;
    the trusted set also holds author-scoped versions (`owner_trust`)."""
    ids = [task.task_id for task in tasks if task.task_id is not None]
    if session is None or not ids:
        return set()
    from ge_api.services.generated_task_receipts import runnable_generated_tasks
    from ge_api.services.owner_trust import author_scoped_tasks

    # A draft is admitted as its submitter's own bytes (`_trusted_runtime`), not by
    # a receipt for its slot's committed digest.
    versions = [
        (task.task_id, getattr(task, "digest", None))
        for task in tasks
        if task.task_id is not None and getattr(task, "draft_revision_id", None) is None
    ]
    receipts = await runnable_generated_tasks(session, storage, versions)
    if not all(receipts.values()):
        # The origin mark keeps the receipt gate after revalidation routes were removed.
        raise JobSubmissionRefused(
            "generated task version has no valid Skill2Env receipt and cannot run; "
            "revalidation was removed"
        )
    generated = {task_id for task_id, _ in receipts}
    others = [version for version in versions if version[0] not in generated]
    return generated | await author_scoped_tasks(session, others)


async def resolve_sandbox(
    selection: SandboxSelection | None,
    *,
    settings: Settings,
    storage: ObjectStorage,
    task: StoredRunSubject,
    session: AsyncSession | None = None,
    image_publisher: Publisher = None,
    image_liveness: ImageLiveness | None = None,
    gateway: str | None = None,
    start_sh: bool = False,
    group_budget: GroupImageBudget | None = None,
) -> tuple[str, dict[str, Any]]:
    """Resolve the job's sandbox and charge its image analysis to any group ledger."""
    image_refs: list[str] = []
    with image_work_budget() as task_budget:
        try:
            resolved = await _resolve_sandbox(
                selection,
                settings=settings,
                storage=storage,
                task=task,
                session=session,
                image_publisher=image_publisher,
                image_liveness=image_liveness,
                gateway=gateway,
                start_sh=start_sh,
                image_refs=image_refs if group_budget is not None else None,
            )
        except ImageReferenceBudgetError as exc:
            raise JobSubmissionRefused(
                f"image analysis refused at submit: {exc}"
            ) from exc
    if group_budget is not None:
        images = resolved[1].get("images", {})
        group_budget.charge_task(
            task_budget, refs=dict.fromkeys(chain(image_refs, images, images.values()))
        )
    return resolved


def version_admission(
    session: AsyncSession,
    *,
    settings: Settings,
    storage: ObjectStorage,
    image_publisher: ImagePublishStarter | None,
    image_liveness: ImageLiveness | None,
) -> AdmitTaskVersion:
    """A regrade's admission of another task version on a lane, as a fresh run's: the
    trial page and the Runs list Regrade both build it here."""

    async def admit(
        task: Task, selection: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any] | ImagePublishPlan]:
        """Return the sandbox and leave publication to the checked regrade."""
        # Review (a gke source fails this validation) stands: run groups launch only on
        # registered lanes, and production holds no gke job (read-only, 2026-11-27), so
        # no slot or trial a regrade admits names a lane `SandboxSelection` refuses.
        try:
            _, kwargs = await resolve_sandbox(
                SandboxSelection.model_validate(selection),
                settings=settings,
                storage=storage,
                task=task,
                session=session,
                # Any user's regrade may start a publish, as any retry may: a publish
                # only records an org's images or builds them from its catalog.
                image_publisher=defer_publish(image_publisher),
                image_liveness=image_liveness,
            )
        except ImagePublishPending as exc:
            return exc.environment_kwargs, exc.plan or image_publish_hold(
                exc.workflow_id
            )
        return kwargs, {}

    return admit


async def _resolve_sandbox(
    selection: SandboxSelection | None,
    *,
    settings: Settings,
    storage: ObjectStorage,
    task: StoredRunSubject,
    session: AsyncSession | None,
    image_publisher: Publisher,
    image_liveness: ImageLiveness | None,
    gateway: str | None,
    start_sh: bool,
    image_refs: list[str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Resolve one sandbox within its task image budget. A `start_sh` launch builds and
    pulls its own images, so they are frozen only for our own grader, never refused."""
    if start_sh and (
        refusal := start_sh_lane_refusal(selection.provider if selection else None)
    ):
        raise JobSubmissionRefused(refusal)
    trusted_ids = await _require_generated_validation(session, [task], storage)
    if selection is None:
        # A request that names no sandbox runs on the configured runner; when
        # that runner is Docker it freezes exactly like an explicit selection.
        environment = settings.runner.environment.value
        if environment != RunnerEnvironment.DOCKER.value and task.archive_digest:
            # Preserve the configured runner's fallback for unavailable bundles.
            # Propagate a readable bundle's Compose or Batch kernel refusals.
            kernel_min: str | None = None
            readable = True
            try:
                async with _admission(
                    storage, task.archive_digest, environment
                ) as root:
                    await require_task_compose(
                        root,
                        environment,
                        approve_verifier=partial(
                            _approve_subject_verifier, session, task
                        ),
                        approve_environment=partial(
                            privileged_environment_approved, session, task
                        ),
                    )
                    default_toml = root / "task.toml"
                    if environment == GCPBATCH and default_toml.is_file():
                        text = await asyncio.to_thread(default_toml.read_text)
                        kernel_min = parse_host_kernel_min(raw_host_kernel_min(text))
            except TaskComposeRunRefused:
                raise
            except (
                JobSubmissionRefused,
                TaskStorageUnreachable,
                CorruptBundleObject,
                OSError,
                UnicodeDecodeError,
                tomllib.TOMLDecodeError,
            ):
                readable = False
            except InvalidHostKernelMin as exc:
                raise JobSubmissionRefused(
                    f"gcpbatch refused at submit: {exc}"
                ) from exc
            if readable and kernel_min is not None:
                if reason := settings.gcpbatch.host_kernel_reason(kernel_min):
                    raise JobSubmissionRefused(f"gcpbatch refused at submit: {reason}")
                return environment, {"host_kernel_min": kernel_min}
        if environment != RunnerEnvironment.DOCKER.value:
            return environment, {}
        return environment, await _docker_or_hold(
            image_publisher,
            task,
            storage=storage,
            session=session,
            trusted_runtime=_trusted_runtime(task, trusted_ids),
            egress_sidecar_image=settings.gcpbatch.egress_sidecar_image,
            source_image_mirrors=settings.runner.source_image_mirrors,
        )
    if selection.provider == "docker":
        return RunnerEnvironment.DOCKER.value, await _docker_or_hold(
            image_publisher,
            task,
            storage=storage,
            session=session,
            trusted_runtime=_trusted_runtime(task, trusted_ids),
            egress_sidecar_image=settings.gcpbatch.egress_sidecar_image,
            source_image_mirrors=settings.runner.source_image_mirrors,
        )

    kwargs: dict[str, Any] = dict(selection.kwargs())
    # The UI names only the provider; the estate comes from configuration.
    for key, value in (
        ("project_id", settings.gcpbatch.project),
        ("region", settings.gcpbatch.region),
    ):
        if not kwargs.get(key) and value:
            kwargs[key] = value
    if start_sh:
        # Batch reruns a preempted SPOT task, which would pay for the whole team twice.
        # Review finding (refuse or override SPOT here) shown invalid: a launch naming
        # SPOT chose it, the default is STANDARD, and the guide says a Spot machine can
        # start the whole run again.
        kwargs.setdefault("provisioning_model", "STANDARD")
        kwargs.setdefault(
            "disk_gb", max(START_SH_DISK_GB, settings.gcpbatch.boot_disk_gb)
        )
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
    trusted_runtime = _trusted_runtime(task, trusted_ids)
    if task.archive_digest is None:
        reasons.append("task has no stored bundle to run")
    else:
        async with _admission(storage, task.archive_digest, GCPBATCH) as root:
            if not start_sh:
                await require_task_compose(
                    root,
                    GCPBATCH,
                    approve_verifier=partial(_approve_subject_verifier, session, task),
                    approve_environment=partial(
                        privileged_environment_approved, session, task
                    ),
                )
            elif not (root / LAUNCHER / "start.sh").is_file():
                reasons.append("this task version has no start.sh")
            toml_path = root / "task.toml"
            if not toml_path.is_file():
                reasons.append("task bundle has no task.toml")
            else:
                toml_reasons, toml_kwargs = await asyncio.to_thread(
                    _gcpbatch_toml_admission, toml_path
                )
                reasons.extend(toml_reasons)
                kwargs.update(toml_kwargs)
                # A GPU task's shape sets its machine, so no CPU type is named for it.
                if start_sh and not (kwargs.get("machine_type") or kwargs.get("gpus")):
                    kwargs["machine_type"] = await asyncio.to_thread(
                        _start_sh_machine, root, settings.gcpbatch.machine_type
                    )
                reasons.extend(gpu_reasons(settings.gcpbatch, kwargs))
                if kernel_reason := settings.gcpbatch.host_kernel_reason(
                    kwargs.get("host_kernel_min")
                ):
                    reasons.append(kernel_reason)
            sources: ImageSources | None = None
            local_refs: list[str] = []
            if not start_sh:
                sources, local_refs = await asyncio.to_thread(
                    _admission_images,
                    root,
                    GCPBATCH,
                    trusted_runtime,
                    inspect=toml_path.is_file(),
                )
                if image_refs is not None:
                    image_refs.extend(
                        chain(local_refs, _source_image_references(sources))
                    )
            approved = (
                await asyncio.to_thread(
                    _approved_sources,
                    root,
                    sources,
                    task.state,
                    GCPBATCH,
                    trusted_runtime=trusted_runtime,
                )
                if sources is not None
                else None
            )
        if approved is not None:
            if image_refs is not None:
                image_refs.extend(chain(approved, approved.values()))
            kwargs["images"] = await _live_source_images(
                _mirrored_sources(approved, settings.runner.source_image_mirrors),
                image_liveness,
            )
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
                if isinstance(image_publisher, DeferredPublisher):
                    if only_images_refused:
                        raise await _batch_hold(
                            image_publisher, task.org, dict(kwargs), unmapped
                        )
                    image_publisher = None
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
    if start_sh and not kwargs.get(GRADED_IN_PLACE):
        # Our grader takes what an ordinary launch would freeze for it. A task that one
        # refuses is graded by its launcher, as this launch asks nothing of its images.
        try:
            _, ordinary = await _resolve_sandbox(
                selection,
                settings=settings,
                storage=storage,
                task=task,
                session=session,
                image_publisher=None,
                image_liveness=image_liveness,
                gateway=gateway,
                start_sh=False,
                image_refs=image_refs,
            )
        except (JobSubmissionRefused, ImageReferenceBudgetError) as exc:
            logger.info("start.sh of %s grades in place: %s", task.org, exc)
            kwargs[GRADED_IN_PLACE] = True
        else:
            kwargs |= {k: v for k, v in ordinary.items() if k == "images"}
    return GCPBATCH, kwargs


async def _retain_runtime(
    task: StoredRunSubject, root: TaskPath, *, references: tuple[str, ...] | None = None
) -> tuple[str | None, bool | None, list[str] | None]:
    """Index one task's runtime facts and retain them: the parse runs in a worker
    thread, and the task row, which may be session-bound, is written on the loop."""
    try:
        requirements = await asyncio.to_thread(
            inspect_task_runtime, root, references=references
        )
    except ImageReferenceBudgetError:
        raise
    except UnresolvedComposeBuildArgument as exc:
        raise JobSubmissionRefused(f"image analysis refused at submit: {exc}") from exc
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


def _start_sh_machine(root: TaskPath, configured: str) -> str | None:
    """The machine a launcher that names none gets: START_SH_MACHINE, or by the launch's
    own rule a larger one when the task's declared sizes already take more than that."""
    compose = root / ENVIRONMENT_COMPOSE
    files = {ENVIRONMENT_COMPOSE: compose.read_bytes()} if compose.is_file() else {}
    try:
        task = with_compose(declared_task((root / "task.toml").read_bytes()), files)
    except ValueError:
        return START_SH_MACHINE
    need = raised_for_unbounded(agent_phase_need(task, in_place=True), task, configured)
    least = machine_shape(START_SH_MACHINE)
    today = machine_shape(launch_type(need, configured) or "")
    if least is None or today is None:
        return None  # The launch keeps its own answer for a task no type holds.
    if today.vcpus <= least.vcpus and today.memory_mib <= least.memory_mib:
        return START_SH_MACHINE
    cpus = max(need.cpus, least.vcpus)
    memory_mib = max(need.memory_mib, least.memory_mib)
    return launch_type(replace(need, cpus=cpus, memory_mib=memory_mib), configured)


def _gcpbatch_toml_admission(toml_path: TaskPath) -> tuple[list[str], dict[str, Any]]:
    """Refusals and sandbox kwargs a gcpbatch submit takes from its task.toml; Harbor
    validates every declared step here, so async callers run it in a worker thread."""
    task_toml = toml_path.read_text()
    reasons: list[str] = []
    kwargs: dict[str, Any] = {}
    try:
        config = tomllib.loads(task_toml)
    except tomllib.TOMLDecodeError as exc:
        reasons.append(f"task.toml is not valid TOML: {exc}")
    else:
        try:
            kernel_min = parse_host_kernel_min(raw_host_kernel_min(config))
        except InvalidHostKernelMin as exc:
            reasons.append(str(exc))
        else:
            if kernel_min is not None:
                kwargs["host_kernel_min"] = kernel_min
        if config_regrade_reasons(config):
            # Harbor cannot regrade it, so its one phase grades in place.
            kwargs[GRADED_IN_PLACE] = True
            reasons.extend(_step_verifier_reasons(task_toml))
    kwargs.update(_task_gpus(task_toml))
    return reasons, kwargs


def _task_step_facts(toml_path: TaskPath) -> tuple[dict[str, Any], list[str], object]:
    """A task's `gpus` kwarg, step-verifier refusals, and `host_kernel_min`."""
    task_toml = toml_path.read_text()
    try:
        host_kernel = raw_host_kernel_min(task_toml)
    except tomllib.TOMLDecodeError:
        host_kernel = None
    return _task_gpus(task_toml), _step_verifier_reasons(task_toml), host_kernel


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


def _step_verifier_reasons(task_toml: str) -> list[str]:
    """Why one phase cannot run a step's separate verifier: it needs GPUs, and the one
    VM is shaped for the agent's alone."""
    # Imported here, as in `task_gpu_requests`: Harbor resolves each step's verifier.
    from harbor.models.task.config import TaskConfig
    from harbor.models.task.verifier_mode import resolve_effective_verifier_env_config

    try:
        raw = tomllib.loads(task_toml)
        config = TaskConfig.model_validate(
            {
                key: raw[key]
                for key in ("environment", "verifier", "steps")
                if key in raw
            }
        )
    except ValueError as exc:
        return [f"task.toml steps unreadable: {exc}"]
    return [
        f"step {step.name!r} verifier needs GPUs, which a one-phase gcpbatch run "
        "does not place beside the agent"
        for step in config.steps or ()
        if (environment := resolve_effective_verifier_env_config(config, step))
        and environment.gpus
    ]


#: Compose pull policies that keep a staged image; anything else re-pulls.
_FROZEN_PULL_POLICIES = frozenset({"missing", "if_not_present", "never"})


def _compose_pull_policies(
    root: TaskPath, *, sources: ImageSources | None = None, overlaid: bool = False
) -> dict[str, str]:
    """`service -> pull_policy` for every compose service that would re-pull; one the
    source recipes build is spared when `overlaid`, or when its policy is `build`."""
    built = {(r.role, r.service) for r in sources.recipes} if sources else set()
    offending: dict[str, str] = {}
    try:
        raw = tomllib.loads((root / "task.toml").read_text())
    except (OSError, tomllib.TOMLDecodeError):
        raw = {}
    for role, _ in executed_build_roles(root, raw):
        name = f"{role}/{EXECUTED_COMPOSE_FILE}"
        path = root / name
        if not path.is_file():
            continue
        document = parse_compose(path.read_text(encoding="utf-8"))
        services = document.get("services") if isinstance(document, dict) else None
        if not isinstance(services, dict):
            continue
        for service, body in services.items():
            policy = body.get("pull_policy") if isinstance(body, dict) else None
            # The overlay in `source_environment.py` sets `never`; `build` never pulls.
            if (
                isinstance(body, dict)
                and (body.get("build") is not None or (role, service) in built)
                and sources is not None
                and (overlaid or policy == "build")
            ):
                continue
            if isinstance(policy, str) and policy not in _FROZEN_PULL_POLICIES:
                offending[str(service)] = policy
    return offending


def _require_frozen_pull_policies(
    root: TaskPath, sources: ImageSources | None, lane: str, trusted_runtime: bool
) -> None:
    """Refuse executing services that can re-pull a frozen image."""
    policies = _compose_pull_policies(
        root, sources=sources, overlaid=sources is not None and trusted_runtime
    )
    if policies:
        raise JobSubmissionRefused(
            f"{lane} refused at submit: "
            + "; ".join(
                f"compose service {service!r} sets pull_policy {policy!r}, which "
                "re-pulls a frozen image from its registry at run time"
                for service, policy in sorted(policies.items())
            )
        )


@asynccontextmanager
async def _docker_admission_view(
    task: StoredRunSubject, storage: ObjectStorage | None, session: AsyncSession | None
) -> AsyncIterator[TaskPath | None]:
    """Open and validate a Docker admission view until its caller is done."""
    if storage is None or task.archive_digest is None:
        yield None
        return
    if session is None:
        raise JobSubmissionRefused(
            "docker refused at submit: image freezing requires the catalog session"
        )
    async with AsyncExitStack() as stack:
        try:
            root = await _enter_view(stack, storage, task.archive_digest)
        except FileNotFoundError as exc:
            # A missing bundle cannot run; other read errors refuse admission
            # before a retry could start a task whose images were not frozen.
            logger.warning("docker image freeze skipped for %s: %s", task.org, exc)
            yield None
            return
        except (TaskStorageUnreachable, JobSubmissionRefused):
            raise
        except ImageReferenceBudgetError as exc:
            raise JobSubmissionRefused(
                f"image analysis refused at submit: {exc}"
            ) from exc
        except Exception as exc:  # noqa: BLE001 -- refused, never admitted unfrozen
            raise JobSubmissionRefused(
                "docker refused at submit: task bundle unreadable while freezing "
                f"images ({type(exc).__name__}); retry the submission"
            ) from exc
        await require_task_compose(
            root,
            "docker",
            approve_verifier=partial(_approve_subject_verifier, session, task),
            approve_environment=partial(privileged_environment_approved, session, task),
        )
        yield root


async def _docker_task_facts(
    task: StoredRunSubject,
    *,
    storage: ObjectStorage | None,
    session: AsyncSession | None,
    trusted_runtime: bool = False,
    source_image_mirrors: dict[str, str] | None = None,
) -> _DockerImageFacts | None:
    """Validate and inspect one task while its bounded admission view is open."""
    async with _docker_admission_view(task, storage, session) as root:
        if root is None:
            return None
        try:
            return await asyncio.to_thread(
                _docker_image_facts_from,
                root,
                task,
                trusted_runtime=trusted_runtime,
                source_image_mirrors=source_image_mirrors,
            )
        except ImageReferenceBudgetError as exc:
            raise JobSubmissionRefused(
                f"image analysis refused at submit: {exc}"
            ) from exc


async def _docker_frozen_images(
    task: StoredRunSubject,
    *,
    storage: ObjectStorage | None,
    session: AsyncSession | None,
    trusted_runtime: bool = False,
    egress_sidecar_image: str | None = None,
    bootstrap_pins: dict[str, str] | None = None,
    source_image_mirrors: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Validate, inspect and freeze one task's Docker images."""
    facts = await _docker_task_facts(
        task,
        storage=storage,
        session=session,
        trusted_runtime=trusted_runtime,
        source_image_mirrors=source_image_mirrors,
    )
    if facts is None:
        return {}
    assert session is not None
    return await _freeze_docker_images(
        facts,
        task,
        session,
        trusted_runtime=trusted_runtime,
        egress_sidecar_image=egress_sidecar_image,
        bootstrap_pins=bootstrap_pins,
    )


def _require_stageable(reference: str, subject: str) -> None:
    """The local Docker lane stages any digest-pinned image and verifies the pull."""
    try:
        image_digest(normalized_image(reference))
    except (ImageSourceError, ValueError) as exc:
        raise JobSubmissionRefused(
            f"docker refused at submit: {subject} is not digest-pinned"
        ) from exc


async def _trusted_egress_image(
    reference: str | None, pins: dict[str, str] | None
) -> str:
    """Freeze the configured helper once per admission pass, without local Docker."""
    if not reference:
        raise JobSubmissionRefused(
            "docker source build requires the trusted egress image"
        )
    if pins is not None and reference in pins:
        return pins[reference]
    resolved = reference
    if "@sha256:" not in reference:
        import google.auth

        from ge_core.gcp_batch.registry import RegistryImageResolver

        try:
            credentials, _ = await asyncio.to_thread(
                google.auth.default,
                scopes=["https://www.googleapis.com/auth/cloud-platform"],
            )
            resolved = await RegistryImageResolver(credentials=credentials).digest_for(
                reference
            )
        except Exception as exc:  # noqa: BLE001 -- unresolved bootstrap must refuse admission
            raise JobSubmissionRefused(
                "docker trusted egress image could not be resolved; "
                "retry the submission"
            ) from exc
    _require_stageable(resolved, "trusted egress image")
    if pins is not None:
        pins[reference] = resolved
    return resolved


def _docker_image_facts_from(
    root: TaskPath,
    task: StoredRunSubject,
    *,
    trusted_runtime: bool = False,
    source_image_mirrors: dict[str, str] | None = None,
) -> _DockerImageFacts:
    """Discover ordered references or approved source images exactly once."""
    sources = _admission_sources(root, "docker")
    _require_frozen_pull_policies(root, sources, "docker", trusted_runtime)
    if sources is not None:
        # Review (PR 1712 follow-up): this function runs in a worker thread; an async
        # caller must not call it on the loop (STA-107 deleted the check).
        approved = _approved_sources(
            root, sources, task.state, "docker", trusted_runtime=trusted_runtime
        )
        return _DockerImageFacts(
            (), (), _mirrored_sources(approved, source_image_mirrors or {})
        )
    all_refs = _inspect_image_references(root, include_pinned=True)
    refs = tuple(ref for ref in all_refs if not registry_digest_reference(ref))
    pinned = tuple(ref for ref in all_refs if registry_digest_reference(ref))
    return _DockerImageFacts(refs, pinned)


async def _freeze_docker_images(
    facts: _DockerImageFacts,
    task: StoredRunSubject,
    session: AsyncSession,
    *,
    trusted_runtime: bool = False,
    egress_sidecar_image: str | None = None,
    bootstrap_pins: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Freeze inspected images, refusing missing or ambiguous bindings."""
    if facts.approved is not None:
        approved = facts.approved
        if trusted_runtime:
            egress_sidecar_image = await _trusted_egress_image(
                egress_sidecar_image, bootstrap_pins
            )
            return {
                "source_build_images": approved,
                "images": {sidecar_local_name(): egress_sidecar_image},
            }
        # The local lane stages approved bases on the operator's Docker daemon.
        for base, target in sorted(approved.items()):
            _require_stageable(target, f"approved source for {base!r}")
        return {"images": approved}
    refs = list(facts.refs)
    pinned_refs = facts.pinned
    images, missing, ambiguous = await registry_image_bindings(
        session, refs, task_id=task.task_id
    )
    for pinned in pinned_refs:
        if pinned in refs:
            continue
        # Review (PR 652): a pinned ref is the author's reviewed choice, not a source
        # approval; gcpbatch already pulls it as written, the docker worker pulls only
        # that digest, checks its RepoDigest, and lends the token to central refs only.
        _require_stageable(pinned, f"image {pinned!r}")
        images[pinned] = pinned
    if ambiguous:
        raise JobSubmissionRefused(
            "docker refused at submit: "
            + "; ".join(
                f"image {ref!r} is bound to more than one central registry digest "
                "for this task version"
                for ref in sorted(ambiguous)
            )
        )
    if missing and task.task_id is not None:
        # Only refs this version never bound fall back to the newest published
        # digest; a bound-but-unresolved link stays this version's, unfrozen.
        bound = await bound_references(
            session,
            [ref for ref in missing if not pulled_at_runtime(ref)],
            task_id=task.task_id,
        )
        if bound:
            raise JobSubmissionRefused(
                "docker refused at submit: "
                + "; ".join(
                    f"image {ref!r} is bound to this task version without a "
                    "central registry digest; publish and re-review the version"
                    for ref in sorted(bound)
                )
            )
        fallback, missing = await registry_image_map(session, missing)
        images.update(fallback)
    # A shorthand pin with no row is staged under its full name, like the pins above.
    for pinned in [ref for ref in refs if pulled_at_runtime(ref) and ref not in images]:
        _require_stageable(pinned, f"image {pinned!r}")
        images[pinned] = normalized_image(pinned)
    missing = [ref for ref in missing if not pulled_at_runtime(ref)]
    if missing:
        raise UnrecordedImages(
            "docker refused at submit: "
            + "; ".join(
                f"image {ref!r} has no recorded central registry digest; "
                f"publish it with `ge-ingest dataset-images publish {task.org}`"
                for ref in missing
            ),
            {"images": images} if images else {},
        )
    return {"images": images} if images else {}


async def _resolve_docker_group(
    tasks: list[StoredRunSubject],
    *,
    settings: Settings,
    session: AsyncSession,
    storage: ObjectStorage | None,
    image_publisher: Publisher,
    trusted_ids: set[UUID],
) -> list[tuple[str, dict[str, Any]] | ImagePublishPending | SandboxPreflightPending]:
    """Validate and freeze the group before starting any image publication."""
    bootstrap_pins: dict[str, str] = {}
    group_budget = _GroupImageBudget()
    task_facts: list[_DockerImageFacts | None] = []
    # Finish bounded inspection of the entire group before any mapping or publish.
    for task in tasks:
        with image_work_budget() as task_budget:
            found = await _docker_task_facts(
                task,
                storage=storage,
                session=session,
                trusted_runtime=_trusted_runtime(task, trusted_ids),
                source_image_mirrors=settings.runner.source_image_mirrors,
            )
        refs = (
            chain(
                found.refs,
                found.pinned,
                (found.approved or {}),
                (found.approved or {}).values(),
            )
            if found is not None
            else ()
        )
        group_budget.charge_task(task_budget, refs=refs)
        task_facts.append(found)
    docker: list[
        tuple[str, dict[str, Any]]
        | ImagePublishPending
        | SandboxPreflightPending
        | UnrecordedImages
    ] = []
    for task, found in zip(tasks, task_facts, strict=True):
        if found is None:
            docker.append((RunnerEnvironment.DOCKER.value, {}))
            continue
        try:
            frozen = await _freeze_docker_images(
                found,
                task,
                session,
                trusted_runtime=_trusted_runtime(task, trusted_ids),
                egress_sidecar_image=settings.gcpbatch.egress_sidecar_image,
                bootstrap_pins=bootstrap_pins,
            )
        except UnrecordedImages as refusal:
            _refuse_standalone_draft(task, refusal)
            group_budget.charge(
                0, docker_frozen_new_references(found, refusal.environment_kwargs)
            )
            docker.append(refusal)
        else:
            group_budget.charge(0, docker_frozen_new_references(found, frozen))
            docker.append((RunnerEnvironment.DOCKER.value, frozen))
    # Every task resolved without another refusal, so collect the publish holds.
    held: list[
        tuple[str, dict[str, Any]] | ImagePublishPending | SandboxPreflightPending
    ] = []
    for task, entry in zip(tasks, docker, strict=True):
        if isinstance(entry, UnrecordedImages):
            held.append(await _hold_on_publish(task, entry, image_publisher))
        else:
            held.append(entry)
    return held


async def resolve_run_group_sandboxes(
    selection: SandboxSelection,
    *,
    settings: Settings,
    tasks: list[StoredRunSubject],
    session: AsyncSession,
    image_publisher: Publisher = None,
    image_liveness: ImageLiveness | None = None,
    gateway: str | None = None,
    storage: ObjectStorage | None = None,
    start_sh: bool = False,
) -> list[tuple[str, dict[str, Any]] | ImagePublishPending | SandboxPreflightPending]:
    """Resolve each task's sandbox or return its image publication hold."""
    if start_sh:
        assert storage is not None
        budget = _GroupImageBudget()
        return [
            await resolve_sandbox(
                selection,
                settings=settings,
                task=task,
                session=session,
                image_liveness=image_liveness,
                gateway=gateway,
                storage=storage,
                start_sh=True,
                group_budget=budget,
            )
            for task in tasks
        ]
    trusted_ids = await _require_generated_validation(session, tasks, storage)
    if selection.provider == "docker":
        return await _resolve_docker_group(
            tasks,
            settings=settings,
            session=session,
            storage=storage,
            image_publisher=image_publisher,
            trusted_ids=trusted_ids,
        )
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
    approval_lookup = asyncio.Lock()

    async def approve_verifier(task: StoredRunSubject) -> bool:
        """Serialize rare approval queries on the group's shared session."""
        async with approval_lookup:
            return await _approve_subject_verifier(session, task)

    async def approve_environment(task: StoredRunSubject) -> bool:
        """Share the group's session lock with verifier approval."""
        async with approval_lookup:
            return await privileged_environment_approved(session, task)

    async def inspect(task: StoredRunSubject) -> _GroupFacts:
        """Read immutable bundle facts with the preloaded exact-version receipt."""
        assert storage is not None and task.archive_digest is not None
        async with reads:
            return await _group_facts(
                task,
                storage,
                trusted_runtime=_trusted_runtime(task, trusted_ids),
                approve_verifier=partial(approve_verifier, task),
                approve_environment=partial(approve_environment, task),
            )

    budget = _GroupImageBudget()
    facts: dict[int, _GroupFacts] = {}
    had_steps = [getattr(task, "runtime_has_explicit_steps", None) for task in stored]
    with _timed_stage("admission_files", context=f"{len(stored)} tasks"):
        for offset in range(0, len(stored), _ADMISSION_READS):
            batch = stored[offset : offset + _ADMISSION_READS]
            # Gather drains this bounded batch before retaining any more results.
            outcomes = await asyncio.gather(
                *(inspect(task) for task in batch), return_exceptions=True
            )
            for task, outcome in zip(batch, outcomes, strict=True):
                if isinstance(outcome, ImageReferenceBudgetError):
                    raise JobSubmissionRefused(
                        f"image analysis refused at submit: {outcome}"
                    ) from outcome
                if isinstance(outcome, BaseException):
                    raise outcome
                budget.charge_candidates(outcome.image_bytes)
                budget.charge(
                    outcome.image_work,
                    chain(
                        outcome.refs,
                        outcome.runtime[2] or (),
                        outcome.approved or (),
                        (outcome.approved or {}).values(),
                        outcome.source_refs,
                    ),
                )
                facts[id(task)] = outcome
    # `_retain_runtime` may have written a stored task's first step flag just now.
    declared = {
        task.task_id
        for task, had in zip(stored, had_steps, strict=True)
        if task.task_id is not None
        and bool(getattr(task, "runtime_has_explicit_steps", None)) != bool(had)
    }
    await ask_task_modes(session, declared)
    task_refs: list[list[str]] = []
    task_images: dict[str, dict[str, str]] = {}
    task_gpus: dict[str, dict[str, Any]] = {}
    task_host_kernels: dict[str, str] = {}
    task_in_place: set[str] = set()
    for task in tasks:
        found = facts.get(id(task))
        if found is not None:
            if kernel_reason := settings.gcpbatch.host_kernel_reason(
                found.host_kernel_min
            ):
                raise JobSubmissionRefused(
                    f"gcpbatch refused at submit: {kernel_reason}"
                )
            if (kernel_min := parse_host_kernel_min(found.host_kernel_min)) is not None:
                task_host_kernels[task.archive_digest or ""] = kernel_min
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
        source_build = False
        live_refs: list[str] | None = None
        if found is not None:
            source_build, live_refs = found.source_build, found.refs
            if found.approved is not None:
                # 427: frozen now; their liveness is probed at claim, not here.
                task_images[task.archive_digest or ""] = _mirrored_sources(
                    found.approved, settings.runner.source_image_mirrors
                )
                _require_source_build_bootstrap(settings)
            if mode is None or has_steps is None or refs is None:
                mode, has_steps, refs = found.runtime
        elif getattr(task, "runtime_image_policy", None) == "on_demand":
            raise JobSubmissionRefused(
                "source image approval requires the immutable stored bundle"
            )
        if mode is None or has_steps is None or refs is None:
            if settings.gcpbatch.require_task_runtime_metadata or source_build:
                raise JobSubmissionRefused(
                    "gcpbatch refused at submit: task runtime metadata is not indexed"
                )
            if task.archive_digest is None:
                raise JobSubmissionRefused(
                    "gcpbatch refused at submit: task has no stored bundle to run"
                )
            task_refs.append([])
            continue
        if task.archive_digest is None:
            raise JobSubmissionRefused(
                "gcpbatch refused at submit: task has no stored bundle to run"
            )
        if regrade_reasons(
            has_explicit_steps=has_steps, verifier_environment_mode=mode
        ):
            # Harbor cannot regrade it, so its one phase grades in place.
            if found is not None and found.step_verifiers:
                raise JobSubmissionRefused(
                    "gcpbatch refused at submit: " + "; ".join(found.step_verifiers)
                )
            task_in_place.add(task.archive_digest)
        chosen_refs = refs if live_refs is None else live_refs
        if found is None:
            if len(chosen_refs) > MAX_IMAGE_REFS:
                raise JobSubmissionRefused("task image reference count budget exceeded")
            budget.charge(len(chosen_refs), chosen_refs)
        task_refs.append(list(chosen_refs))

    def task_extras(task: StoredRunSubject) -> dict[str, Any]:
        """The kwargs one task adds to the group's: its GPUs, kernel floor, in-place."""
        digest = task.archive_digest or ""
        extras = dict(task_gpus.get(digest, {}))
        if kernel_min := task_host_kernels.get(digest):
            extras["host_kernel_min"] = kernel_min
        if digest in task_in_place:
            extras[GRADED_IN_PLACE] = True
        return extras

    all_refs = list(dict.fromkeys(ref for refs in task_refs for ref in refs))
    with _timed_stage("image_map", context=f"{len(tasks)} tasks, {len(all_refs)} refs"):
        mapping, unresolved = await registry_image_map(session, all_refs)
    missing = set(unresolved)
    # 427: the mapping is frozen on the job here; only its liveness probe
    # (up to 30 s a call) moves to the worker's claim.
    resolved: list[
        tuple[str, dict[str, Any]] | ImagePublishPending | SandboxPreflightPending
    ] = []
    for task, refs in zip(tasks, task_refs, strict=True):
        unmapped = [ref for ref in refs if ref in missing]
        if unmapped:
            # Every other per-task and group-wide reason already raised above,
            # so this task's only refusal is local-only images (422).
            if isinstance(image_publisher, DeferredPublisher):
                resolved.append(
                    await _batch_hold(
                        image_publisher,
                        task.org,
                        {**kwargs, **task_extras(task)},
                        unmapped,
                    )
                )
                continue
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
                    environment_kwargs={**kwargs, **task_extras(task)},
                )
            )
            continue
        child_kwargs = {**kwargs, **task_extras(task)}
        child_images = dict(task_images.get(task.archive_digest or "", {}))
        child_images.update({ref: mapping[ref] for ref in refs if ref in mapping})
        if child_images:
            child_kwargs["images"] = child_images
            resolved.append(SandboxPreflightPending(environment_kwargs=child_kwargs))
        else:
            resolved.append((GCPBATCH, child_kwargs))
    return resolved


#: Concurrent admission-file reads per run-group submit (40 apex tasks: 1.6 s).
_ADMISSION_READS = 16


async def _group_facts(
    task: StoredRunSubject,
    storage: ObjectStorage,
    *,
    trusted_runtime: bool = False,
    approve_verifier: Callable[[], Awaitable[bool]] | None = None,
    approve_environment: Callable[[], Awaitable[bool]] | None = None,
) -> _GroupFacts:
    """Read immutable admission facts for one exact task version."""
    assert task.archive_digest is not None
    with image_work_budget() as budget:
        return await _group_facts_with_budget(
            task,
            storage,
            trusted_runtime,
            budget,
            approve_verifier,
            approve_environment,
        )


async def _group_facts_with_budget(
    task: StoredRunSubject,
    storage: ObjectStorage,
    trusted_runtime: bool,
    budget: ImageWorkBudget,
    approve_verifier: Callable[[], Awaitable[bool]] | None,
    approve_environment: Callable[[], Awaitable[bool]] | None,
) -> _GroupFacts:
    """Read one task's immutable facts under its shared image budget."""
    assert task.archive_digest is not None
    async with _admission(storage, task.archive_digest, GCPBATCH) as root:
        await require_task_compose(
            root,
            GCPBATCH,
            approve_verifier=approve_verifier,
            approve_environment=approve_environment,
        )
        sources, refs = await asyncio.to_thread(
            _admission_images, root, GCPBATCH, trusted_runtime
        )
        approved = (
            await asyncio.to_thread(
                _approved_sources,
                root,
                sources,
                task.state,
                GCPBATCH,
                trusted_runtime=trusted_runtime,
            )
            if sources is not None
            else None
        )
        runtime_refs = (
            tuple(
                ref
                for ref in sources.external_images
                if not registry_digest_reference(ref)
            )
            if sources is not None
            else tuple(refs)
        )
        indexed = None not in (
            getattr(task, "runtime_verifier_environment_mode", None),
            getattr(task, "runtime_has_explicit_steps", None),
            getattr(task, "runtime_image_references", None),
        )
        runtime: tuple[str | None, bool | None, list[str] | None] = (None, None, None)
        if not indexed:
            runtime = await _retain_runtime(task, root, references=runtime_refs)
        toml_path = root / "task.toml"
        gpus, steps, host_kernel_min = (
            await asyncio.to_thread(_task_step_facts, toml_path)
            if toml_path.is_file()
            else ({}, [], None)
        )
    return _GroupFacts(
        sources is not None,
        approved,
        refs,
        runtime,
        gpus,
        steps,
        budget.work,
        budget.candidate_bytes,
        _source_image_references(sources),
        host_kernel_min,
    )


def _refuse_standalone_draft(task: StoredRunSubject, refusal: UnrecordedImages) -> None:
    """Raise *refusal* for a draft run on its own: a publish inventories saved tasks,
    never a draft's bundle. A run-group draft rides its saved task's images."""
    if isinstance(task, DraftRunSubject) and task.task_id is None:
        refusal.args = (
            f"{refusal} (a draft's image cannot be published from the draft: publish "
            "it, or save the draft as a task version first)",
        )
        raise refusal


async def _docker_or_hold(
    publisher: Publisher, task: StoredRunSubject, **kwargs: Any
) -> dict[str, Any]:
    """Freeze Docker images or request a publish for missing digests."""
    try:
        return await _docker_frozen_images(task, **kwargs)
    except UnrecordedImages as refusal:
        _refuse_standalone_draft(task, refusal)
        raise await _hold_on_publish(task, refusal, publisher) from None


async def _hold_on_publish(
    task: StoredRunSubject,
    refusal: UnrecordedImages,
    publisher: Publisher,
) -> ImagePublishPending:
    """Plan or start the Docker publish, raising the original refusal if disabled."""
    if isinstance(publisher, DeferredPublisher):
        return publisher.hold(
            task.org,
            RunnerEnvironment.DOCKER.value,
            refusal.environment_kwargs,
            str(refusal),
        )
    started, failure = await _start_publish(task.org, publisher)
    if started is None:
        if failure:
            refusal.args = (f"{refusal} (auto-publish unavailable: {failure})",)
        raise refusal
    return ImagePublishPending(
        dataset=task.org,
        workflow_id=started[0],
        run_id=started[1],
        environment_kwargs=refusal.environment_kwargs,
        environment=RunnerEnvironment.DOCKER.value,
    )


async def _start_publish(
    dataset: str, publisher: ImagePublishStarter | None
) -> tuple[tuple[str, str | None] | None, str | None]:
    """Start the dataset's image publish when a publisher exists: `(workflow_id,
    run_id)` once it started, else why not (a failure's text, or None)."""
    if publisher is None:
        return None, None
    try:
        with _timed_stage("publish_start", context=dataset):
            return await publisher(dataset), None
    except Exception as exc:  # noqa: BLE001 -- the refusal must still name the images
        return None, f"{type(exc).__name__}: {exc}"[:200]


def local_only_image_reason(ref: str) -> str:
    """Why a cloud lane cannot run *ref*, an image with no published copy."""
    return (
        f"image {ref!r} is local-only with no pushed registry digest; a Batch VM "
        "cannot pull it"
    )


async def _batch_hold(
    publisher: DeferredPublisher,
    dataset: str,
    kwargs: dict[str, Any],
    unmapped: list[str],
) -> ImagePublishPending:
    """Plan the Batch publish with the same advice as an unavailable publisher."""
    reasons, _ = await _unmapped_reasons(unmapped, dataset, None)
    return publisher.hold(
        dataset, GCPBATCH, kwargs, "gcpbatch refused at submit: " + "; ".join(reasons)
    )


async def _unmapped_reasons(
    unmapped: list[str], dataset: str, publisher: ImagePublishStarter | None
) -> tuple[list[str], tuple[str, str | None] | None]:
    """Name each local-only image, and start publishing them when a publisher
    exists. The second return is `(workflow_id, run_id)` when a publish
    actually started, so a caller can hold the job on it (422)."""
    started, failure = await _start_publish(dataset, publisher)
    reasons = [local_only_image_reason(ref) for ref in unmapped]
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
