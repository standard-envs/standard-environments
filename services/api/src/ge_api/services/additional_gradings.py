"""Add a judge to a run group: one additional grading per scored trial, each through
`retry_grading_job`, recorded once per idempotency key."""

from __future__ import annotations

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
    JUDGE_REQUIRED,
    JobSubmissionRefused,
    grading_estimate_usd,
    grading_evidence_refusal,
    may_grade,
    regrade_env,
    regrade_root_trial,
    retry_grading_job,
    run_scored,
)
from ge_api.services.launch_admission import admit_launch
from ge_api.services.launch_organization import OrganizationCache, retry_organization
from ge_api.services.regrade import RegradeEligibilityUnavailable
from ge_api.services.run_group_retries import GradingRegrade
from ge_api.services.run_groups import (
    RunGroupNotFound,
    RunGroupRefused,
    can_see_run_group,
    canonical_run_group_digest,
)
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_api.services.task_storage import TaskStorageUnreachable
from ge_cli_core.models.job_env import with_default_judge_effort
from ge_core.ports.gateway_route import GatewayRouteLifecycle
from ge_core.ports.identity import Principal
from ge_core.ports.meter import SpendRefused, enforce_ceiling

#: Skip reasons a press reports by count; refusals carry their own text.
NOT_SCORED = "not scored"
CREDENTIAL_UNUSABLE = "the judge credential is not yours or no longer exists"


@dataclass(frozen=True)
class AdditionalGradingResult:
    """What one press queued, or on a dry run would queue, for one run group."""

    group_id: UUID
    dry_run: bool
    replayed: bool
    #: Scored trials: what a press tries to queue.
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
    return canonical_run_group_digest(
        {
            "group_id": str(group_id),
            "env": dict(env),
            "judge_credential_id": str(judge_credential_id or ""),
        }
    )


def _replayed(request: RunGroupAdditionalGradingRequest) -> AdditionalGradingResult:
    """The result a repeat of an idempotency key answers with: what it queued then."""
    # Review (multi-judge PR 1): queued + refused could differ from the first press's
    # candidates only by a refusal before queuing, and the one such refusal is a cyclic
    # lineage (GRADING_LINEAGE_CYCLIC) no writer creates (owned_run_deletion, PR 844),
    # so both counts agree on every reachable request.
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
            # A retry replacing a slot takes FOR UPDATE on this row, so it waits until
            # the press commits; presses share it and never wait on each other.
            .with_for_update(read=True, of=RunGroupAttemptCurrentExecution)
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
) -> AdditionalGradingResult:
    """Queue the judge in *env* on every scored trial of the group, or on a dry run
    say how many that would be; a repeated key replays its result."""
    if "REWARDKIT_JUDGE" not in env:
        raise RunGroupRefused(JUDGE_REQUIRED)
    try:
        # Checked with its level filled, as `regrade_env` runs each grading.
        build_job_env(with_default_judge_effort(env))
    except JobEnvRefused as exc:
        raise RunGroupRefused(str(exc)) from exc
    # Lock group FOR KEY SHARE before slots: matches the FK insert, shares across
    # presses, and serializes with group-first FOR UPDATE lockers before slot locks.
    group = await session.scalar(
        sa.select(RunGroup)
        .where(RunGroup.group_id == group_id)
        .with_for_update(read=True, key_share=True)
    )
    # Anyone who can see the group adds a judge to it (principal, 2026-10-23).
    if group is None or not await can_see_run_group(session, group, principal):
        raise RunGroupNotFound(f"no run group {group_id}")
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
            # The queue's own check, so a preview never scores or prices a hidden run.
            if not await may_grade(session, root, principal, ADDITIONAL_GRADING):
                raise JobSubmissionRefused("no such trial")
            rows = regrade_env(grading.env, env)
            if not await run_scored(session, root):
                skipped[NOT_SCORED] += 1
                continue
            # The press's evidence check, so a preview never counts a run it refuses.
            source = await session.get(
                JobSubmission, grading.source_agent_job_id or trial.job_id
            )
            if refusal := grading_evidence_refusal(source, trial):
                raise JobSubmissionRefused(refusal)
        except JobSubmissionRefused as exc:
            refused[str(exc)] += 1
            continue
        candidates.append(trial)
        estimate += Decimal(
            str(
                grading_estimate_usd(
                    grading,
                    rows,
                    estimated_tokens_per_trial=regrade.estimated_tokens_per_trial,
                    blended_usd_per_million_tokens=regrade.blended_usd_per_million_tokens,
                    inherits=grading.submitted_by == principal.user_id,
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
    organization_cache: OrganizationCache = {}
    checked: dict[UUID | None, UUID | None] = {}
    if candidates:
        # As a group submit or retry does: each job may fit, but the press is the sum.
        await enforce_ceiling(
            regrade.meter, user_id=principal.user_id, estimated_usd=float(estimate)
        )
        # The balance is read once per organization the gradings are filed under.
        organizations = set()
        for trial in candidates:
            # Review finding (local review, N+1) shown invalid: the loop above loaded
            # each grading in this session, so `get_one` answers from the identity map
            # and sends no query (SQLAlchemy 2.0.52: 3 gets, then 0 SELECTs for 3 more).
            grading = await session.get_one(JobSubmission, trial.job_id)
            organizations.add(
                await retry_organization(
                    session, grading, principal.user_id, cache=organization_cache
                )
            )
        # Each grading is filed under the organization read for it, not resolved again.
        checked = {
            organization_id: await admit_launch(
                session, user_id=principal.user_id, organization_id=organization_id
            )
            for organization_id in organizations
        }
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
                    admit_version=regrade.admit_version,
                    gateway_route_lifecycle=gateway_route_lifecycle,
                    estimated_tokens_per_trial=regrade.estimated_tokens_per_trial,
                    blended_usd_per_million_tokens=(
                        regrade.blended_usd_per_million_tokens
                    ),
                    may_spend_owner_keys=regrade.may_spend_owner_keys,
                    lane_refusal=regrade.lane_refusal,
                    purpose=ADDITIONAL_GRADING,
                    organization_cache=organization_cache,
                    checked_organizations=checked,
                )
        except (
            JobSubmissionRefused,
            SpendRefused,
            RegradeEligibilityUnavailable,
            TaskStorageUnreachable,
            CredentialNotFound,
            CredentialForbidden,
        ) as exc:
            # A credential error's text is its id: count it under fixed text instead.
            credential = isinstance(exc, (CredentialNotFound, CredentialForbidden))
            reason = str(exc) or type(exc).__name__
            refused[CREDENTIAL_UNUSABLE if credential else reason] += 1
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
