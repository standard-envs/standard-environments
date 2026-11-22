"""Recover legacy attempt classifications from stored results and retained evidence."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import (
    AsyncIterator,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from functools import partial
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
from ge_api.services.job_demotion import (
    demote_failed_jobs,
    jobs_with_every_attempt_failed,
)
from ge_api.services.regrade import (
    has_provenance_decision,
    proven_source_identity,
    recorded_source_failures,
)
from ge_api.services.replacement_recheck import ask_recheck
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_api.services.trial_artifacts import (
    Resolve,
    ResolvedTrialArtifacts,
    read_retained_reward_details,
    resolve_trial_artifacts,
)
from ge_api.services.trial_policy import completed_graded_run, timeout_grade_evidence
from ge_core.harbor.attempt_outcome import (
    AGENT_ENVIRONMENT_ERROR,
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    GRADED_AGENT_ERROR_TYPES,
    NO_ANSWER,
    REFUSAL,
    SCORE_REASON_KEY,
    TIMEOUT_ZERO_KEY,
    AttemptFailure,
    classify_agent_phase,
    classify_grader_attestation,
    classify_score_reason,
    classify_step_failures,
    graded_agent_error,
    recorded_agent_failure,
    refusal_scored_zero,
    scored_agent_error,
    ungraded_agent_error,
)
from ge_core.harbor.batch_evidence import inspect_batch_runs
from ge_core.harbor.evidence import inspect_completed_runs
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus
from ge_core.scrubber import scrub as shape_scrub

#: The ingest authorities whose retained evidence a backfill may read.
ATTESTED_AUTHORITIES = frozenset({"host_attested", "batch_attested"})

GATEWAY_USAGE_KEY = "_ge_gateway_usage"


@dataclass(frozen=True, slots=True)
class AttemptOutcomeBackfillReport:
    """What one attempt-outcome backfill pass found and changed."""

    graded_agent_error_trial_ids: list[UUID] = field(default_factory=list)
    rescored_agent_exit_trial_ids: list[UUID] = field(default_factory=list)
    repaired_job_ids: list[UUID] = field(default_factory=list)
    considered: int = 0
    reclassified: int = 0
    rewards_errored: int = 0
    score_reasons_backfilled: int = 0
    no_answer_trial_ids: list[UUID] = field(default_factory=list)
    refusal_trial_ids: list[UUID] = field(default_factory=list)
    reclassified_trial_ids: list[UUID] = field(default_factory=list)
    replacement_trial_ids: list[UUID] = field(default_factory=list)
    #: Each job a failed trial or replacement belongs to, for `demote_failed_jobs`.
    failed_job_ids: list[UUID] = field(default_factory=list)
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
    include_stored_failures: bool = False,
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
                secrets=None,
            )

    unstamped = ~Trial.harbor_payload.has_key(ATTEMPT_OUTCOME_KEY)
    selected = unstamped
    if include_stored_failures:
        # An agent failure an earlier pass stored without failing its replacements.
        stored = Trial.harbor_payload[ATTEMPT_FAILURE_KEY]["phase"].astext == "agent"
        selected = sa.or_(unstamped, stored)
    query = (
        sa.select(Trial.trial_id, unstamped).where(selected).order_by(Trial.trial_id)
    )
    if job_id is not None:
        query = query.where(Trial.job_id == job_id)
    if after is not None:
        query = query.where(Trial.trial_id > after)
    if limit is not None:
        query = query.limit(limit)
    page = list(await session.execute(query))
    trial_ids = [trial_id for trial_id, fresh in page if fresh]
    # Already stamped: only their replacements are walked, and they skip both
    # classification and the graded-timeout pass.
    rewalked = [trial_id for trial_id, fresh in page if not fresh]
    timeout_trials, repaired_jobs = (
        await _backfill_graded_agent_errors(
            session,
            trial_ids=trial_ids,
            dry_run=dry_run,
        )
        if include_graded_timeouts
        else ([], [])
    )
    # Review (dry run, a job holding both kinds): a job runs one lane, so a stored
    # graded exception (one machine) and a failed split exit never share one; 0 jobs
    # held both on 2026-11-02, so each pass previews its own jobs exactly.
    rescored, rescored_jobs = (
        await _rescore_failed_graded_agent_errors(
            session, job_id=job_id, dry_run=dry_run
        )
        if include_graded_timeouts
        else ([], [])
    )
    repaired_jobs = [*repaired_jobs, *rescored_jobs]
    # A trial the rescore pass gives its grade back to no longer fails its retries.
    given_back = set(rescored)
    rewalked = [trial_id for trial_id in rewalked if trial_id not in given_back]
    rewalking = set(rewalked)
    trials = list(
        await session.scalars(
            sa.select(Trial)
            .where(
                sa.or_(
                    sa.and_(
                        Trial.trial_id
                        == sa.any_(sa.literal(trial_ids, sa.ARRAY(sa.Uuid))),
                        unstamped,
                    ),
                    Trial.trial_id == sa.any_(sa.literal(rewalked, sa.ARRAY(sa.Uuid))),
                )
            )
            .order_by(Trial.trial_id)
        )
    )
    reclassified: list[UUID] = []
    rewards_errored = 0
    no_answers: list[UUID] = []
    refusals: list[UUID] = []
    replaced: list[UUID] = []
    failed_jobs: set[UUID] = set()
    # The trials a dry run would fail, with the failure each would store, shared rather
    # than copied per failure.
    failed: dict[UUID, AttemptFailure] = {}
    for trial in trials:
        stored_failure = recorded_agent_failure(trial.harbor_payload or {})
        if trial.trial_id in rewalking:
            if stored_failure is None:
                continue
            if dry_run:
                replaced.extend(
                    await _replacements_failed_with(
                        session,
                        trial,
                        stored_failure,
                        stamped=failed,
                        cleared=given_back,
                    )
                )
            else:
                rewards_errored += await _fail_replacements(
                    session, trial, stored_failure, replaced=replaced, jobs=failed_jobs
                )
            continue
        if ATTEMPT_OUTCOME_KEY in (trial.harbor_payload or {}) or (
            trial.trial_id in failed
        ):
            continue  # failed with its source earlier in this page, as ingest stores it
        payload = dict(trial.harbor_payload or {})
        # The timeout repair above never promotes a step-failed trial: its
        # `_finished_graded_agent_error` rejects a step exception Harbor does not count.
        failure = classify_step_failures(payload) or classify_agent_phase(
            payload, gateway_requests=_gateway_requests(payload)
        )
        if failure is None:
            if not include_score_reasons:
                continue
            if _stored_refusal_zero(payload):
                clause = _stored_refusal_clause(trial.trial_id)
                if await _stamp_score_reason(
                    session, trial, payload, clause, REFUSAL, dry_run=dry_run
                ):
                    refusals.append(trial.trial_id)
                continue
            dimensions = await _retained_no_answer(session, trial, resolve)
            if dimensions is not None:
                clause = _stored_no_answer_clause(trial.trial_id, dimensions)
                if await _stamp_score_reason(
                    session, trial, payload, clause, NO_ANSWER, dry_run=dry_run
                ):
                    no_answers.append(trial.trial_id)
            continue
        reclassified.append(trial.trial_id)
        if dry_run:
            replaced.extend(
                await _replacements_failed_with(
                    session, trial, failure, stamped=failed, cleared=given_back
                )
            )
            continue
        rewards_errored += await fail_stored_attempt(
            session, trial, failure, replaced=replaced, jobs=failed_jobs
        )
    if not dry_run:
        await session.flush()
    return AttemptOutcomeBackfillReport(
        graded_agent_error_trial_ids=timeout_trials,
        rescored_agent_exit_trial_ids=rescored,
        repaired_job_ids=repaired_jobs,
        considered=len(trials),
        reclassified=len(reclassified),
        rewards_errored=rewards_errored,
        score_reasons_backfilled=len(no_answers) + len(refusals),
        no_answer_trial_ids=no_answers,
        refusal_trial_ids=refusals,
        reclassified_trial_ids=reclassified,
        replacement_trial_ids=replaced,
        # Review (PR 2626, dry run omits demotions), shown invalid: which jobs fail
        # depends on every trial the apply run fails, so a preview would restate the
        # rule; the apply run names each job in its `demoted_job:` lines.
        failed_job_ids=sorted(failed_jobs),
        # The selected page, since a rescored trial is dropped from `trials`.
        last_trial_id=page[-1][0] if page else None,
        page_exhausted=limit is None or len(page) < limit,
    )


async def fail_stored_attempt(
    session: AsyncSession,
    trial: Trial,
    failure: AttemptFailure,
    *,
    replaced: list[UUID] | None = None,
    jobs: set[UUID] | None = None,
) -> int:
    """Mark a stored trial failed as live ingest does, return how many scored rewards
    it errored, and add each replacement it failed, and every job hit, to the lists."""
    rewritten = await _fail_one_attempt(session, trial, failure)
    # A replacement scored after the walk's search but before this commit is missed.
    # Review finding shown invalid: skipping trials with no replacement drops that very
    # case; the search runs after the commit, off the write path, with no measured cost.
    ask_recheck(session, partial(recheck_replacements, trial_id=trial.trial_id))
    return rewritten + await _fail_replacements(
        session, trial, failure, replaced=replaced, jobs=jobs
    )


async def recheck_replacements(session: AsyncSession, *, trial_id: UUID) -> None:
    """Fail each replacement scored since *trial_id*'s stored agent failure committed,
    and ask again after a pass that failed one (#2534)."""
    trial = await session.get(Trial, trial_id)
    failure = (
        recorded_agent_failure(trial.harbor_payload or {})
        if trial is not None
        else None
    )
    if trial is None or failure is None:
        return
    replaced: list[UUID] = []
    jobs: set[UUID] = set()
    await _fail_replacements(session, trial, failure, replaced=replaced, jobs=jobs)
    if replaced:
        ask_recheck(session, partial(recheck_replacements, trial_id=trial_id))
        ask_demotion(session, jobs)


def ask_demotion(session: AsyncSession, job_ids: Iterable[UUID]) -> None:
    """Ask for *job_ids*' demotion once this session's commit succeeds."""
    if ids := sorted(set(job_ids)):
        ask_recheck(session, partial(_demote_jobs, job_ids=ids))


async def _demote_jobs(session: AsyncSession, *, job_ids: list[UUID]) -> None:
    """Fail each of *job_ids* whose every attempt now failed."""
    await demote_failed_jobs(session, job_ids)


async def _fail_replacements(
    session: AsyncSession,
    trial: Trial,
    failure: AttemptFailure,
    *,
    replaced: list[UUID] | None = None,
    jobs: set[UUID] | None = None,
) -> int:
    """Fail each replacement *failure* passes to; list it in *replaced*, its job and
    *trial*'s in *jobs*; return the rewards errored."""
    if jobs is not None and trial.job_id is not None:
        jobs.add(trial.job_id)
    rewritten = 0
    async for replacement, inherited in _walk_replacements(session, trial, failure):
        if replaced is not None:
            replaced.append(replacement.trial_id)
        if jobs is not None and replacement.job_id is not None:
            jobs.add(replacement.job_id)
        rewritten += await _fail_one_attempt(session, replacement, inherited)
    return rewritten


async def _fail_one_attempt(
    session: AsyncSession, trial: Trial, failure: AttemptFailure
) -> int:
    """Mark *trial* failed and error its scored rewards, returning how many it errored;
    its replacements are left to `fail_stored_attempt`."""
    # Ingest scrubs a failure message before storing it; a backfill reads raw files.
    if failure.message:
        failure = failure._replace(message=shape_scrub(failure.message))
    trial.harbor_payload = {
        **(trial.harbor_payload or {}),
        ATTEMPT_OUTCOME_KEY: "failed",
        ATTEMPT_FAILURE_KEY: failure.projection(),
    }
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
    # A failed attempt has no scored criteria; clear stale rows so /trials
    # never renders pass/fail rows for it, matching the live ingest path.
    await session.execute(
        sa.delete(TrialCriterionResult).where(
            TrialCriterionResult.trial_id == trial.trial_id
        )
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def _replacements_failed_with(
    session: AsyncSession,
    trial: Trial,
    failure: AttemptFailure,
    *,
    stamped: dict[UUID, AttemptFailure],
    cleared: Collection[UUID] = (),
) -> list[UUID]:
    """The replacements apply would fail with *trial*, read without writing; *stamped*
    maps this run's failures and gains these, *cleared* lists the rescored trials."""
    stamped[trial.trial_id] = failure
    found = []
    async for replacement, inherited in _walk_replacements(
        session, trial, failure, stamped=stamped, cleared=cleared
    ):
        stamped[replacement.trial_id] = inherited
        found.append(replacement.trial_id)
    return found


async def _walk_replacements(
    session: AsyncSession,
    trial: Trial,
    failure: AttemptFailure,
    *,
    stamped: Mapping[UUID, AttemptFailure] | None = None,
    cleared: Collection[UUID] = (),
) -> AsyncIterator[tuple[Trial, AttemptFailure]]:
    """Yield each replacement graded from *trial*, down any chain, that agent *failure*
    fails, with the failure ingest stores; a dry run passes *stamped* and *cleared*."""
    # Only a stored agent failure fails the replacements, as ingest reads it back.
    inherited = recorded_agent_failure({ATTEMPT_FAILURE_KEY: failure.projection()})
    if inherited is None:
        return
    seen = {trial.trial_id}
    names = _source_names(trial)
    # A worklist, since a retry chain has no depth limit (#2524).
    pending = [(trial, inherited)]
    while pending:
        source, carried = pending.pop()
        for replacement, scored, decided, agent in await _graded_replacements(
            session, source
        ):
            if replacement.trial_id in seen:
                continue
            seen.add(replacement.trial_id)
            payload = replacement.harbor_payload or {}
            if stamped is not None and replacement.trial_id in stamped:
                # As apply would have left it: failed, with its rewards errored.
                failed = stamped[replacement.trial_id].projection()
                payload = {ATTEMPT_OUTCOME_KEY: "failed", ATTEMPT_FAILURE_KEY: failed}
                scored = False
            # Review (#2563, stamping a retry with no rewards): only ingest inserts a
            # Trial row (`results.py`), so no trial stamped here is still running, and
            # ingest of a retry of a failed agent stores that failure whatever its
            # rewards.
            rewritable = scored or ATTEMPT_OUTCOME_KEY not in payload
            passed: AttemptFailure | None = carried
            if decided:
                # Ingest reads a retry whose provenance verified an agent through that
                # agent's trial (`recorded_source_failures`), not the trial it retried.
                if agent is None:
                    passed = None
                elif agent[0] == trial.job_id and str(agent[1]) in names:
                    passed = inherited
                elif rewritable:
                    # A walk started below that agent (a rewalk scoped to a later job)
                    # passes the failure stored on the agent, as ingest reads it.
                    # Review note: a dry run need not read *stamped* here. A retry that
                    # verified an agent this run fails is that agent's replacement, so
                    # the agent's own walk stamps it first; a test covers it
                    # (`..._fails_its_verified_retry_before_a_rewalk`).
                    recorded = await recorded_source_failures(
                        session, [agent], cleared=cleared
                    )
                    passed = recorded.get(agent)
            if passed is not None and rewritable:
                pending.append((replacement, passed))
                yield replacement, passed
            else:
                # One already failed keeps its failure, and ingest of its own retries
                # reads that stored agent failure before the root's (#2563).
                pending.append(
                    (replacement, recorded_agent_failure(payload) or carried)
                )


def _source_names(trial: Trial) -> set[str]:
    """The trial ids a provenance record may name for *trial*: its own, and the source
    trial a Batch grader trial links (`recorded_source_failures`)."""
    names = {str(trial.trial_id)}
    config = (trial.harbor_payload or {}).get("config")
    linked = config.get("source_trial") if isinstance(config, Mapping) else None
    if isinstance(linked, Mapping) and isinstance(linked.get("trial_id"), str):
        names.add(linked["trial_id"])
    return names


async def _graded_replacements(
    session: AsyncSession, trial: Trial
) -> list[tuple[Trial, bool, bool, tuple[UUID, UUID] | None]]:
    """The replacements graded from *trial*'s agent, whether each holds a score, whether
    its job has a provenance decision, and the agent trial that decision verified."""
    names = _source_names(trial)
    named = JobSubmission.source_agent_provenance["trial_id"].astext
    sourced: list[sa.ColumnElement[bool]] = []
    # A jobless trial is no job's source; `== None` would match every ordinary job.
    if trial.job_id is not None:
        # Like ingest, fail a replacement naming no trial only if its source ran one.
        ran = await session.scalar(
            sa.select(sa.func.count()).where(Trial.job_id == trial.job_id)
        )
        unnamed = [named.is_(None)] if ran == 1 else []
        # Ingest reads the source job for a source-only job, for a retry written over
        # the trial it retried (its own root), and for the trial a verified one names.
        rootless = sa.or_(
            JobSubmission.retry_of_trial_id.is_(None),
            JobSubmission.retry_of_trial_id == Trial.trial_id,
        )
        verified = (
            JobSubmission.source_agent_provenance["outcome"].astext == "succeeded"
        )
        sourced.append(
            sa.and_(
                JobSubmission.source_agent_job_id == trial.job_id,
                sa.or_(
                    sa.and_(rootless, sa.or_(named.in_(names), *unnamed)),
                    sa.and_(verified, named.in_(names)),
                ),
            )
        )
    scored = sa.exists().where(
        TrialReward.trial_id == Trial.trial_id,
        TrialReward.status == RewardStatus.SCORED.value,
    )
    replacements = await session.execute(
        sa.select(
            Trial,
            scored,
            JobSubmission.source_agent_job_id,
            JobSubmission.source_agent_provenance,
        )
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .where(sa.or_(JobSubmission.retry_of_trial_id == trial.trial_id, *sourced))
    )
    return [
        (
            replacement,
            bool(holds),
            has_provenance_decision(provenance),
            proven_source_identity(source_job, provenance),
        )
        for replacement, holds, source_job, provenance in replacements
    ]


async def _stamp_score_reason(
    session: AsyncSession,
    trial: Trial,
    payload: dict,
    clause: sa.ColumnElement[bool],
    reason: str,
    *,
    dry_run: bool,
) -> bool:
    """Stamp *reason* while the payload is unchanged and *clause* holds; a dry run
    only checks the clause."""
    if dry_run:
        return bool(await session.scalar(sa.select(clause)))
    updated = await session.scalar(
        sa.update(Trial)
        .where(
            Trial.trial_id == trial.trial_id, Trial.harbor_payload == payload, clause
        )
        .values(
            harbor_payload=Trial.harbor_payload.op("||")({SCORE_REASON_KEY: reason})
        )
        .returning(Trial.trial_id)
        .execution_options(synchronize_session=False)
    )
    if updated is None:
        return False
    await session.refresh(trial, ["harbor_payload"])
    return True


def _stored_refusal_zero(payload: dict) -> bool:
    """A stored refusal ingest would label: no reason yet, counted evidence, and
    `refusal_scored_zero` on the stored Harbor result."""
    return (
        payload.get(SCORE_REASON_KEY) is None
        and timeout_grade_evidence(payload.get("_ge_evidence_authority"))
        and refusal_scored_zero(payload)
    )


def _stored_refusal_clause(trial_id: UUID) -> sa.ColumnElement[bool]:
    """The stored primary `reward` scored 0 and no dimension errored, as ingest's
    label needs."""
    rewards = sa.select(TrialReward.trial_id).where(TrialReward.trial_id == trial_id)
    return sa.and_(
        sa.exists(
            rewards.where(
                TrialReward.dimension == "reward",
                TrialReward.status == RewardStatus.SCORED.value,
                TrialReward.value == 0,
            )
        ),
        ~sa.exists(rewards.where(TrialReward.status != RewardStatus.SCORED.value)),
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
        or scored_agent_error(payload)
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


def _stored_reward_errors(rows: list[TrialReward]) -> dict[str, dict]:
    """The reward-error sidecar as ingest stored it: each errored row but a score's
    `agent_failed` rewrite (ingest drops an aggregate error on a scored dimension)."""
    # Review (headless, scrubbed names and fields): rows hold scrubbed dimensions, so a
    # redacted name can differ from the raw one `_successful_grade` reads, which fails
    # closed like any other error row; the fields mirror the sidecar `_ingest_rewards`
    # stored them from, and `parse_reward_errors` rejects a shape it no longer accepts.
    return {
        row.dimension: {
            "status": "errored",
            "error": row.error,
            "attempts": row.attempts,
            "kind": row.kind,
        }
        for row in rows
        if row.status == RewardStatus.ERRORED and row.kind != "agent_failed"
    }


def stored_failure(payload: dict) -> tuple[str, str]:
    """The exception type and message of a stored attempt failure, or empty strings;
    `classify_agent_record` writes `<type>: <message>`, or `<type>` with no message."""
    failure = payload.get(ATTEMPT_FAILURE_KEY)
    message = str(failure.get("message") or "") if isinstance(failure, dict) else ""
    kind, _, rest = message.partition(":")
    return kind, rest.strip()


def _graded_failure_record(payload: dict) -> dict | None:
    """The agent record rebuilt from a stored failure whose reward Harbor counts; a
    split run's grader trial keeps only that failure's message."""
    failure = payload.get(ATTEMPT_FAILURE_KEY)
    if not isinstance(failure, dict) or failure.get("code") != AGENT_ENVIRONMENT_ERROR:
        return None
    # The type GE wrote is read back, not guessed from free text.
    kind, _ = stored_failure(payload)
    if kind not in GRADED_AGENT_ERROR_TYPES:
        return None
    return {
        "exception_info": {"exception_type": kind},
        "agent_result": payload.get("agent_result"),
        "agent_execution": payload.get("agent_execution"),
    }


async def _locked_submissions(
    session: AsyncSession, trial_ids: list[UUID]
) -> dict[UUID, JobSubmission]:
    """Lock the jobs of *trial_ids* in job UUID order before any trial row, as terminal
    ingestion and replay do, so a repair never waits behind their trial locks."""
    return {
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


async def _stored_failure_texts(
    session: AsyncSession, job_ids: Sequence[UUID]
) -> defaultdict[UUID, set[str]]:
    """The message and code of each failed attempt stored in *job_ids*, as the demotion
    writes one into a job's error columns."""
    # Review finding shown invalid: every stored trial counts, with no superseded
    # filter, because `_attempt_outcomes` reads them all and the demotion took its
    # error text from that same first failed attempt.
    failure = Trial.harbor_payload[ATTEMPT_FAILURE_KEY]
    texts: defaultdict[UUID, set[str]] = defaultdict(set)
    rows = await session.execute(
        sa.select(
            Trial.job_id, failure["message"].astext, failure["code"].astext
        ).where(
            Trial.job_id == sa.any_(sa.literal(list(job_ids), sa.ARRAY(sa.Uuid))),
            sa.func.jsonb_typeof(failure) == "object",
        )
    )
    for job_id, message, code in rows:
        texts[job_id].update(text for text in (message, code) if text)
    return texts


async def _promote_graded_jobs(
    session: AsyncSession,
    submissions: dict[UUID, JobSubmission],
    failures: dict[UUID, set[str]],
) -> list[UUID]:
    """Succeed each failed `harbor_run` job in *failures* with an attempt that counts
    now; its error columns may only repeat an attempt's own failure message."""
    promoted: list[UUID] = []
    eligible: list[UUID] = []
    stored = await _stored_failure_texts(session, sorted(failures))
    for identifier in sorted(failures):
        submission = submissions.get(identifier)
        own = failures[identifier] | stored[identifier]
        if (
            submission is None
            or submission.kind != "harbor_run"
            or submission.status != RunStatus.FAILED
            # Review: any other stored error names a runner failure, so it is kept; a
            # job that failed only on a timeout 0 stores none.
            or (submission.last_error and submission.last_error not in own)
            or (submission.terminal_error and submission.terminal_error not in own)
        ):
            continue
        eligible.append(identifier)
    if not eligible:
        return promoted
    # Full inventory and a counted trial, and not what the demotion would fail again.
    counted = set(
        await session.scalars(
            sa.select(JobSubmission.job_id).where(
                JobSubmission.job_id
                == sa.any_(sa.literal(eligible, sa.ARRAY(sa.Uuid))),
                completed_graded_run(status=RunStatus.FAILED),
            )
        )
    )
    # A job with a counted trial and other failed attempts is promoted, as the worker
    # does; demotion reads this same rule.
    failed = await jobs_with_every_attempt_failed(session, eligible)
    for identifier in eligible:
        if identifier not in counted or identifier in failed:
            continue
        submission = submissions[identifier]
        # Job.n_* stays Harbor JobStats verbatim (D11), including its timeout
        # exception history. Effective grade completion comes from trials;
        # rewriting these counters would disagree with live ingest/replay.
        submission.status = RunStatus.SUCCEEDED
        submission.terminal_status = RunStatus.SUCCEEDED
        submission.failure_stage = None
        submission.failure_reason = None
        submission.failure_retryable = None
        submission.last_error = None
        submission.terminal_error = None
        promoted.append(identifier)
    return promoted


async def _rescore_failed_graded_agent_errors(
    session: AsyncSession,
    *,
    job_id: UUID | None,
    dry_run: bool,
) -> tuple[list[UUID], list[UUID]]:
    """Rescore attempts ingest failed on an agent error whose reward Harbor counts (a
    refusal before issue 1863) when the agent made model calls and the grader ran."""
    message = Trial.harbor_payload[ATTEMPT_FAILURE_KEY]["message"].astext
    failed = (
        Trial.harbor_payload[ATTEMPT_OUTCOME_KEY].astext == "failed",
        Trial.harbor_payload[ATTEMPT_FAILURE_KEY]["code"].astext
        == AGENT_ENVIRONMENT_ERROR,
        sa.or_(
            *(
                sa.or_(message == kind, message.startswith(f"{kind}:"))
                for kind in sorted(GRADED_AGENT_ERROR_TYPES)
            )
        ),
    )
    query = sa.select(Trial.trial_id).where(*failed).order_by(Trial.trial_id)
    if job_id is not None:
        query = query.where(Trial.job_id == job_id)
    # Not paged by `--limit`: a failure this pass leaves would head every page and
    # hide later ones, since the outcome cursor never visits failed attempts.
    trial_ids = list(await session.scalars(query))
    if not trial_ids:
        return [], []
    rescored: list[UUID] = []
    failures: dict[UUID, set[str]] = {}
    async with session.begin_nested() as transaction:
        submissions = await _locked_submissions(session, trial_ids)
        trials = await session.scalars(
            sa.select(Trial)
            .where(
                Trial.trial_id == sa.any_(sa.literal(trial_ids, sa.ARRAY(sa.Uuid))),
                *failed,
                sa.or_(Trial.job_id.is_(None), Trial.job_id.in_(submissions)),
            )
            .order_by(Trial.trial_id)
            .execution_options(populate_existing=True)
            .with_for_update(key_share=True)
        )
        for trial in list(trials):
            payload = dict(trial.harbor_payload or {})
            record = _graded_failure_record(payload)
            view = {
                key: value
                for key, value in payload.items()
                if key not in (ATTEMPT_OUTCOME_KEY, ATTEMPT_FAILURE_KEY)
            }
            # As live ingestion: a grader that attested incomplete fails the attempt,
            # so a rewardless split grade (always `batch_grader_incomplete`) stays.
            if (
                record is None
                or trial.finished_at is None
                or not timeout_grade_evidence(payload.get("_ge_evidence_authority"))
                or classify_grader_attestation(payload.get("_ge_evidence_reason"))
                is not None
            ):
                continue
            rows = list(
                await session.scalars(
                    sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
                )
            )
            if (
                not graded_agent_error(
                    view, agent_record=record, reward_errors=_stored_reward_errors(rows)
                )
                or classify_agent_phase(
                    record,
                    gateway_requests=_gateway_requests(payload),
                    gateway_requests_scope="job",
                    graded_error=True,
                )
                is not None
            ):
                continue
            verifier = view.get("verifier_result")
            rewards = verifier.get("rewards") if isinstance(verifier, dict) else None
            # Review (PR review, reward errors): ingest rewrote every row of a failed
            # attempt to `agent_failed` (668 of 668 such rows, none step-namespaced,
            # 2026-11-02), so these rows are the grade's own dimensions to restore.
            for row in rows:
                value = (
                    rewards.get(row.dimension) if isinstance(rewards, dict) else None
                )
                if row.kind != "agent_failed" or not isinstance(value, (int, float)):
                    continue
                row.value = float(value)
                row.status = RewardStatus.SCORED.value
                row.error = None
                row.kind = None
            trial.harbor_payload = view
            rescored.append(trial.trial_id)
            if trial.job_id is not None:
                failures.setdefault(trial.job_id, set()).add(
                    str(payload[ATTEMPT_FAILURE_KEY].get("message"))
                )
        await session.flush()
        jobs = await _promote_graded_jobs(session, submissions, failures)
        await session.flush()
        if dry_run:
            await transaction.rollback()
    return rescored, jobs


async def _backfill_graded_agent_errors(
    session: AsyncSession,
    *,
    trial_ids: list[UUID],
    dry_run: bool,
) -> tuple[list[UUID], list[UUID]]:
    """Clear historical graded agent errors when persisted primary grading succeeded,
    and score 0 one the verifier left with no reward at all."""
    # Review (1863, counted exits left counted): by the principal's decision a stored
    # non-zero exit is not rescored either way, and no production trial carries the
    # removed `_ge_agent_error_zero` mark (read-only count, 2026-11-14).
    query = (
        sa.select(Trial)
        .where(
            Trial.trial_id == sa.any_(sa.literal(trial_ids, sa.ARRAY(sa.Uuid))),
            sa.or_(
                Trial.exception_type.in_(sorted(GRADED_AGENT_ERROR_TYPES)),
                Trial.exception_type.is_(None),
            ),
            ~Trial.harbor_payload.has_key(ATTEMPT_OUTCOME_KEY),
        )
        .order_by(Trial.trial_id)
    )
    repaired: list[UUID] = []
    failures: dict[UUID, set[str]] = {}
    async with session.begin_nested() as transaction:
        submissions = await _locked_submissions(session, trial_ids)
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
                payload.get("verifier_result") is None and ungraded_agent_error(payload)
            )
            if (
                trial.finished_at is None
                or payload.get(ATTEMPT_OUTCOME_KEY) == "failed"
                or not timeout_grade_evidence(payload.get("_ge_evidence_authority"))
                or not (zero or graded_agent_error(payload))
                or classify_agent_phase(
                    payload,
                    gateway_requests=_gateway_requests(payload),
                    gateway_requests_scope="job",
                    graded_error=True,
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
            if trial.exception_type in GRADED_AGENT_ERROR_TYPES:
                trial.exception_type = None
                payload.pop(SCORE_REASON_KEY, None)
                trial.harbor_payload = payload
                repaired.append(trial.trial_id)
            if trial.job_id is not None:
                # A graded timeout adds no failure message, so a job error blocks
                # unless a stored attempt's own failure repeats it.
                failures.setdefault(trial.job_id, set())
        await session.flush()
        jobs = await _promote_graded_jobs(session, submissions, failures)
        await session.flush()
        if dry_run:
            await transaction.rollback()
    return repaired, jobs
