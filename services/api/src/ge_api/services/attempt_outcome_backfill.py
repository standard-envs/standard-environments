"""Recover legacy attempt classifications from stored results and retained evidence."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    Job,
    JobSubmission,
    Trial,
    TrialCriterionResult,
    TrialReward,
)
from ge_api.services.cli_evidence_policy import protected_projection
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_api.services.trial_artifacts import (
    Resolve,
    ResolvedTrialArtifacts,
    read_retained_reward_details,
    resolve_trial_artifacts,
)
from ge_api.services.trial_policy import completed_graded_run, timeout_grade_evidence
from ge_core.harbor.attempt_outcome import (
    AGENT_TIMEOUT,
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    NO_ANSWER,
    SCORE_REASON_KEY,
    TIMEOUT_ZERO_KEY,
    classify_agent_phase,
    classify_score_reason,
    classify_step_failures,
    graded_agent_timeout,
    scored_agent_timeout,
    ungraded_agent_timeout,
)
from ge_core.harbor.batch_evidence import inspect_batch_runs
from ge_core.harbor.evidence import inspect_completed_runs
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

#: The ingest authorities whose retained evidence a backfill may read.
ATTESTED_AUTHORITIES = frozenset({"host_attested", "batch_attested"})

GATEWAY_USAGE_KEY = "_ge_gateway_usage"


@dataclass(frozen=True, slots=True)
class AttemptOutcomeBackfillReport:
    """What one attempt-outcome backfill pass found and changed."""

    graded_timeout_trial_ids: list[UUID] = field(default_factory=list)
    repaired_job_ids: list[UUID] = field(default_factory=list)
    considered: int = 0
    reclassified: int = 0
    rewards_errored: int = 0
    score_reasons_backfilled: int = 0
    no_answer_trial_ids: list[UUID] = field(default_factory=list)
    reclassified_trial_ids: list[UUID] = field(default_factory=list)
    last_trial_id: UUID | None = None
    page_exhausted: bool = True


def _gateway_requests(payload: dict) -> int | None:
    """Requests a model answered; a refused request is not evidence of a call."""
    usage = payload.get(GATEWAY_USAGE_KEY)
    if not isinstance(usage, dict):
        return None
    requests = usage.get("requests")
    failed = usage.get("failed_requests", 0)
    if not isinstance(requests, int):
        return None
    return max(requests - (failed if isinstance(failed, int) else 0), 0)


async def backfill_attempt_outcomes(
    session: AsyncSession,
    *,
    limit: int | None = None,
    job_id: UUID | None = None,
    dry_run: bool = False,
    after: UUID | None = None,
    include_score_reasons: bool = False,
    include_graded_timeouts: bool = False,
    resolve: Resolve | None = None,
) -> AttemptOutcomeBackfillReport:
    """Classify stored trials that predate the attempt outcome (review I11); *resolve*
    reads retained evidence, default this host's trees only."""
    if resolve is None:

        async def resolve(trial_id: UUID) -> ResolvedTrialArtifacts | None:
            """A trial's retained tree on this host; no object store is wired."""
            return await resolve_trial_artifacts(
                session,
                Principal(user_id="attempt-outcome-backfill", role=Role.ADMIN),
                trial_id,
            )

    query = (
        sa.select(Trial.trial_id)
        .where(~Trial.harbor_payload.has_key(ATTEMPT_OUTCOME_KEY))
        .order_by(Trial.trial_id)
    )
    if job_id is not None:
        query = query.where(Trial.job_id == job_id)
    if after is not None:
        query = query.where(Trial.trial_id > after)
    if limit is not None:
        query = query.limit(limit)
    trial_ids = list(await session.scalars(query))
    timeout_trials, repaired_jobs = (
        await _backfill_graded_timeouts(
            session,
            trial_ids=trial_ids,
            dry_run=dry_run,
        )
        if include_graded_timeouts
        else ([], [])
    )
    trials = list(
        await session.scalars(
            sa.select(Trial)
            .where(
                Trial.trial_id == sa.any_(sa.literal(trial_ids, sa.ARRAY(sa.Uuid))),
                ~Trial.harbor_payload.has_key(ATTEMPT_OUTCOME_KEY),
            )
            .order_by(Trial.trial_id)
        )
    )
    reclassified: list[UUID] = []
    rewards_errored = 0
    no_answers: list[UUID] = []
    for trial in trials:
        payload = dict(trial.harbor_payload or {})
        # The timeout repair above never promotes a step-failed trial: its
        # `_finished_agent_timeout` rejects any step exception but a timeout.
        failure = classify_step_failures(payload) or classify_agent_phase(
            payload, gateway_requests=_gateway_requests(payload)
        )
        if failure is None:
            dimensions = (
                await _retained_no_answer(session, trial, resolve)
                if include_score_reasons
                else None
            )
            if dimensions is not None:
                reward_clause = _stored_no_answer_clause(trial.trial_id, dimensions)
                if dry_run:
                    if not await session.scalar(sa.select(reward_clause)):
                        continue
                else:
                    updated = await session.scalar(
                        sa.update(Trial)
                        .where(
                            Trial.trial_id == trial.trial_id,
                            Trial.harbor_payload == payload,
                            reward_clause,
                        )
                        .values(
                            harbor_payload=Trial.harbor_payload.op("||")(
                                {SCORE_REASON_KEY: NO_ANSWER}
                            )
                        )
                        .returning(Trial.trial_id)
                        .execution_options(synchronize_session=False)
                    )
                    if updated is None:
                        continue
                    await session.refresh(trial, ["harbor_payload"])
                no_answers.append(trial.trial_id)
            continue
        reclassified.append(trial.trial_id)
        if dry_run:
            continue
        payload[ATTEMPT_OUTCOME_KEY] = "failed"
        payload[ATTEMPT_FAILURE_KEY] = failure.projection()
        trial.harbor_payload = payload
        result = await session.execute(
            sa.update(TrialReward)
            .where(
                TrialReward.trial_id == trial.trial_id,
                TrialReward.status == RewardStatus.SCORED.value,
            )
            .values(
                value=None,
                status=RewardStatus.ERRORED.value,
                error=failure.code,
                kind="agent_failed",
            )
        )
        rewards_errored += int(getattr(result, "rowcount", 0) or 0)
        # A failed attempt has no scored criteria; clear stale rows so /trials
        # never renders pass/fail rows for it, matching the live ingest path.
        await session.execute(
            sa.delete(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial.trial_id
            )
        )
    if not dry_run:
        await session.flush()
    return AttemptOutcomeBackfillReport(
        graded_timeout_trial_ids=timeout_trials,
        repaired_job_ids=repaired_jobs,
        considered=len(trials),
        reclassified=len(reclassified),
        rewards_errored=rewards_errored,
        score_reasons_backfilled=len(no_answers),
        no_answer_trial_ids=no_answers,
        reclassified_trial_ids=reclassified,
        last_trial_id=trials[-1].trial_id if trials else None,
        page_exhausted=limit is None or len(trials) < limit,
    )


def _stored_no_answer_clause(
    trial_id: UUID, dimensions: set[str]
) -> sa.ColumnElement[bool]:
    """Require matching zeros; the root reward may aggregate named details."""
    rewards = sa.select(TrialReward.trial_id).where(TrialReward.trial_id == trial_id)
    valid = sa.and_(
        TrialReward.status == RewardStatus.SCORED.value,
        TrialReward.value == 0,
        TrialReward.dimension.in_(sorted(dimensions | {"reward"})),
    )
    criteria = sa.select(TrialCriterionResult.trial_id).where(
        TrialCriterionResult.trial_id == trial_id
    )
    return sa.and_(
        sa.exists(rewards),
        ~sa.exists(rewards.where(valid.is_not(True))),
        ~sa.exists(criteria),
    )


def retained_evidence_validator(
    trial: Trial,
    job: Job,
    resolved: ResolvedTrialArtifacts,
    *,
    regrade: bool = False,
) -> Callable[[], bool]:
    """Re-attest a retained tree under its ingest authority (blocking): a stored tree
    rests on the digest ingest recorded, so a host or batch attestation holds there,
    and a scored *regrade* reads as attested: only its agent phase ran elsewhere."""
    job_id, harbor_job_id, trial_id = trial.job_id, job.harbor_job_id, trial.trial_id
    authority = (trial.harbor_payload or {}).get("_ge_evidence_authority")
    if resolved.tree is not None:
        # Not bound to `Trial.artifacts_digest` (#654 review, declined): the principal's
        # rule is that a finished run with results is valid, attested or not, and
        # legacy rows carry no digest. The tree is read by the digest its row names,
        # and protected projections are excluded by the caller.
        # Review (Codex, PR 1299): `regrade` is a scored regrade, and each row stamped
        # before its own reason existed is a succeeded job's (241 of 241, 2026-10-30;
        # the 69 failed ones are unscored). The score from this tree already counts, so
        # its criteria claim no more than the row does.
        stored_attests = regrade or authority in ATTESTED_AUTHORITIES
        return lambda: stored_attests

    def revalidate() -> bool:
        """Re-run the recorded authority's inspection on this host's tree."""
        output = Path(resolved.trial_dir.parent)
        if regrade or authority == "batch_attested":
            evidence = inspect_batch_runs(
                output, expected_platform_job_id=job_id, trial_ids=(trial_id,)
            )[trial_id]
        else:
            evidence = inspect_completed_runs(
                output,
                expected_platform_job_id=job_id,
                expected_harbor_job_id=harbor_job_id,
                trial_ids=(trial_id,),
            )[trial_id]
        return evidence.sidecars_allowed and evidence.authority == authority

    return revalidate


async def _retained_no_answer(
    session: AsyncSession, trial: Trial, resolve: Resolve
) -> set[str] | None:
    """Classify unlabelled legacy rows only from retained attested verifier
    evidence, read from this host's tree or the stored one its digest names."""
    payload = trial.harbor_payload or {}
    if (
        payload.get(SCORE_REASON_KEY) is not None
        or scored_agent_timeout(payload)
        or payload.get("_ge_evidence_authority") not in ATTESTED_AUTHORITIES
    ):
        return None
    submission = await session.get(JobSubmission, trial.job_id)
    if submission is not None and protected_projection(submission.harbor_job_config):
        return None  # its stored tree is the private original: no public score reason
    resolved = await resolve(trial.trial_id)
    if resolved is None:
        return None
    try:
        job = await session.get(Job, trial.job_id)
        if job is None:
            return None
        details = await asyncio.to_thread(
            read_retained_reward_details,
            resolved,
            validate=retained_evidence_validator(trial, job, resolved),
        )
    finally:
        await resolved.aclose()
    return (
        set(details)
        if details and classify_score_reason(details) == NO_ANSWER
        else None
    )


async def _backfill_graded_timeouts(
    session: AsyncSession,
    *,
    trial_ids: list[UUID],
    dry_run: bool,
) -> tuple[list[UUID], list[UUID]]:
    """Clear historical timeout errors when persisted primary grading succeeded, and
    score 0 a timeout the verifier left with no reward at all."""
    query = (
        sa.select(Trial)
        .where(
            Trial.trial_id == sa.any_(sa.literal(trial_ids, sa.ARRAY(sa.Uuid))),
            sa.or_(
                Trial.exception_type == AGENT_TIMEOUT,
                Trial.exception_type.is_(None),
            ),
            ~Trial.harbor_payload.has_key(ATTEMPT_OUTCOME_KEY),
        )
        .order_by(Trial.trial_id)
    )
    repaired: list[UUID] = []
    jobs: list[UUID] = []
    job_ids: set[UUID] = set()
    async with session.begin_nested() as transaction:
        submissions = {
            submission.job_id: submission
            for submission in await session.scalars(
                sa.select(JobSubmission)
                .where(
                    JobSubmission.job_id.in_(
                        sa.select(Trial.job_id).where(
                            Trial.trial_id
                            == sa.any_(sa.literal(trial_ids, sa.ARRAY(sa.Uuid)))
                        )
                    )
                )
                .order_by(JobSubmission.job_id)
                .execution_options(populate_existing=True)
                .with_for_update(key_share=True, of=JobSubmission)
            )
        }
        # Recheck job associations after locking submissions; moved trials wait
        # for a later repair rather than acquiring another job lock behind trials.
        trials = list(
            await session.scalars(
                query.where(
                    sa.or_(Trial.job_id.is_(None), Trial.job_id.in_(submissions))
                )
                .execution_options(populate_existing=True)
                .with_for_update(key_share=True)
            )
        )
        for trial in trials:
            payload = dict(trial.harbor_payload or {})
            # Ingestion's mark is trusted; a fresh 0 needs a null result (ingestion
            # failed a NOT SCORED one). Review: a stored failed attempt isn't re-read.
            zero = payload.get(TIMEOUT_ZERO_KEY) is True or (
                payload.get("verifier_result") is None
                and ungraded_agent_timeout(payload)
            )
            if (
                trial.finished_at is None
                or payload.get(ATTEMPT_OUTCOME_KEY) == "failed"
                or not timeout_grade_evidence(payload.get("_ge_evidence_authority"))
                or not (zero or graded_agent_timeout(payload))
                or classify_agent_phase(
                    payload,
                    gateway_requests=_gateway_requests(payload),
                    gateway_requests_scope="job",
                    graded_timeout=True,
                )
                is not None
            ):
                continue
            rewards = list(
                await session.scalars(
                    sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
                )
            )
            if zero and not rewards:
                # As ingestion now records it: a scored 0 beside Harbor's raw timeout.
                session.add(
                    TrialReward(
                        trial_id=trial.trial_id,
                        dimension=PREFERRED_REWARD_DIMENSION,
                        value=0.0,
                        status=RewardStatus.SCORED,
                    )
                )
                payload[TIMEOUT_ZERO_KEY] = True
                trial.harbor_payload = payload
            elif (
                not rewards
                or any(
                    row.status != RewardStatus.SCORED or row.value is None
                    for row in rewards
                )
                or not any(
                    row.dimension == PREFERRED_REWARD_DIMENSION for row in rewards
                )
            ):
                continue
            if trial.exception_type == AGENT_TIMEOUT:
                trial.exception_type = None
                payload.pop(SCORE_REASON_KEY, None)
                trial.harbor_payload = payload
                repaired.append(trial.trial_id)
            if trial.job_id is not None:
                job_ids.add(trial.job_id)
        await session.flush()
        for identifier in sorted(job_ids):
            submission = submissions.get(identifier)
            if (
                submission is None
                or submission.kind != "harbor_run"
                or submission.status != RunStatus.FAILED
                # Review: a stored error names a runner failure, so it is kept; a job
                # that failed only on a timeout 0 stores none.
                or submission.last_error
                or submission.terminal_error
            ):
                continue
            complete = await session.scalar(
                sa.select(JobSubmission.job_id).where(
                    JobSubmission.job_id == identifier,
                    completed_graded_run(status=RunStatus.FAILED, every_trial=True),
                )
            )
            if complete is None:
                continue
            # Job.n_* stays Harbor JobStats verbatim (D11), including its timeout
            # exception history. Effective grade completion comes from trials;
            # rewriting these counters would disagree with live ingest/replay.
            submission.status = RunStatus.SUCCEEDED
            submission.terminal_status = RunStatus.SUCCEEDED
            submission.failure_stage = None
            submission.failure_reason = None
            submission.failure_retryable = None
            jobs.append(identifier)
        await session.flush()
        if dry_run:
            await transaction.rollback()
    return repaired, jobs
