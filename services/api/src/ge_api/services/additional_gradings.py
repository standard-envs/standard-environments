"""Add a judge to a run group: one additional grading per scored trial the judge has
not graded, each through `retry_grading_job`, recorded once per idempotency key."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    ADDITIONAL_GRADING,
    JobSubmission,
    RunGroup,
    RunGroupAdditionalGradingRequest,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptSlot,
    Trial,
)
from ge_api.services.credentials import CredentialForbidden, CredentialNotFound
from ge_api.services.job_env import JobEnvRefused, build_job_env
from ge_api.services.jobs import (
    ADDITIONAL_GRADING_UNSCORED,
    GRADED_BY_THIS_JUDGE,
    ImageLiveness,
    JobSubmissionRefused,
    additional_grading_of_judge,
    grading_estimate_usd,
    regrade_env,
    regrade_root_trial,
    retry_grading_job,
)
from ge_api.services.regrade import RegradeEligibilityUnavailable
from ge_api.services.run_group_retries import GradingRegrade
from ge_api.services.run_groups import (
    RunGroupNotFound,
    RunGroupRefused,
    can_read_run_group,
)
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_api.services.task_storage import TaskStorageUnreachable
from ge_core.ports.gateway_route import GatewayRouteLifecycle
from ge_core.ports.identity import Principal
from ge_core.ports.meter import SpendRefused

#: Skip reasons a press reports by count; refusals carry their own text.
NOT_SCORED = "not scored"
ALREADY_GRADED = "already graded by this judge"
OWNER_ONLY = "only the owner adds a judge to a run group"
JUDGE_REQUIRED = "name the judge to add (REWARDKIT_JUDGE)"


@dataclass(frozen=True)
class AdditionalGradingResult:
    """What one press queued, or on a dry run would queue, for one run group."""

    group_id: UUID
    dry_run: bool
    replayed: bool
    #: Scored trials this judge has not graded yet: what a press tries to queue.
    to_grade_count: int
    queued_count: int
    skipped_count: int
    refused_count: int
    job_ids: tuple[UUID, ...]
    #: Reason to trial count; a replay keeps only the counts, as the retry replay does.
    skipped_reasons: Mapping[str, int]
    refused_reasons: Mapping[str, int]
    #: The queued jobs' estimates, or on a dry run the trials to grade.
    estimated_usd: Decimal


def _request_digest(
    group_id: UUID, env: Mapping[str, str], judge_credential_id: UUID | None
) -> str:
    """sha256 of what a press asks: the group, the judge env and the credential."""
    document = json.dumps(
        {
            "group_id": str(group_id),
            "env": sorted(env.items()),
            "judge_credential_id": str(judge_credential_id or ""),
        },
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(document.encode()).hexdigest()


def _replayed(request: RunGroupAdditionalGradingRequest) -> AdditionalGradingResult:
    """The result a repeat of an idempotency key answers with: what it queued then."""
    return AdditionalGradingResult(
        group_id=request.group_id,
        dry_run=False,
        replayed=True,
        to_grade_count=request.queued_count + request.refused_count,
        queued_count=request.queued_count,
        skipped_count=request.skipped_count,
        refused_count=request.refused_count,
        job_ids=tuple(request.job_ids),
        skipped_reasons={},
        refused_reasons={},
        estimated_usd=request.estimated_usd,
    )


async def _group_trials(session: AsyncSession, group_id: UUID) -> list[Trial]:
    """The trials of the group's current slot executions, one per run."""
    return list(
        await session.scalars(
            sa.select(Trial)
            .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
            .join(
                RunGroupAttemptCurrentExecution,
                RunGroupAttemptCurrentExecution.job_id == Trial.job_id,
            )
            .join(
                RunGroupAttemptSlot,
                RunGroupAttemptSlot.slot_id == RunGroupAttemptCurrentExecution.slot_id,
            )
            .where(
                RunGroupAttemptSlot.group_id == group_id,
                JobSubmission.kind == HARBOR_RUN_KIND,
                JobSubmission.purged_at.is_(None),
            )
            .order_by(Trial.task_id, Trial.trial_id)
        )
    )


async def add_judge_to_run_group(
    session: AsyncSession,
    group_id: UUID,
    principal: Principal,
    *,
    idempotency_key: str,
    env: Mapping[str, str],
    judge_credential_id: UUID | None,
    dry_run: bool,
    regrade: GradingRegrade,
    gateway_route_lifecycle: GatewayRouteLifecycle | None = None,
    image_liveness: ImageLiveness | None = None,
) -> AdditionalGradingResult:
    """Queue the judge in *env* on every scored trial of the group it has not graded,
    or on a dry run say how many that would be; a repeated key replays its result."""
    if "REWARDKIT_JUDGE" not in env:
        raise RunGroupRefused(JUDGE_REQUIRED)
    try:
        build_job_env(env)
    except JobEnvRefused as exc:
        raise RunGroupRefused(str(exc)) from exc
    group = await session.scalar(
        sa.select(RunGroup).where(RunGroup.group_id == group_id)
    )
    if group is None or not can_read_run_group(group, principal):
        raise RunGroupNotFound(f"no run group {group_id}")
    if group.submitted_by != principal.user_id:
        raise RunGroupRefused(OWNER_ONLY)
    digest = _request_digest(group_id, env, judge_credential_id)
    if not dry_run:
        scope = json.dumps(
            ["run-group-additional-grading", principal.user_id, idempotency_key],
            separators=(",", ":"),
        )
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
            {"scope": scope},
        )
        existing = await session.scalar(
            sa.select(RunGroupAdditionalGradingRequest).where(
                RunGroupAdditionalGradingRequest.submitted_by == principal.user_id,
                RunGroupAdditionalGradingRequest.idempotency_key == idempotency_key,
            )
        )
        if existing is not None:
            if existing.request_digest != digest:
                raise RunGroupRefused("idempotency key belongs to another request")
            return _replayed(existing)
    skipped: Counter[str] = Counter()
    refused: Counter[str] = Counter()
    candidates: list[Trial] = []
    estimate = Decimal(0)
    roots: set[UUID] = set()
    for trial in await _group_trials(session, group_id):
        grading = await session.get(JobSubmission, trial.job_id)
        assert grading is not None
        try:
            root = await regrade_root_trial(session, trial)
            if root.trial_id in roots:
                continue
            roots.add(root.trial_id)
            root_job = (
                await session.get(JobSubmission, root.job_id) if root.job_id else None
            )
            rows = regrade_env(grading.env, env)
            if await additional_grading_of_judge(session, root, root_job, rows):
                skipped[ALREADY_GRADED] += 1
                continue
        except JobSubmissionRefused as exc:
            reason = str(exc)
            if reason == GRADED_BY_THIS_JUDGE:
                skipped[ALREADY_GRADED] += 1
            elif reason == ADDITIONAL_GRADING_UNSCORED:
                skipped[NOT_SCORED] += 1
            else:
                refused[reason] += 1
            continue
        candidates.append(trial)
        estimate += Decimal(
            str(
                grading_estimate_usd(
                    grading,
                    rows,
                    estimated_tokens_per_trial=regrade.estimated_tokens_per_trial,
                    blended_usd_per_million_tokens=regrade.blended_usd_per_million_tokens,
                )
            )
        )
    if dry_run:
        return AdditionalGradingResult(
            group_id=group_id,
            dry_run=True,
            replayed=False,
            to_grade_count=len(candidates),
            queued_count=0,
            skipped_count=sum(skipped.values()),
            refused_count=sum(refused.values()),
            job_ids=(),
            skipped_reasons=dict(skipped),
            refused_reasons=dict(refused),
            estimated_usd=estimate,
        )
    queued: list[JobSubmission] = []
    for trial in candidates:
        try:
            async with session.begin_nested():
                job = await retry_grading_job(
                    session,
                    trial.trial_id,
                    meter=regrade.meter,
                    principal=principal,
                    storage=regrade.storage,
                    judge_credential_id=judge_credential_id,
                    env=env,
                    # The version the slot ran: another judge grades the same task.
                    task_id=trial.task_id,
                    gateway_route_lifecycle=gateway_route_lifecycle,
                    image_liveness=image_liveness,
                    estimated_tokens_per_trial=regrade.estimated_tokens_per_trial,
                    blended_usd_per_million_tokens=(
                        regrade.blended_usd_per_million_tokens
                    ),
                    may_spend_platform=regrade.may_spend_platform,
                    lane_refusal=regrade.lane_refusal,
                    purpose=ADDITIONAL_GRADING,
                )
        except (
            JobSubmissionRefused,
            SpendRefused,
            RegradeEligibilityUnavailable,
            TaskStorageUnreachable,
            CredentialNotFound,
            CredentialForbidden,
        ) as exc:
            refused[str(exc) or type(exc).__name__] += 1
            continue
        queued.append(job)
    total = sum((Decimal(str(job.estimated_usd or 0)) for job in queued), Decimal(0))
    request = RunGroupAdditionalGradingRequest(
        group_id=group_id,
        submitted_by=principal.user_id,
        idempotency_key=idempotency_key,
        request_digest=digest,
        queued_count=len(queued),
        skipped_count=sum(skipped.values()),
        refused_count=sum(refused.values()),
        job_ids=[job.job_id for job in queued],
        estimated_usd=total,
    )
    session.add(request)
    await session.flush()
    return AdditionalGradingResult(
        group_id=group_id,
        dry_run=False,
        replayed=False,
        to_grade_count=len(candidates),
        queued_count=len(queued),
        skipped_count=sum(skipped.values()),
        refused_count=sum(refused.values()),
        job_ids=tuple(job.job_id for job in queued),
        skipped_reasons=dict(skipped),
        refused_reasons=dict(refused),
        estimated_usd=total,
    )
