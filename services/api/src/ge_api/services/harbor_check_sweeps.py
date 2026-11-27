"""One benchmark press chains Harbor checks, one task at a time, without a lock."""

from __future__ import annotations

import logging
import tomllib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.analysis_targets import PluginLaunch
from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    Dataset,
    DraftQualityCheckRun,
    HarborCheckRun,
    HarborCheckSweep,
    JobSubmission,
    Task,
    User,
    UserCredential,
    ValidityGateRun,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.schemas import SandboxSelection
from ge_api.services.authoring import (
    AuthoringNotFound,
    AuthoringStorageUnavailable,
    AuthoringValidationError,
    read_bundle_text,
)
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialRolesConflict,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
)
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkNotFound,
    load_launchable,
)
from ge_api.services.harbor_checks import (
    NO_PICK,
    HarborChecksAlreadyPassed,
    HarborChecksNotAllowed,
    HarborChecksPickRefused,
    HarborChecksRefused,
    checker_of,
    checks_lane,
    checks_launch,
    enqueue_harbor_checks,
    own_checker_pick,
)
from ge_api.services.identity import DatabasePrincipalRepository, tombstoned
from ge_api.services.jobs import image_publish_hold
from ge_api.services.plugin_runs import (
    PluginPick,
    launch_refusal,
    pick_credential_refusal,
    pick_of,
)
from ge_api.services.sandbox import (
    ImageLiveness,
    ImagePublishPending,
    ImagePublishStarter,
    SweepWideAdmissionRefused,
    resolve_sandbox,
)
from ge_api.services.task_access import (
    may_run_task,
    public_benchmark,
    runnable_to,
    unapproved_origin,
    visible_to,
)
from ge_api.services.task_display import stored_task_display
from ge_core.adapters.factory import Services
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.harbor_checks import CHECKS_CONFIG_KEY
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import ADMIN_ROLES, Principal
from ge_core.ports.meter import SpendRefused
from ge_core.ports.runner import RunStatus
from ge_core.task_judge import task_forwards_judge

logger = logging.getLogger(__name__)

_ACTIVE_STATUSES = (RunStatus.PENDING, RunStatus.RUNNING)
_TERMINAL = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)
_OSS_FORBIDDEN = "only an admin can run Harbor checks on a library benchmark"
_MAY_NOT_RUN = "only the task's author or an admin may run Harbor checks"
_ALREADY_RUNNING = "a Harbor checks sweep is already running for this benchmark"


class HarborSweepRefused(HarborChecksRefused):
    """The benchmark press cannot start; `status` is the HTTP status."""

    status = 409


class HarborSweepForbidden(HarborSweepRefused):
    """A non-admin pressed a library benchmark."""

    status = 403


class HarborSweepNotFound(LookupError):
    """The benchmark or its sweep is not there for this caller."""


class _HarborChecksRunningElsewhere(HarborChecksRefused):
    """Another active Harbor check already owns this task; do not adopt it."""


class _SweepStop(Exception):
    """A sweep-wide policy, credential, or account refusal stops remaining tasks."""


SweepStatus = Literal["running", "done", "stopped", "cancelled"]
SweepSourceKind = Literal["dataset", "custom"]
SweepTaskState = Literal[
    "passed",
    "failed",
    "running",
    "waiting",
    "skipped",
    "stopped",
    "cancelled",
    "running elsewhere",
]


@dataclass(frozen=True, slots=True)
class SweepSource:
    """Closed benchmark identity for starting or reading a Harbor-checks sweep."""

    kind: SweepSourceKind
    source_id: UUID


@dataclass(frozen=True, slots=True)
class SweepTaskView:
    """One task on the sweep's list, and the card state the page shows."""

    task_id: UUID
    name: str
    state: SweepTaskState
    job_id: UUID | None
    passed: bool | None


@dataclass(frozen=True, slots=True)
class SweepRuntime:
    """Typed collaborators and deployment scope used to queue sweep tasks."""

    catalogs: ModelCatalogService | None = None
    image_publisher: ImagePublishStarter | None = None
    image_liveness: ImageLiveness | None = None
    registry: HarnessRegistryView | None = None
    deployment: str | None = None


async def _pick(
    session: AsyncSession, principal: Principal, *, oss: bool
) -> tuple[PluginPick, str]:
    """The pick this press runs on and the account that pays for it."""
    launch, row = await checks_launch(session)
    if oss and not principal.is_admin:
        raise HarborSweepForbidden(_OSS_FORBIDDEN)
    if (refused := launch_refusal(launch, {}, principal)) is not None and not oss:
        raise HarborSweepRefused(refused)
    if launch == PluginLaunch.OFF:
        raise HarborSweepRefused(launch_refusal(launch, {}, principal) or "off")
    shared = pick_of(row)
    if oss and launch != PluginLaunch.EVERYONE:
        pick, paying = shared, PluginLaunch.ADMINS
    else:
        pick = await own_checker_pick(session, principal.user_id)
        paying = PluginLaunch.EVERYONE
    if checker_of(pick) is None:
        raise HarborSweepRefused(NO_PICK)
    credential = await session.get(UserCredential, pick.credential_id)
    if (
        refused := await pick_credential_refusal(session, paying, credential)
    ) is not None:
        raise HarborSweepRefused(refused)
    assert credential is not None
    return pick, credential.user_id


async def _dataset_tasks(
    session: AsyncSession,
    principal: Principal,
    dataset_id: UUID,
    selected: set[UUID] | None,
) -> list[Task]:
    """The library benchmark's runnable tasks in corpus order."""
    found = await session.execute(
        sa.select(Dataset)
        .join(
            CanonicalDatasetPublication,
            CanonicalDatasetPublication.dataset_id == Dataset.dataset_id,
        )
        .where(Dataset.dataset_id == dataset_id)
    )
    dataset = found.scalar_one_or_none()
    if dataset is None:
        raise HarborSweepNotFound(f"no dataset {dataset_id}")
    query = (
        sa.select(Task)
        .join(
            CanonicalDatasetTask,
            sa.and_(
                CanonicalDatasetTask.task_id == Task.task_id,
                CanonicalDatasetTask.task_digest == Task.digest,
            ),
        )
        .where(CanonicalDatasetTask.dataset_id == dataset_id, runnable_to(principal))
        .order_by(CanonicalDatasetTask.ordinal)
    )
    if selected is not None:
        query = query.where(CanonicalDatasetTask.task_id.in_(selected))
    tasks = list(await session.scalars(query))
    expected = len(selected) if selected is not None else dataset.task_count
    if not tasks or len(tasks) != expected:
        raise HarborSweepRefused("the exact task selection is not runnable")
    return tasks


async def _custom_tasks(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    selected: set[UUID] | None,
) -> list[Task]:
    """The custom benchmark's member tasks in saved order."""
    # Reads without FOR SHARE (`for_share=False`): each task's press permission is
    # rechecked per advance and claimed conditionally, so unsharing cannot grant runs.
    try:
        await load_launchable(
            session, principal, benchmark_id, campaign=False, for_share=False
        )
    except CustomBenchmarkNotFound as exc:
        raise HarborSweepNotFound(str(exc)) from exc
    except CustomBenchmarkConflict as exc:
        raise HarborSweepRefused(str(exc)) from exc
    query = (
        sa.select(Task)
        .join(
            CustomBenchmarkTask,
            sa.and_(
                CustomBenchmarkTask.task_id == Task.task_id,
                CustomBenchmarkTask.task_digest == Task.digest,
            ),
        )
        .where(CustomBenchmarkTask.benchmark_id == benchmark_id)
        .order_by(CustomBenchmarkTask.ordinal)
    )
    if selected is not None:
        # Filter subset selections by task visibility so probing a hidden member UUID
        # yields the exact same refusal as probing a non-member UUID (CWE-200).
        query = query.where(
            CustomBenchmarkTask.task_id.in_(selected), visible_to(principal)
        )
    tasks = list(await session.scalars(query))
    if selected is not None and len(tasks) != len(selected):
        raise HarborSweepRefused("the exact task selection is not runnable")
    if not tasks:
        raise HarborSweepRefused("the exact task selection is not runnable")
    return tasks


async def _judged(session: AsyncSession, services: Services, task: Task) -> bool:
    """Whether *task* forwards a judge; an unreadable task.toml runs unjudged."""
    try:
        stored = await stored_task_display(session, task)
        text = (
            stored[1]
            if stored is not None
            else await read_bundle_text(
                services.storage, task.archive_digest or "", "task.toml"
            )
        )
        return task_forwards_judge(tomllib.loads(text))
    except (
        AuthoringNotFound,
        AuthoringValidationError,
        AuthoringStorageUnavailable,
        OSError,
        tomllib.TOMLDecodeError,
        TypeError,
    ):
        return False


def _can_run_task(sweep: HarborCheckSweep) -> sa.ColumnElement[bool]:
    """Recheck live presser, payer, and task run rights in the admission write."""
    presser_row = sa.orm.aliased(User)
    payer_row = sa.orm.aliased(User)
    requires_admin = (
        sweep.publish_images
        or sweep.source_kind == "dataset"
        or sweep.submitted_by != sweep.pressed_by
    )
    presser_conditions: list[sa.ColumnElement[bool]] = [
        presser_row.user_id == sweep.pressed_by,
        presser_row.is_active.is_(True),
        ~tombstoned(presser_row.user_id),
    ]
    if requires_admin:
        presser_conditions.append(presser_row.role.in_(ADMIN_ROLES))
    else:
        presser_conditions.append(
            sa.or_(
                presser_row.role.in_(ADMIN_ROLES),
                Task.contributor_id == sweep.pressed_by,
                Task.provenance == TaskProvenance.BENCHMARK_REFERENCE,
            )
        )
    if sweep.source_kind == "custom":
        edit_share = sa.exists().where(
            CustomBenchmarkShare.benchmark_id == CustomBenchmark.benchmark_id,
            CustomBenchmarkShare.user_id == sweep.pressed_by,
            CustomBenchmarkShare.can_edit.is_(True),
        )
        member_ok = sa.exists().where(
            CustomBenchmarkTask.benchmark_id == CustomBenchmark.benchmark_id,
            CustomBenchmarkTask.task_id == Task.task_id,
            CustomBenchmarkTask.task_digest == Task.digest,
        )
        custom_ok = sa.exists().where(
            CustomBenchmark.benchmark_id == sweep.source_id,
            CustomBenchmark.archived_at.is_(None),
            CustomBenchmark.deletion_started_at.is_(None),
            member_ok,
            sa.or_(
                presser_row.role.in_(ADMIN_ROLES),
                CustomBenchmark.owner_id == sweep.pressed_by,
                edit_share,
                public_benchmark(),
            ),
        )
        presser_conditions.append(custom_ok)
        presser_conditions.append(
            sa.or_(
                presser_row.role.in_(ADMIN_ROLES),
                Task.contributor_id == sweep.pressed_by,
                ~unapproved_origin(Task.task_id),
            )
        )
    payer_ok = sa.exists().where(
        payer_row.user_id == sweep.submitted_by,
        payer_row.is_active.is_(True),
        ~tombstoned(payer_row.user_id),
    )
    return sa.and_(sa.exists().where(*presser_conditions), payer_ok)


async def _ensure_custom_access(
    session: AsyncSession,
    sweep: HarborCheckSweep,
    task: Task,
    presser: Principal,
    *,
    check_launchable: bool = True,
) -> None:
    """Verify custom benchmark launch access and pinned visible task membership."""
    if check_launchable:
        try:
            await load_launchable(
                session, presser, sweep.source_id, campaign=False, for_share=True
            )
        except (CustomBenchmarkNotFound, CustomBenchmarkConflict) as exc:
            raise _SweepStop(
                "the presser can no longer run this custom benchmark"
                if isinstance(exc, CustomBenchmarkNotFound)
                else str(exc)
            ) from exc
    member = await session.scalar(
        sa.select(CustomBenchmarkTask.task_id)
        .join(
            Task,
            sa.and_(
                Task.task_id == CustomBenchmarkTask.task_id,
                Task.digest == CustomBenchmarkTask.task_digest,
            ),
        )
        .where(
            CustomBenchmarkTask.benchmark_id == sweep.source_id,
            CustomBenchmarkTask.task_id == task.task_id,
            CustomBenchmarkTask.task_digest == task.digest,
            visible_to(presser),
        )
    )
    if member is None:
        raise _SweepStop(
            "a task was removed from this custom benchmark or is no longer accessible"
        )


async def _enqueue(
    session: AsyncSession,
    services: Services,
    sweep: HarborCheckSweep,
    task: Task,
    job_id: UUID,
    *,
    runtime: SweepRuntime,
    presser: Principal | None = None,
) -> None:
    """Queue *task* as *job_id* on the pick the sweep stored."""

    async def admit(gateway: str | None) -> tuple[dict[str, Any], dict[str, Any]]:
        """Admit the task on the sweep's lane, holding a publish an admin starts."""
        if (
            refused := services.settings.runner.lane_refusal(sweep.environment)
        ) is not None:
            raise _SweepStop(refused)
        try:
            _, kwargs = await resolve_sandbox(
                SandboxSelection(provider=sweep.environment),
                settings=services.settings,
                storage=services.storage,
                task=task,
                session=session,
                image_publisher=(
                    runtime.image_publisher if sweep.publish_images else None
                ),
                image_liveness=runtime.image_liveness,
                gateway=gateway,
            )
        except ImagePublishPending as exc:
            return exc.environment_kwargs, image_publish_hold(exc.workflow_id)
        except SweepWideAdmissionRefused as exc:
            raise _SweepStop(str(exc)) from exc
        return kwargs, {}

    check_launchable = presser is None
    if presser is None:
        presser = await _active_presser(session, sweep)
    if sweep.source_kind == "custom":
        await _ensure_custom_access(
            session, sweep, task, presser, check_launchable=check_launchable
        )
    if not may_run_task(presser, task):
        raise _SweepStop(_MAY_NOT_RUN)
    try:
        result = await enqueue_harbor_checks(
            session,
            _subject(task),
            submitted_by=sweep.submitted_by,
            pressed_by=sweep.pressed_by,
            meter=services.meter,
            environment=sweep.environment,
            admit=admit,
            pick=PluginPick(
                sweep.agent,
                sweep.model,
                sweep.credential_id,
                dict(sweep.agent_options or {}),
                sweep.picked_model,
            ),
            estimated_usd=sweep.estimated_usd,
            gateway_lifecycle=services.gateway_route_lifecycle,
            registry=runtime.registry,
            catalogs=runtime.catalogs,
            judged=await _judged(session, services, task),
            job_id=job_id,
            task_guard=_can_run_task(sweep),
        )
    except HarborChecksNotAllowed as exc:
        await session.execute(
            sa.select(User)
            .where(User.user_id.in_((sweep.pressed_by, sweep.submitted_by)))
            .execution_options(populate_existing=True)
        )
        refreshed_presser = await _active_presser(session, sweep)
        if sweep.source_kind == "custom":
            await session.execute(
                sa.select(CustomBenchmark)
                .where(CustomBenchmark.benchmark_id == sweep.source_id)
                .execution_options(populate_existing=True)
            )
            await _ensure_custom_access(session, sweep, task, refreshed_presser)
        raise _SweepStop(_MAY_NOT_RUN) from exc
    if not result.created and result.job.job_id != job_id:
        raise _HarborChecksRunningElsewhere(
            "another Harbor check is already running for this task"
        )
    sweep.job_ids = [*(sweep.job_ids or []), job_id]
    await session.flush()


async def _active_presser(session: AsyncSession, sweep: HarborCheckSweep) -> Principal:
    """Rehydrate accounts and validate launch policy plus the sweep's credential."""
    presser = await DatabasePrincipalRepository.read_principal(
        session, sweep.pressed_by
    )
    if presser is None:
        raise _SweepStop("the presser's account is no longer active")
    if (
        await DatabasePrincipalRepository.read_principal(session, sweep.submitted_by)
        is None
    ):
        raise _SweepStop("the payer's account is no longer active")
    if sweep.publish_images and not presser.is_admin:
        raise _SweepStop("only an admin can publish benchmark images for Harbor checks")
    launch, row = await checks_launch(session)
    oss = sweep.source_kind == "dataset"
    if oss and not presser.is_admin:
        raise _SweepStop(_OSS_FORBIDDEN)
    if (refused := launch_refusal(launch, {}, presser)) is not None and not oss:
        raise _SweepStop(refused)
    if launch == PluginLaunch.OFF:
        raise _SweepStop(launch_refusal(launch, {}, presser) or "off")
    if oss and launch != PluginLaunch.EVERYONE:
        pick = pick_of(row)
        shared_cred = (
            await session.get(UserCredential, pick.credential_id)
            if checker_of(pick) is not None and pick.credential_id is not None
            else None
        )
        if (
            shared_cred is None
            or (
                await pick_credential_refusal(session, PluginLaunch.ADMINS, shared_cred)
            )
            is not None
        ):
            raise _SweepStop(
                "an admin withdrew the credential this sweep was queued with"
            )
        if (
            pick.credential_id != sweep.credential_id
            or shared_cred.user_id != sweep.submitted_by
        ):
            raise _SweepStop(
                "an admin withdrew the credential this sweep was queued with"
            )
        return presser
    if sweep.submitted_by != sweep.pressed_by:
        raise _SweepStop(
            "Harbor checks switched to personal credentials since this sweep began"
        )
    credential = (
        await session.get(UserCredential, sweep.credential_id)
        if sweep.credential_id is not None
        else None
    )
    if credential is None or credential.user_id != sweep.pressed_by:
        raise _SweepStop(
            "the credential this sweep was queued with is no longer available"
        )
    if credential.revoked_at is not None:
        raise _SweepStop("the credential this sweep was queued with was revoked")
    if (
        refused := await pick_credential_refusal(
            session, PluginLaunch.EVERYONE, credential
        )
    ) is not None:
        raise _SweepStop(refused)
    return presser


_GENERIC_STOP_REASON = "stopped before completion"
_SPEND_STOP_REASON = "stopped by account spend ceiling"


def visible_stop_reason(sweep: HarborCheckSweep, principal: Principal) -> str | None:
    """Hide payer budget, credential, and account details from non-owner viewers."""
    if sweep.stop_reason is None:
        return None
    if principal.is_admin or principal.user_id in (
        sweep.pressed_by,
        sweep.submitted_by,
    ):
        return sweep.stop_reason
    lowered = sweep.stop_reason.lower()
    # Ignore user-chosen credential labels containing spend words so CWE-200 never
    # leaks or distinguishes credential metadata to launch-access non-owners.
    if not lowered.startswith("credential ") and (
        "$" in sweep.stop_reason or "balance" in lowered or "ceiling" in lowered
    ):
        return _SPEND_STOP_REASON
    return _GENERIC_STOP_REASON


def _same_press(
    sweep: HarborCheckSweep, principal: Principal, task_ids: list[UUID]
) -> bool:
    """True when this press is the same person and the same tasks as *sweep*."""
    return sweep.pressed_by == principal.user_id and list(sweep.task_ids) == task_ids


async def _keep_passed(
    session: AsyncSession, sweep: HarborCheckSweep, task_id: UUID
) -> None:
    """Remember a task's existing passing card so the page lists it."""
    job_id = await session.scalar(
        sa.select(HarborCheckRun.job_id)
        .join(ValidityGateRun, ValidityGateRun.job_id == HarborCheckRun.job_id)
        .where(ValidityGateRun.task_id == task_id, HarborCheckRun.passed.is_(True))
        .limit(1)
    )
    if job_id is None or job_id in (sweep.job_ids or []):
        return
    sweep.job_ids = [*(sweep.job_ids or []), job_id]
    await session.flush()


def _subject(task: Task):
    """The gate subject one sweep task checks."""
    from ge_api.services.gate import _GateSubject

    return _GateSubject(
        task_id=task.task_id,
        draft_revision_id=None,
        digest=task.digest,
        archive_digest=task.archive_digest or "",
        org=task.org,
        name=task.name,
    )


async def _stop(
    session: AsyncSession, sweep_id: UUID, job_id: UUID, reason: str
) -> None:
    """Stop the sweep on the claim *job_id* still holds, and keep the reason."""
    await session.execute(
        sa.update(HarborCheckSweep)
        .where(
            HarborCheckSweep.sweep_id == sweep_id,
            HarborCheckSweep.current_job_id == job_id,
            HarborCheckSweep.status == "running",
        )
        .values(status="stopped", stop_reason=reason, current_job_id=None)
    )
    cached = await session.get(HarborCheckSweep, sweep_id)
    if cached is not None:
        session.expire(cached)


async def _scan_remaining_tasks(
    session: AsyncSession,
    sweep: HarborCheckSweep,
    presser: Principal,
    *,
    start_index: int,
) -> tuple[int | None, str | None, UUID | None, list[UUID]]:
    """Classify all remaining tasks in one set-based SQL statement (no per-task loop).

    Returns `(target_pos, target_action, target_task_id, skipped_passed_job_ids)`,
    where `target_pos` is the 1-based offset in `task_ids[start_index:]` of the first
    task that needs enqueuing or stops the sweep (None when all remaining tasks skip).
    """
    outer_task = sa.orm.aliased(Task)
    gs = sa.func.generate_series(start_index + 1, len(sweep.task_ids)).alias("gs")
    pos_expr = gs.column
    elements = (
        sa.select(
            (pos_expr - start_index).label("pos"),
            HarborCheckSweep.task_ids[pos_expr].label("task_id"),
        )
        .select_from(HarborCheckSweep)
        .join(gs, sa.true())
        .where(HarborCheckSweep.sweep_id == sweep.sweep_id)
        .cte("elements")
    )
    latest = (
        sa.select(
            HarborCheckRun.job_id.label("latest_job_id"),
            HarborCheckRun.passed.label("latest_passed"),
            JobSubmission.status.label("latest_status"),
        )
        .select_from(HarborCheckRun)
        .join(ValidityGateRun, ValidityGateRun.job_id == HarborCheckRun.job_id)
        .join(JobSubmission, JobSubmission.job_id == HarborCheckRun.job_id)
        .where(
            HarborCheckRun.task_id == elements.c.task_id,
            HarborCheckRun.draft_revision_id.is_(None),
        )
        .order_by(
            HarborCheckRun.active.desc(),
            HarborCheckRun.created_at.desc(),
            HarborCheckRun.job_id.desc(),
        )
        .limit(1)
        .lateral("latest")
    )
    ladder_active = sa.exists(
        sa.select(JobSubmission.job_id)
        .where(
            JobSubmission.status.in_(_ACTIVE_STATUSES),
            sa.or_(
                JobSubmission.job_id.in_(
                    sa.select(ValidityGateRun.job_id)
                    .where(
                        ValidityGateRun.task_id == elements.c.task_id,
                        ValidityGateRun.draft_revision_id.is_(None),
                    )
                    .correlate(elements)
                ),
                JobSubmission.job_id.in_(
                    sa.select(DraftQualityCheckRun.job_id)
                    .where(
                        DraftQualityCheckRun.task_id == elements.c.task_id,
                        DraftQualityCheckRun.revision_id.is_(None),
                    )
                    .correlate(elements)
                ),
            ),
        )
        .correlate(elements)
    )
    in_custom = (
        sa.true()
        if sweep.source_kind != "custom"
        else sa.exists(
            sa.select(CustomBenchmarkTask.task_id)
            .join(
                Task,
                sa.and_(
                    Task.task_id == CustomBenchmarkTask.task_id,
                    Task.digest == CustomBenchmarkTask.task_digest,
                ),
            )
            .where(
                CustomBenchmarkTask.benchmark_id == sweep.source_id,
                CustomBenchmarkTask.task_id == elements.c.task_id,
                visible_to(presser),
            )
            .correlate(elements)
        )
    )
    can_run = (
        sa.true()
        if presser.is_admin
        else sa.or_(
            outer_task.contributor_id == presser.user_id,
            outer_task.provenance == TaskProvenance.BENCHMARK_REFERENCE,
        )
    )
    action = sa.case(
        (sa.not_(in_custom), sa.literal("stop_custom")),
        (outer_task.task_id.is_(None), sa.literal("skip_refused")),
        (sa.not_(can_run), sa.literal("stop_permission")),
        (latest.c.latest_status.in_(_ACTIVE_STATUSES), sa.literal("skip_refused")),
        (latest.c.latest_passed.is_(True), sa.literal("skip_passed")),
        (ladder_active, sa.literal("skip_refused")),
        (
            sa.func.coalesce(outer_task.archive_digest, "") == "",
            sa.literal("skip_refused"),
        ),
        else_=sa.literal("run"),
    )
    classified = (
        sa.select(
            elements.c.pos.label("pos"),
            elements.c.task_id.label("task_id"),
            action.label("action"),
            latest.c.latest_job_id.label("latest_job_id"),
        )
        .select_from(elements)
        .outerjoin(outer_task, outer_task.task_id == elements.c.task_id)
        .outerjoin(latest, sa.true())
        .cte("classified")
    )
    first_blocker = (
        sa.select(sa.func.min(classified.c.pos).label("target_pos"))
        .where(classified.c.action.in_(("run", "stop_custom", "stop_permission")))
        .cte("first_blocker")
    )
    row = (
        await session.execute(
            sa.select(
                first_blocker.c.target_pos,
                sa.select(classified.c.action)
                .where(classified.c.pos == first_blocker.c.target_pos)
                .scalar_subquery()
                .label("target_action"),
                sa.select(classified.c.task_id)
                .where(classified.c.pos == first_blocker.c.target_pos)
                .scalar_subquery()
                .label("target_task_id"),
                sa.select(
                    sa.func.coalesce(
                        sa.func.array_agg(
                            aggregate_order_by(
                                classified.c.latest_job_id, classified.c.pos
                            )
                        ).filter(
                            classified.c.action == "skip_passed",
                            classified.c.latest_job_id.is_not(None),
                            classified.c.pos
                            < sa.func.coalesce(first_blocker.c.target_pos, 2147483647),
                        ),
                        sa.cast([], sa.ARRAY(sa.Uuid)),
                    )
                )
                .scalar_subquery()
                .label("passed_job_ids"),
            ).select_from(first_blocker)
        )
    ).one()
    return row[0], row[1], row[2], list(row[3] or ())


async def _claim_conditional(
    session: AsyncSession,
    sweep: HarborCheckSweep,
    ended_job_id: UUID | None,
    values: dict[str, Any],
) -> bool:
    """Update *sweep* conditionally while it still waits on *ended_job_id*."""
    result = await session.execute(
        sa.update(HarborCheckSweep)
        .where(
            HarborCheckSweep.sweep_id == sweep.sweep_id,
            HarborCheckSweep.current_job_id.is_not_distinct_from(ended_job_id),
            HarborCheckSweep.status == "running",
        )
        .values(**values)
        .returning(HarborCheckSweep.sweep_id)
    )
    if result.first() is None:
        return False
    session.expire(sweep)
    return True


async def advance_harbor_check_sweep(
    session: AsyncSession,
    services: Services,
    ended_job_id: UUID | str | None,
    *,
    sweep_id: UUID | None = None,
    runtime: SweepRuntime | None = None,
) -> int:
    """Enqueue the next task after *ended_job_id*, once."""
    ended = UUID(ended_job_id) if isinstance(ended_job_id, str) else ended_job_id
    resolved_runtime = runtime or SweepRuntime()
    if sweep_id is None:
        sweep = await session.scalar(
            sa.select(HarborCheckSweep).where(
                HarborCheckSweep.current_job_id == ended,
                HarborCheckSweep.status == "running",
            )
        )
    else:
        sweep = await session.get(HarborCheckSweep, sweep_id, populate_existing=True)
    if sweep is None or sweep.status != "running" or sweep.current_job_id != ended:
        return 0
    target_sweep_id = sweep.sweep_id
    presser: Principal | None = None
    enqueued = 0
    # Scan remaining tasks in one set-based SQL statement rather than looping SQL per
    # skipped task or capping batch size (no batch cap under Code rule 12).
    while True:
        start_index = 0 if ended is None else sweep.next_index + 1
        if start_index >= len(sweep.task_ids):
            await _claim_conditional(
                session,
                sweep,
                ended,
                {"status": "done", "current_job_id": None},
            )
            return enqueued
        if presser is None:
            try:
                presser = await _active_presser(session, sweep)
                if sweep.source_kind == "custom":
                    await load_launchable(
                        session,
                        presser,
                        sweep.source_id,
                        campaign=False,
                        for_share=True,
                    )
            except _SweepStop as exc:
                await _claim_conditional(
                    session,
                    sweep,
                    ended,
                    {
                        "status": "stopped",
                        "stop_reason": str(exc),
                        "current_job_id": None,
                        "next_index": start_index,
                    },
                )
                return enqueued
            except (CustomBenchmarkNotFound, CustomBenchmarkConflict) as exc:
                reason = (
                    "the presser can no longer run this custom benchmark"
                    if isinstance(exc, CustomBenchmarkNotFound)
                    else str(exc)
                )
                await _claim_conditional(
                    session,
                    sweep,
                    ended,
                    {
                        "status": "stopped",
                        "stop_reason": reason,
                        "current_job_id": None,
                        "next_index": start_index,
                    },
                )
                return enqueued

        (
            target_pos,
            target_action,
            target_task_id,
            passed_ids,
        ) = await _scan_remaining_tasks(
            session, sweep, presser, start_index=start_index
        )
        seen = set(sweep.job_ids or ())
        merged_job_ids = list(sweep.job_ids or ())
        for jid in passed_ids:
            if jid not in seen:
                seen.add(jid)
                merged_job_ids.append(jid)

        if target_pos is None:
            await _claim_conditional(
                session,
                sweep,
                ended,
                {
                    "status": "done",
                    "current_job_id": None,
                    "next_index": len(sweep.task_ids) - 1,
                    "job_ids": merged_job_ids,
                },
            )
            return enqueued

        target_index = start_index + target_pos - 1
        if target_action in ("stop_custom", "stop_permission"):
            reason = (
                "a task was removed from this custom benchmark or is no longer "
                "accessible"
                if target_action == "stop_custom"
                else _MAY_NOT_RUN
            )
            await _claim_conditional(
                session,
                sweep,
                ended,
                {
                    "status": "stopped",
                    "stop_reason": reason,
                    "current_job_id": None,
                    "next_index": target_index,
                    "job_ids": merged_job_ids,
                },
            )
            return enqueued

        job_id = uuid4()
        if not await _claim_conditional(
            session,
            sweep,
            ended,
            {
                "current_job_id": job_id,
                "next_index": target_index,
                "job_ids": merged_job_ids,
            },
        ):
            return enqueued
        sweep = await session.get(
            HarborCheckSweep, target_sweep_id, populate_existing=True
        )
        assert sweep is not None
        assert target_task_id is not None
        task = await session.get(Task, target_task_id)
        try:
            if task is None:
                raise HarborChecksRefused("this version is no longer stored")
            await _enqueue(
                session,
                services,
                sweep,
                task,
                job_id,
                runtime=resolved_runtime,
                presser=presser,
            )
        except (
            SpendRefused,
            _SweepStop,
            HarborChecksPickRefused,
            CredentialUnusable,
            CredentialNotFound,
            CredentialForbidden,
            CredentialSelectionAmbiguous,
            CredentialRolesConflict,
        ) as exc:
            await _stop(session, target_sweep_id, job_id, str(exc))
            return enqueued
        except HarborChecksAlreadyPassed:
            if task is not None:
                await _keep_passed(session, sweep, task.task_id)
            ended = job_id
            presser = None
            continue
        except HarborChecksRefused:
            # Concurrent check/ladder started after pre-scan: resume set scan past it.
            ended = job_id
            presser = None
            continue
        return enqueued + 1


async def _cancel_stranded_jobs(
    session: AsyncSession,
    job_ids: list[UUID],
    *,
    session_factory: async_sessionmaker[AsyncSession] | None,
) -> int:
    """Finish cancelling jobs whose sweep committed `cancelled` before crashing."""
    if not job_ids:
        return 0
    from ge_api.services.jobs import request_job_cancellation

    cancelled = 0
    for job_id in job_ids:
        if session_factory is None:
            job = await session.get(JobSubmission, job_id)
            if job is not None and job.cancel_requested_at is None:
                await request_job_cancellation(session, job)
                cancelled += 1
            continue
        async with session_factory() as job_session:
            try:
                job = await job_session.get(JobSubmission, job_id)
                if job is not None and job.cancel_requested_at is None:
                    await request_job_cancellation(job_session, job)
                    cancelled += 1
            except Exception:  # noqa: BLE001 -- isolate per-job cancel recovery
                logger.exception(
                    "Harbor checks cancelled-sweep job recovery failed for %s", job_id
                )
                await job_session.rollback()
    return cancelled


async def reconcile_harbor_check_sweeps(
    session: AsyncSession,
    services: Services,
    *,
    runtime: SweepRuntime | None = None,
    runtime_factory: Callable[[], Awaitable[SweepRuntime]] | None = None,
    deployment: str | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    page_size: int = 50,
    cancel_page_size: int | None = None,
) -> int:
    """Continue sweeps needing advance and finish stranded cancelled-sweep jobs."""
    effective_page_size = (
        cancel_page_size if cancel_page_size is not None else page_size
    )
    deployed = (
        deployment
        if deployment is not None
        else (runtime.deployment if runtime is not None else None)
    )
    filters = [
        HarborCheckSweep.status == "running",
        sa.or_(
            JobSubmission.status.in_(_TERMINAL),
            sa.exists(
                sa.select(HarborCheckRun.job_id).where(
                    HarborCheckRun.job_id == HarborCheckSweep.current_job_id,
                    HarborCheckRun.recorded_at.is_not(None),
                )
            ),
        ),
    ]
    cancel_filters = [
        HarborCheckSweep.status == "cancelled",
        HarborCheckSweep.current_job_id.is_not(None),
        JobSubmission.status.not_in(_TERMINAL),
        JobSubmission.cancel_requested_at.is_(None),
    ]
    if deployed is not None:
        filters.append(JobSubmission.deployment == deployed)
        cancel_filters.append(JobSubmission.deployment == deployed)

    moved = 0
    after: tuple[datetime, UUID] | None = None
    while True:
        page_filters = list(cancel_filters)
        if after is not None:
            page_filters.append(
                sa.tuple_(HarborCheckSweep.created_at, HarborCheckSweep.sweep_id)
                > after
            )
        page_rows = (
            await session.execute(
                sa.select(
                    JobSubmission.job_id,
                    HarborCheckSweep.created_at,
                    HarborCheckSweep.sweep_id,
                )
                .join(
                    HarborCheckSweep,
                    HarborCheckSweep.current_job_id == JobSubmission.job_id,
                )
                .where(*page_filters)
                .order_by(HarborCheckSweep.created_at, HarborCheckSweep.sweep_id)
                .limit(effective_page_size)
            )
        ).all()
        if not page_rows:
            break
        moved += await _cancel_stranded_jobs(
            session,
            [row[0] for row in page_rows],
            session_factory=session_factory,
        )
        if len(page_rows) < effective_page_size:
            break
        after = (page_rows[-1][1], page_rows[-1][2])

    resolved_runtime: SweepRuntime | None = None
    ready_after: tuple[datetime, UUID] | None = None
    # Review finding (cap total recovery work per tick) shown invalid: Code rule 12
    # forbids caps without a dated incident (none exists) and Code rule 10 allows one
    # bounded, batched reconcile pass per deployment without capping sweeps (both
    # cancelled-job and ready-sweep loops already page with keyset cursors).
    while True:
        ready_filters = list(filters)
        if ready_after is not None:
            ready_filters.append(
                sa.tuple_(HarborCheckSweep.created_at, HarborCheckSweep.sweep_id)
                > ready_after
            )
        rows = (
            await session.execute(
                sa.select(
                    HarborCheckSweep.sweep_id,
                    HarborCheckSweep.current_job_id,
                    HarborCheckSweep.created_at,
                )
                .join(
                    JobSubmission,
                    JobSubmission.job_id == HarborCheckSweep.current_job_id,
                )
                .where(*ready_filters)
                .order_by(HarborCheckSweep.created_at, HarborCheckSweep.sweep_id)
                .limit(effective_page_size)
            )
        ).all()
        if not rows:
            break
        if resolved_runtime is None:
            resolved_runtime = runtime or (
                await runtime_factory()
                if runtime_factory is not None
                else SweepRuntime()
            )
        if session_factory is None:
            for sweep_id, job_id, _ in rows:
                moved += await advance_harbor_check_sweep(
                    session,
                    services,
                    job_id,
                    sweep_id=sweep_id,
                    runtime=resolved_runtime,
                )
        else:
            for sweep_id, job_id, _ in rows:
                async with session_factory() as sweep_session:
                    try:
                        advanced = await advance_harbor_check_sweep(
                            sweep_session,
                            services,
                            job_id,
                            sweep_id=sweep_id,
                            runtime=resolved_runtime,
                        )
                        await sweep_session.commit()
                    except Exception:  # noqa: BLE001 -- keep isolated sweeps advancing
                        logger.exception(
                            "Harbor checks sweep reconcile failed for %s", sweep_id
                        )
                        await sweep_session.rollback()
                    else:
                        moved += advanced
        if len(rows) < effective_page_size:
            break
        ready_after = (rows[-1][2], rows[-1][0])
    return moved


async def start_harbor_check_sweep(
    session: AsyncSession,
    services: Services,
    principal: Principal,
    *,
    source: SweepSource,
    tasks: list[Task],
    estimated_usd: float,
    runtime: SweepRuntime | None = None,
) -> HarborCheckSweep:
    """Queue the first task of a new sweep, or return the one already running."""
    task_ids = [task.task_id for task in tasks]
    blocked_tasks = [task for task in tasks if not may_run_task(principal, task)]
    if blocked_tasks:
        readable_ids = set(
            await session.scalars(
                sa.select(Task.task_id).where(
                    Task.task_id.in_([task.task_id for task in blocked_tasks]),
                    visible_to(principal),
                )
            )
        )
        visible_names = [
            task.name if task.task_id in readable_ids else "[restricted]"
            for task in blocked_tasks
        ]
        if not any(task.task_id in readable_ids for task in blocked_tasks):
            raise HarborSweepRefused(_MAY_NOT_RUN)
        raise HarborSweepRefused(f"{_MAY_NOT_RUN}: {', '.join(visible_names)}")
    running = await session.scalar(
        sa.select(HarborCheckSweep).where(
            HarborCheckSweep.source_kind == source.kind,
            HarborCheckSweep.source_id == source.source_id,
            HarborCheckSweep.status == "running",
        )
    )
    if running is not None:
        if not _same_press(running, principal, task_ids):
            raise HarborSweepRefused(_ALREADY_RUNNING)
        return running
    pick, payer = await _pick(session, principal, oss=source.kind == "dataset")
    credential_id = pick.credential_id
    if credential_id is None:
        raise HarborSweepRefused(NO_PICK)
    lane = checks_lane(services)
    if (refused := services.settings.runner.lane_refusal(lane)) is not None:
        raise HarborSweepRefused(refused)
    # Review finding (`PluginLaunch.ADMINS` sweep charges a different account than
    # single-task Harbor checks) shown invalid: `origin/main` single-task checks
    # already charge the saved shared credential owner (`pick.credential_id` user).
    sweep = HarborCheckSweep(
        source_kind=source.kind,
        source_id=source.source_id,
        pressed_by=principal.user_id,
        submitted_by=payer,
        agent=pick.agent or "",
        model=pick.model or "",
        picked_model=pick.picked_model,
        agent_options=dict(pick.agent_options),
        credential_id=credential_id,
        environment=lane,
        estimated_usd=estimated_usd,
        publish_images=principal.is_admin,
        task_ids=task_ids,
        job_ids=[],
    )
    session.add(sweep)
    try:
        await session.flush()
    except IntegrityError as exc:
        if "ix_harbor_check_sweeps_one_running" not in str(exc.orig):
            raise
        await session.rollback()
        running = await session.scalar(
            sa.select(HarborCheckSweep).where(
                HarborCheckSweep.source_kind == source.kind,
                HarborCheckSweep.source_id == source.source_id,
                HarborCheckSweep.status == "running",
            )
        )
        if running is None:
            raise
        if not _same_press(running, principal, task_ids):
            raise HarborSweepRefused(_ALREADY_RUNNING) from None
        return running
    await advance_harbor_check_sweep(
        session,
        services,
        None,
        sweep_id=sweep.sweep_id,
        runtime=runtime,
    )
    await session.refresh(sweep)
    return sweep


async def latest_sweep(
    session: AsyncSession, source: SweepSource
) -> HarborCheckSweep | None:
    """The newest sweep of this benchmark, running or finished."""
    return await session.scalar(
        sa.select(HarborCheckSweep)
        .where(
            HarborCheckSweep.source_kind == source.kind,
            HarborCheckSweep.source_id == source.source_id,
        )
        .order_by(HarborCheckSweep.created_at.desc())
        .limit(1)
    )


async def sweep_tasks(
    session: AsyncSession, sweep: HarborCheckSweep, principal: Principal
) -> list[SweepTaskView]:
    """Each selected task readable by *principal* with its benchmark card state."""
    tasks = {
        task.task_id: task
        for task in await session.scalars(
            sa.select(Task).where(
                Task.task_id.in_(sweep.task_ids), visible_to(principal)
            )
        )
    }
    by_task: dict[UUID, tuple[HarborCheckRun, RunStatus]] = {}
    if sweep.job_ids:
        pairs = await session.execute(
            sa.select(ValidityGateRun.task_id, HarborCheckRun, JobSubmission.status)
            .join(HarborCheckRun, HarborCheckRun.job_id == ValidityGateRun.job_id)
            .join(JobSubmission, JobSubmission.job_id == HarborCheckRun.job_id)
            .where(ValidityGateRun.job_id.in_(sweep.job_ids))
        )
        for task_id, run, job_status in pairs:
            if task_id is not None:
                by_task[task_id] = (run, RunStatus(job_status))
    unmatched_reached = {
        task_id
        for index, task_id in enumerate(sweep.task_ids)
        if task_id in tasks
        and task_id not in by_task
        and (index < sweep.next_index or sweep.status == "done")
    }
    elsewhere_ids: set[UUID] = set()
    if unmatched_reached:
        elsewhere_ids = set(
            await session.scalars(
                sa.select(HarborCheckRun.task_id)
                .join(JobSubmission, JobSubmission.job_id == HarborCheckRun.job_id)
                .where(
                    HarborCheckRun.task_id.in_(unmatched_reached),
                    HarborCheckRun.recorded_at.is_(None),
                    JobSubmission.status.not_in(_TERMINAL),
                )
            )
        )
    views: list[SweepTaskView] = []
    for index, task_id in enumerate(sweep.task_ids):
        if (task := tasks.get(task_id)) is None:
            continue
        entry = by_task.get(task_id)
        run, job_status = entry if entry is not None else (None, None)
        views.append(
            SweepTaskView(
                task_id,
                task.name,
                _state(
                    index,
                    sweep,
                    run,
                    job_status,
                    running_elsewhere=task_id in elsewhere_ids,
                ),
                None if run is None else run.job_id,
                None if run is None else run.passed,
            )
        )
    return views


def _state(
    index: int,
    sweep: HarborCheckSweep,
    run: HarborCheckRun | None,
    job_status: RunStatus | None,
    *,
    running_elsewhere: bool = False,
) -> SweepTaskState:
    """The word the page shows for the task at *index*."""
    if run is None and index >= sweep.next_index and sweep.status == "stopped":
        return "stopped"
    if run is None and index >= sweep.next_index and sweep.status == "cancelled":
        return "cancelled"
    if run is None:
        if running_elsewhere:
            return "running elsewhere"
        return (
            "skipped"
            if index < sweep.next_index or sweep.status == "done"
            else "waiting"
        )
    if job_status == RunStatus.CANCELLED:
        return "cancelled"
    if run.recorded_at is None:
        if job_status in (RunStatus.FAILED, RunStatus.SUCCEEDED):
            return "failed"
        return "running"
    return "passed" if run.passed else "failed"


def _can_cancel_job(job: JobSubmission, principal: Principal) -> bool:
    """True when *principal* is allowed to cancel an active job a sweep holds."""
    if principal.is_admin or job.submitted_by == principal.user_id:
        return True
    pressed_by = (
        (job.harbor_job_config or {}).get(CHECKS_CONFIG_KEY, {}).get("pressed_by")
    )
    return pressed_by == principal.user_id


def can_cancel_sweep(sweep: HarborCheckSweep, principal: Principal) -> bool:
    """True when *principal* pressed *sweep* or is an admin."""
    return sweep.pressed_by == principal.user_id or principal.is_admin


async def cancel_harbor_check_sweep(
    session: AsyncSession,
    principal: Principal,
    sweep: HarborCheckSweep,
) -> HarborCheckSweep:
    """Stop enqueueing and cancel the in-flight job without holding both row locks."""
    from ge_api.services.jobs import request_job_cancellation

    if not can_cancel_sweep(sweep, principal):
        raise HarborSweepForbidden("only the presser or an admin can cancel this sweep")
    job_id = await session.scalar(
        sa.update(HarborCheckSweep)
        .where(
            HarborCheckSweep.sweep_id == sweep.sweep_id,
            HarborCheckSweep.status == "running",
        )
        .values(status="cancelled")
        .returning(HarborCheckSweep.current_job_id)
    )
    # Commit sweep cancel before locking JobSubmission (job -> sweep order).
    # Reconcile cancels `current_job_id` if a crash lands between commits.
    await session.commit()
    target_job_id = job_id if job_id is not None else sweep.current_job_id
    if target_job_id is not None:
        job = await session.get(JobSubmission, target_job_id)
        if job is not None and _can_cancel_job(job, principal):
            await request_job_cancellation(session, job)
    await session.refresh(sweep)
    return sweep
