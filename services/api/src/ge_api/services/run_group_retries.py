"""Durable retry requests and replacement lineage for run-group slots."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ge_api.db.tables import (
    Job,
    JobCredential,
    JobEnv,
    JobGatewayRoute,
    JobModelRoute,
    JobModelTarget,
    JobSandboxImage,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptRetryRequest,
    RunGroupAttemptSlot,
)
from ge_api.services.run_groups import (
    RunGroupNotFound,
    RunGroupRefused,
    canonical_run_group_digest,
)
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus
from ge_core.retry_policy import (
    RetryClassification,
    RetryScheduleReason,
    SystemError,
    SystemErrorKind,
    classify_retry_outcome,
    decide_retry_schedule,
)

_RETRY_BASE_DELAY = timedelta(seconds=10)
_RETRY_MAX_DELAY = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class AttemptExecutionRead:
    attempt_number: int
    job_id: UUID
    predecessor_job_id: UUID | None
    reason_code: SystemErrorKind | None
    next_attempt_at: datetime | None
    is_current: bool


@dataclass(frozen=True, slots=True)
class AttemptReplacementResult:
    execution: AttemptExecutionRead
    replayed: bool


@dataclass(frozen=True, slots=True)
class PreparedGatewayCredential:
    """Fresh secret material prepared for one replacement gateway route."""

    key_alias: str
    token_id: str
    secret_ref: str


@dataclass(frozen=True, slots=True)
class AttemptRetryPolicy:
    """Stable group-wide retry ceilings; timing is derived by the service."""

    max_retries: int
    spend_ceiling_usd: Decimal


class RunGroupRetryPending(RunGroupRefused):
    """A terminal failure exists but its durable classification has not landed."""


async def read_run_group_attempt_execution_history(
    session: AsyncSession,
    slot_id: UUID,
    principal: Principal,
) -> tuple[AttemptExecutionRead, ...]:
    slot = await session.get(RunGroupAttemptSlot, slot_id)
    if slot is None:
        raise RunGroupNotFound(f"no run-group attempt slot {slot_id}")
    group = await session.get(RunGroup, slot.group_id)
    if group is None or not (
        principal.is_admin or group.submitted_by == principal.user_id
    ):
        raise RunGroupNotFound(f"no run-group attempt slot {slot_id}")
    current = await session.get(RunGroupAttemptCurrentExecution, slot_id)
    if current is None:
        raise RunGroupRefused("logical attempt slot has no current execution")
    executions = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptExecution)
            .where(RunGroupAttemptExecution.slot_id == slot_id)
            .order_by(RunGroupAttemptExecution.attempt_number)
        )
    )
    return tuple(
        AttemptExecutionRead(
            attempt_number=row.attempt_number,
            job_id=row.job_id,
            predecessor_job_id=row.predecessor_job_id,
            reason_code=row.reason_code,
            next_attempt_at=row.next_attempt_at,
            is_current=row.attempt_number == current.attempt_number
            and row.job_id == current.job_id,
        )
        for row in executions
    )


def _retry_request_digest(
    *,
    slot_id: UUID,
    classification: RetryClassification,
    max_retries: int,
    spend_ceiling_usd: Decimal,
) -> str:
    canonical_spend = (
        "0" if spend_ceiling_usd == 0 else format(spend_ceiling_usd.normalize(), "f")
    )
    return canonical_run_group_digest(
        {
            "slot_id": str(slot_id),
            "disposition": classification.disposition.value,
            "reason": classification.reason.value,
            "max_retries": max_retries,
            "spend_ceiling_usd": canonical_spend,
        }
    )


_RETAINED_SYSTEM_FAILURES = {
    "gateway_transport": SystemErrorKind.TRANSIENT_PROVIDER_5XX,
    "runner_transport": SystemErrorKind.SANDBOX_STARTUP_LOSS,
    "prelaunch_cleanup": SystemErrorKind.WORKER_LEASE_LOSS,
    "bundle_unavailable": SystemErrorKind.SANDBOX_STARTUP_LOSS,
}


def _retained_retry_classification(source: JobSubmission) -> RetryClassification:
    if (
        source.failure_stage is None
        and source.failure_reason is None
        and source.failure_retryable is None
    ):
        raise RunGroupRetryPending("terminal failure classification is still pending")
    kind = _RETAINED_SYSTEM_FAILURES.get(source.failure_reason or "")
    if (
        source.failure_stage != "agent"
        or source.failure_retryable is not True
        or kind is None
    ):
        raise RunGroupRefused(
            "logical attempt has no retained retryable system failure"
        )
    return classify_retry_outcome(SystemError(kind))


def _estimated_slot_spend(source: JobSubmission) -> Decimal:
    if source.estimated_usd is not None:
        total_estimate = Decimal(str(source.estimated_usd))
    elif source.model_route is not None:
        total_estimate = source.model_route.total_estimated_usd
    else:
        return Decimal(0)
    targets = source.harbor_job_config.get("agents")
    attempts = source.harbor_job_config.get("n_attempts")
    if (
        not isinstance(targets, list)
        or not targets
        or type(attempts) is not int
        or attempts < 1
    ):
        raise RunGroupRefused("retry source has no frozen spend denominator")
    return total_estimate / Decimal(len(targets) * attempts)


async def _retained_group_spend(session: AsyncSession, group_id: UUID) -> Decimal:
    lineage_jobs = (
        sa.select(
            RunGroupAttemptExecution.job_id,
            RunGroupAttemptExecution.attempt_number,
        )
        .where(RunGroupAttemptExecution.group_id == group_id)
        .distinct()
        .subquery()
    )
    retained = tuple(
        (
            await session.execute(
                sa.select(
                    Job.cost_usd,
                    JobSubmission.estimated_usd,
                    lineage_jobs.c.attempt_number,
                )
                .select_from(JobSubmission)
                .join(lineage_jobs, lineage_jobs.c.job_id == JobSubmission.job_id)
                .outerjoin(Job, Job.job_id == JobSubmission.job_id)
            )
        ).tuples()
    )
    return sum(
        (
            Decimal(str(actual if actual is not None else estimate))
            for actual, estimate, attempt_number in retained
            if actual is not None or (estimate is not None and attempt_number > 0)
        ),
        start=Decimal(0),
    )


def _target_ordinal(slot: RunGroupAttemptSlot, attempt_number: int) -> int:
    return slot.target_ordinal if attempt_number == 0 else 0


def _clone_model_route(
    source: JobModelRoute | None,
    target_ordinal: int,
    slot_estimate: Decimal | None,
) -> JobModelRoute | None:
    if source is None:
        return None
    if target_ordinal >= len(source.targets):
        raise RunGroupRefused("retry source has no frozen model target")
    target = source.targets[target_ordinal]
    return JobModelRoute(
        route_id=uuid4(),
        gateway_kind=source.gateway_kind,
        provider=source.provider,
        credential_id=source.credential_id,
        credential_source=source.credential_source,
        endpoint=source.endpoint,
        api_key_env=source.api_key_env,
        base_url_env=source.base_url_env,
        catalog_observed_at=source.catalog_observed_at,
        fresh_until=source.fresh_until,
        total_estimated_usd=slot_estimate or Decimal(0),
        targets=[
            JobModelTarget(
                ordinal=0,
                harness_name=target.harness_name,
                provider_model_id=target.provider_model_id,
                harbor_model_name=target.harbor_model_name,
                input_usd_per_token=target.input_usd_per_token,
                output_usd_per_token=target.output_usd_per_token,
                request_usd=target.request_usd,
                image_usd=target.image_usd,
                web_search_usd=target.web_search_usd,
                internal_reasoning_usd=target.internal_reasoning_usd,
                input_cache_read_usd_per_token=target.input_cache_read_usd_per_token,
                input_cache_write_usd_per_token=target.input_cache_write_usd_per_token,
                price_observed_at=target.price_observed_at,
            )
        ],
    )


def _clone_gateway_route(
    source: JobGatewayRoute | None,
    prepared: PreparedGatewayCredential | None,
    slot_estimate: Decimal | None,
) -> JobGatewayRoute | None:
    if source is None:
        if prepared is not None:
            raise RunGroupRefused("retry source has no frozen gateway route")
        return None
    if prepared is None:
        raise RunGroupRefused("retry replacement requires a fresh gateway credential")
    return JobGatewayRoute(
        gateway_id=source.gateway_id,
        key_alias=prepared.key_alias,
        model=source.model,
        protocol=source.protocol,
        max_budget_usd=slot_estimate or source.max_budget_usd,
        token_id=prepared.token_id,
        secret_ref=prepared.secret_ref,
    )


def _build_frozen_replacement(
    source: JobSubmission,
    slot: RunGroupAttemptSlot,
    source_attempt_number: int,
    prepared_gateway: PreparedGatewayCredential | None,
) -> JobSubmission:
    if source.kind != HARBOR_RUN_KIND:
        raise RunGroupRefused("retry source is not an ordinary Harbor run")
    target_ordinal = _target_ordinal(slot, source_attempt_number)
    expected_config = deepcopy(source.harbor_job_config)
    targets = expected_config.get("agents")
    if not isinstance(targets, list) or target_ordinal >= len(targets):
        raise RunGroupRefused("retry source has no frozen agent target")
    expected_config["agents"] = [targets[target_ordinal]]
    expected_config["n_attempts"] = 1
    has_estimate = source.estimated_usd is not None or source.model_route is not None
    slot_estimate = _estimated_slot_spend(source) if has_estimate else None
    return JobSubmission(
        kind=HARBOR_RUN_KIND,
        submitted_by=source.submitted_by,
        task_id=slot.task_id,
        status=RunStatus.PENDING,
        environment=source.environment,
        sandbox_project_id=source.sandbox_project_id,
        sandbox_region=source.sandbox_region,
        sandbox_machine_type=source.sandbox_machine_type,
        sandbox_provisioning_model=source.sandbox_provisioning_model,
        harbor_job_config=expected_config,
        estimated_usd=(float(slot_estimate) if slot_estimate is not None else None),
        max_attempts=source.max_attempts,
        credential_source=source.credential_source,
        env=[JobEnv(name=row.name, value=row.value) for row in source.env],
        credentials=[
            JobCredential(role=row.role, credential_id=row.credential_id)
            for row in source.credentials
        ],
        model_route=_clone_model_route(
            source.model_route, target_ordinal, slot_estimate
        ),
        gateway_route=_clone_gateway_route(
            source.gateway_route, prepared_gateway, slot_estimate
        ),
        sandbox_images=[
            JobSandboxImage(
                reference=row.reference,
                registry_reference=row.registry_reference,
            )
            for row in source.sandbox_images
        ],
    )


def _execution_read(
    row: RunGroupAttemptExecution, current: RunGroupAttemptCurrentExecution
) -> AttemptExecutionRead:
    return AttemptExecutionRead(
        row.attempt_number,
        row.job_id,
        row.predecessor_job_id,
        row.reason_code,
        row.next_attempt_at,
        row.attempt_number == current.attempt_number and row.job_id == current.job_id,
    )


async def create_run_group_attempt_replacement(
    session: AsyncSession,
    slot_id: UUID,
    principal: Principal,
    *,
    idempotency_key: str,
    policy: AttemptRetryPolicy,
    now: datetime,
    jitter: timedelta = timedelta(0),
    provider_retry_after: timedelta | None = None,
    prepared_gateway: PreparedGatewayCredential | None = None,
) -> AttemptReplacementResult:
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise RunGroupRefused("retry idempotency key must not be blank")
    if not isinstance(policy, AttemptRetryPolicy):
        raise RunGroupRefused("retry policy is required")
    max_retries = policy.max_retries
    spend_ceiling_usd = policy.spend_ceiling_usd
    if type(max_retries) is not int or max_retries < 0:
        raise RunGroupRefused("max retries must be a non-negative integer")
    if (
        not isinstance(spend_ceiling_usd, Decimal)
        or not spend_ceiling_usd.is_finite()
        or spend_ceiling_usd < 0
    ):
        raise RunGroupRefused("spend ceiling must be a finite non-negative Decimal")
    scope = json.dumps(
        ["run-group-attempt-retry", principal.user_id, idempotency_key],
        separators=(",", ":"),
    )
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": scope},
    )
    slot = await session.get(RunGroupAttemptSlot, slot_id)
    if slot is None:
        raise RunGroupNotFound(f"no run-group attempt slot {slot_id}")
    group = await session.scalar(
        sa.select(RunGroup).where(RunGroup.group_id == slot.group_id).with_for_update()
    )
    if group is None or not (
        principal.is_admin or group.submitted_by == principal.user_id
    ):
        raise RunGroupNotFound(f"no run-group attempt slot {slot_id}")
    current = await session.scalar(
        sa.select(RunGroupAttemptCurrentExecution)
        .where(RunGroupAttemptCurrentExecution.slot_id == slot_id)
        .with_for_update()
    )
    if current is None:
        raise RunGroupRefused("logical attempt slot has no current execution")
    existing = await session.scalar(
        sa.select(RunGroupAttemptRetryRequest).where(
            RunGroupAttemptRetryRequest.submitted_by == principal.user_id,
            RunGroupAttemptRetryRequest.idempotency_key == idempotency_key,
        )
    )
    if existing is not None:
        classification = classify_retry_outcome(SystemError(existing.reason_code))
        digest = _retry_request_digest(
            slot_id=slot_id,
            classification=classification,
            max_retries=max_retries,
            spend_ceiling_usd=spend_ceiling_usd,
        )
        if existing.slot_id != slot_id or existing.request_digest != digest:
            raise RunGroupRefused("idempotency key belongs to another retry intent")
        execution = await session.get(
            RunGroupAttemptExecution,
            (existing.slot_id, existing.replacement_attempt_number),
        )
        if execution is None:
            raise RunGroupRefused("retry request replacement lineage is incomplete")
        return AttemptReplacementResult(_execution_read(execution, current), True)
    source = await session.scalar(
        sa.select(JobSubmission)
        .where(JobSubmission.job_id == current.job_id)
        .options(
            selectinload(JobSubmission.env),
            selectinload(JobSubmission.credentials),
            selectinload(JobSubmission.sandbox_images),
            selectinload(JobSubmission.model_route).selectinload(JobModelRoute.targets),
            selectinload(JobSubmission.gateway_route),
        )
    )
    if source is None or not (
        source.status is RunStatus.FAILED or source.terminal_status is RunStatus.FAILED
    ):
        raise RunGroupRefused("only a terminal failed execution can be replaced")
    classification = _retained_retry_classification(source)
    frozen_policy = await session.scalar(
        sa.select(RunGroupAttemptRetryRequest)
        .where(RunGroupAttemptRetryRequest.group_id == slot.group_id)
        .order_by(RunGroupAttemptRetryRequest.source_attempt_number)
        .limit(1)
    )
    if frozen_policy is not None and (
        frozen_policy.max_retries != max_retries
        or frozen_policy.spend_ceiling_usd != spend_ceiling_usd
    ):
        raise RunGroupRefused("retry policy differs from the frozen group policy")
    schedule = decide_retry_schedule(
        classification,
        retry_attempt_count=current.attempt_number,
        max_retries=max_retries,
        cumulative_spend_usd=await _retained_group_spend(session, slot.group_id),
        estimated_next_spend_usd=_estimated_slot_spend(source),
        spend_ceiling_usd=spend_ceiling_usd,
        base_delay=_RETRY_BASE_DELAY,
        max_delay=_RETRY_MAX_DELAY,
        jitter=jitter,
        now=now,
        provider_retry_after=provider_retry_after,
    )
    if schedule.reason is not RetryScheduleReason.SCHEDULED:
        if schedule.reason is RetryScheduleReason.RETRY_COUNT_EXHAUSTED:
            raise RunGroupRefused("retry count ceiling is exhausted")
        if schedule.reason is RetryScheduleReason.SPEND_CEILING_EXCEEDED:
            raise RunGroupRefused("retry spend ceiling is exhausted")
        raise RunGroupRefused(f"logical attempt retry refused: {schedule.reason.value}")
    assert schedule.next_attempt_at is not None
    digest = _retry_request_digest(
        slot_id=slot_id,
        classification=classification,
        max_retries=max_retries,
        spend_ceiling_usd=spend_ceiling_usd,
    )
    reserved = await session.scalar(
        sa.select(RunGroupAttemptRetryRequest).where(
            RunGroupAttemptRetryRequest.slot_id == slot_id,
            RunGroupAttemptRetryRequest.source_attempt_number == current.attempt_number,
        )
    )
    if reserved is not None:
        raise RunGroupRefused("current logical attempt already has a retry request")
    replacement = _build_frozen_replacement(
        source, slot, current.attempt_number, prepared_gateway
    )
    attempt_number = current.attempt_number + 1
    replacement.available_at = schedule.next_attempt_at
    session.add(replacement)
    await session.flush()
    execution = RunGroupAttemptExecution(
        slot_id=slot.slot_id,
        attempt_number=attempt_number,
        group_id=slot.group_id,
        task_id=slot.task_id,
        job_id=replacement.job_id,
        predecessor_attempt_number=current.attempt_number,
        predecessor_job_id=current.job_id,
        reason_code=classification.reason,
        next_attempt_at=schedule.next_attempt_at,
    )
    session.add(execution)
    request = RunGroupAttemptRetryRequest(
        request_id=uuid4(),
        slot_id=slot.slot_id,
        group_id=slot.group_id,
        task_id=slot.task_id,
        submitted_by=principal.user_id,
        idempotency_key=idempotency_key,
        request_digest=digest,
        source_attempt_number=current.attempt_number,
        source_job_id=current.job_id,
        reason_code=classification.reason,
        next_attempt_at=schedule.next_attempt_at,
        max_retries=max_retries,
        spend_ceiling_usd=spend_ceiling_usd,
        replacement_attempt_number=attempt_number,
        replacement_job_id=replacement.job_id,
    )
    session.add(request)
    await session.flush()
    current.attempt_number = attempt_number
    current.job_id = replacement.job_id
    await session.flush()
    return AttemptReplacementResult(_execution_read(execution, current), False)
