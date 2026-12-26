"""Two views of a trial: the submitter's, and everyone else's.

`trial_visible_to` widened *who* may read a benchmark task's trials. This
decides *what* they read, and the two are deliberately separate decisions --
conflating them is how a visibility change becomes a disclosure change without
anyone writing that down.

**What the public view withholds, and why each one.**

* `trial_uri` is an absolute `file:///` URL into the machine that ran the
  trial. The checked-in fixture reads
  `file:///Users/djb/Projects/datasets/jobs/...`, so the field publishes an
  operator's username and directory layout to every authenticated caller.
* `harbor_payload` is the whole `TrialResult`, which embeds that same URI plus
  `config.trials_dir` and the full agent configuration. The scrubber
  (`ge_cli_core.scrubber`) masks *credentials* by shape; it does not touch paths,
  usernames, or configuration, and was never meant to.
* `submitted_by` names the person who ran it. A benchmark result is a fact
  about a task and an agent; who happened to run it is not part of the result,
  and publishing it turns a leaderboard into an activity feed.

Everything the ruling asks for survives: rewards, cost, token counts, agent and
model identity, timings, the exception type, and the digests that let a client
join the trial back to its task.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Literal, cast
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    REPLACE_GRADING,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    Task,
    Trial,
    TrialCriterionResult,
    TrialMetricProjection,
    TrialOutcome,
    TrialReward,
    TrialTeamMember,
)
from ge_api.schemas import (
    AttemptFailureRead,
    GradingTaskVersionRead,
    HumanPreferenceRead,
    ImportedSeatRead,
    TrialCriterionResultRead,
    TrialDetail,
    TrialImportedRead,
    TrialLatestVersionRerunRead,
    TrialRead,
    TrialRewardRead,
    TrialTeamMemberRead,
    UnrecordedReasonRead,
)
from ge_api.services.effective_effort import (
    SEAT_COLUMNS,
    effective_effort,
    logged_levels,
    team_effort_label,
    team_levels,
)
from ge_api.services.evaluation_config import (
    PROVIDER_DEFAULT,
    RETAINED_REASONING_EFFORTS_KEY,
    retained_reasoning_effort,
)
from ge_api.services.gate_read import shown_start
from ge_api.services.human_review_results import trial_preference
from ge_api.services.imported_runs import imported_run_read
from ge_api.services.jobs import (
    GRADING_ACTIVE_REPLACEMENT,
    OWNER_REGRADES_THE_RUN,
    JobSubmissionRefused,
    grading_evidence_refusal,
    grading_replacement_is_active,
    grading_source_judge,
    judge_selectors_for_jobs,
    may_grade,
    regrade_root_trial,
    replacement_gradings,
)
from ge_api.services.regrade import (
    RegradeEligibilityUnavailable,
    latest_regrade_choice,
    provenance_failure,
    regrade_task_choices,
    source_agent_requests,
    source_job_trial_counts,
)
from ge_api.services.reward_rules import (
    display_reward,
    display_solved,
    reward_rows,
    row_of,
)
from ge_api.services.run_group_retries import newer_version_task_ids
from ge_api.services.run_groups import can_read_run_group
from ge_api.services.task_storage import TaskStorageUnreachable
from ge_api.services.trace_metrics import EXTRACTOR_VERSION, mapping, source_revision
from ge_api.services.trial_artifacts import agent_phase_source
from ge_api.services.trial_policy import (
    agent_worked,
    authoritative_trial,
    complete_grade,
    grade_status_unscored,
    leaderboard_counted_trial,
    no_answer_counts,
)
from ge_api.services.visibility import trial_visible_to, viewer_owns
from ge_cli_core.team import TEAM_HARNESS
from ge_core.adapters.factory import Services
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    NO_ANSWER,
    REFUSAL,
    SCORE_REASON_KEY,
)
from ge_core.harbor.regrade_policy import agent_outputs_recorded, source_agent_refusal
from ge_core.harbor.start_report import START_REPORT_KEY
from ge_core.harbor.trajectory_metrics import metric_number
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus

logger = logging.getLogger(__name__)

#: Set to null in the public view. Named once, here, so the list and detail
#: routes cannot drift apart on what "redacted" means.
REDACTED_FIELDS = ("trial_uri", "submitted_by")


def apply_trial_grade_summary(
    read: TrialRead,
    *,
    grade_status: str | None,
    reward_dimension: str | None,
    reward: float | None,
    solved: bool | None,
) -> None:
    """Set reward/solved on a trial read, clearing withheld/errored/incomplete."""
    if grade_status_unscored(grade_status):
        read.reward_dimension, read.reward, read.solved = None, None, None
        return
    read.reward_dimension = reward_dimension
    read.reward = reward
    read.solved = solved


async def _readable_payload(
    session: AsyncSession, principal: Principal, trial: Trial
) -> dict:
    """The stored trial document, with as much of its recorded start as *principal*
    reads (`shown_start`)."""
    payload = trial.harbor_payload
    if START_REPORT_KEY not in payload:
        return payload
    author = await session.scalar(
        sa.select(Task.contributor_id).where(Task.task_id == trial.task_id)
    )
    rest = {key: value for key, value in payload.items() if key != START_REPORT_KEY}
    record = payload[START_REPORT_KEY]
    start = shown_start(principal, trial.submitted_by, author or "", record)
    return rest if start is None else {**rest, START_REPORT_KEY: start}


def trial_read(trial: Trial, principal: Principal, *, scored: bool) -> TrialRead:
    """One trial, redacted unless the caller owns it.

    Redaction happens here rather than at the query, because the *rows* are
    legitimately visible -- it is three fields on an otherwise public record
    that are not. Filtering them in SQL would mean a second `select()` per
    view and two places to forget.
    """
    read = TrialRead.model_validate(trial)
    _attach_attempt_outcome(read, trial)
    # Only a scored trial no regrade replaced names why; others are off the board.
    if scored and trial.evaluation_config_digest is None:
        read.leaderboard_unrecorded = UnrecordedReasonRead.of(
            trial.evaluation_config_unrecorded
        )
    payload = trial.harbor_payload if isinstance(trial.harbor_payload, dict) else {}
    read.reasoning_effort = retained_reasoning_effort(payload)
    if read.reasoning_effort is not None:
        logged = payload.get(RETAINED_REASONING_EFFORTS_KEY)
        read.effective_reasoning_effort = effective_effort(
            read.reasoning_effort,
            logged_levels(
                trial.agent_name,
                trial.model_name,
                logged if isinstance(logged, list) else (),
            ),
        )
    if viewer_owns(trial, principal):
        return read
    for field in REDACTED_FIELDS:
        setattr(read, field, None)
    if read.attempt_failure is not None:
        # The bounded detail may name the operator's own network; the code
        # and phase are enough for a public reader.
        read.attempt_failure = read.attempt_failure.model_copy(update={"message": None})
    read.redacted = True
    return read


async def leaderboard_counted_trial_ids(
    session: AsyncSession, trial_ids: Sequence[UUID]
) -> set[UUID]:
    """Those of *trial_ids* a leaderboard counts but for their record, by
    `leaderboard_counted_trial`."""
    if not trial_ids:
        return set()
    return set(
        await session.scalars(
            sa.select(Trial.trial_id).where(
                Trial.trial_id.in_(trial_ids), leaderboard_counted_trial(Trial)
            )
        )
    )


def _attach_attempt_outcome(read: TrialRead, trial: Trial) -> None:
    """The platform's attempt classification rides in the payload projection."""
    payload = trial.harbor_payload if isinstance(trial.harbor_payload, dict) else {}
    if payload.get(SCORE_REASON_KEY) == NO_ANSWER:
        read.score_reason = "no_answer"
        read.no_answer_counts = no_answer_counts(payload, trial.n_output_tokens)
    elif payload.get(SCORE_REASON_KEY) == REFUSAL:
        read.score_reason = "refusal"
    if payload.get(ATTEMPT_OUTCOME_KEY) != "failed":
        return
    failure = payload.get(ATTEMPT_FAILURE_KEY)
    read.attempt_outcome = "failed"
    if isinstance(failure, dict):
        try:
            read.attempt_failure = AttemptFailureRead.model_validate(failure)
        except ValueError:
            read.attempt_failure = None


async def visible_trial(
    session: AsyncSession, principal: Principal, trial_id: UUID
) -> Trial:
    """Use the list visibility predicate, hiding missing and unauthorized IDs alike."""
    trial = await session.scalar(
        sa.select(Trial).where(Trial.trial_id == trial_id, trial_visible_to(principal))
    )
    if trial is None:
        raise HTTPException(status_code=404, detail=f"no trial {trial_id}")
    return trial


async def _current_reasoning_tokens(
    session: AsyncSession, trial: Trial, source_job: JobSubmission
) -> int | None:
    """Read reasoning tokens by PK, without the JSONB blob. Return them only when every
    source was read and the trace sealed a total or each agent turn reported a count."""
    # Review note: load_trial_detail reads this row once, by primary key, beside its
    # job, preference and judge reads. Batching it for paged callers needs a measured
    # cost first (Evidence rule 4).
    row = (
        await session.execute(
            sa.select(
                TrialMetricProjection.source_revision,
                TrialMetricProjection.extractor_version,
                TrialMetricProjection.document["metrics"]["reasoning_tokens"].label(
                    "reasoning"
                ),
            ).where(TrialMetricProjection.trial_id == trial.trial_id)
        )
    ).one_or_none()
    if (
        row is None
        or row.extractor_version != EXTRACTOR_VERSION
        or row.source_revision != source_revision(trial, source_job)
    ):
        return None
    entry = mapping(row.reasoning)
    # Review note: a trace with an unread source has no reasoning entry here, because
    # compact_trajectory then keeps only steps and tool_calls. trace_metrics.py stores
    # only finished trials, and takes their step list from Harbor's step_results.
    if entry.get("covered") != entry.get("eligible"):
        return None
    value = metric_number(entry.get("value"), count=True)
    return int(value) if value is not None else None


async def _latest_version_rerun(
    session: AsyncSession, principal: Principal, root: Trial
) -> TrialLatestVersionRerunRead | None:
    """The run group and newer task this no-output trial's own family may rerun alone,
    when the viewer may start it."""
    # Only a no-output trial pays for this; a zero-call result is recorded output, so
    # it keeps the retry path. The offer names the task family, as the Runs list does.
    if root.job_id is None or root.task_id is None:
        return None
    group_id = await session.scalar(
        sa.select(RunGroupAttemptExecution.group_id)
        .where(RunGroupAttemptExecution.job_id == root.job_id)
        .order_by(RunGroupAttemptExecution.attempt_number)
        .limit(1)
    )
    if group_id is None:
        return None
    group = await session.get(RunGroup, group_id)
    task = await session.get(Task, root.task_id)
    if group is None or task is None or not can_read_run_group(group, principal):
        return None
    eligible = await newer_version_task_ids(session, group, principal)
    if not eligible:
        return None
    newer = await session.scalar(
        sa.select(Task).where(
            Task.task_id.in_(eligible),
            Task.org == task.org,
            Task.name == task.name,
            Task.version > task.version,
        )
    )
    if newer is None:
        return None
    return TrialLatestVersionRerunRead(
        group_id=group.group_id, task_id=newer.task_id, version=newer.version
    )


async def load_trial_detail(
    session: AsyncSession,
    principal: Principal,
    services: Services,
    trial_id: UUID,
    *,
    grading_actions: bool = True,
    preferences: dict[UUID, HumanPreferenceRead] | None = None,
    before_io: Callable[[], Awaitable[None]] | None = None,
    rerun_offer: bool = True,
) -> TrialDetail:
    """Authorized scores, criteria, retry eligibility and metadata; *grading_actions*
    and *rerun_offer* skip those; *before_io* runs before reads, *preferences* batch."""
    # Only a grading_actions read (the trial page) computes the offer below; plugin
    # capture passes grading_actions=False and QA passes rerun_offer=False.
    trial = await visible_trial(session, principal, trial_id)
    rewards = await session.scalars(
        sa.select(TrialReward)
        .where(TrialReward.trial_id == trial_id)
        .order_by(TrialReward.dimension)
    )
    scored = trial_id in await leaderboard_counted_trial_ids(session, [trial_id])
    detail = TrialDetail.model_validate(trial_read(trial, principal, scored=scored))
    detail.rewards = [TrialRewardRead.model_validate(row) for row in rewards]
    criterion_results = await session.scalars(
        sa.select(TrialCriterionResult)
        .where(TrialCriterionResult.trial_id == trial_id)
        .order_by(
            TrialCriterionResult.dimension,
            TrialCriterionResult.criterion_id,
        )
    )
    detail.criterion_results = [
        TrialCriterionResultRead.model_validate(row) for row in criterion_results
    ]
    detail.grader_task_digest = trial.grader_task_digest
    detail.rubric_revision = trial.rubric_revision
    if trial.grade_status in ("complete", "incomplete", "withheld", "errored"):
        detail.grade_status = cast(
            Literal["complete", "incomplete", "withheld", "errored"],
            trial.grade_status,
        )
    if trial.agent_name == TEAM_HARNESS:
        team_rows = await session.scalars(
            sa.select(TrialTeamMember)
            .where(TrialTeamMember.trial_id == trial_id)
            .order_by(TrialTeamMember.seat_name)
        )
        members = [TrialTeamMemberRead.model_validate(row) for row in team_rows]
        if detail.redacted:
            members = [
                member.model_copy(update={"startup_error": None}) for member in members
            ]
        detail.team_members = members
        levels = team_levels(
            (
                [getattr(member, column.key) for column in SEAT_COLUMNS]
                for member in members
            ),
            (trial.harbor_payload or {}).get(RETAINED_REASONING_EFFORTS_KEY),
        )
        # A team's harness is asked for no level, as its stored configuration says.
        detail.reasoning_effort = PROVIDER_DEFAULT if levels else None
        detail.effective_reasoning_effort = team_effort_label(levels)
    # Detail and list summaries use the same reward selection policy.
    rule = row_of(await reward_rows(session, [trial.task_id]), trial.task_id)
    values = [(reward.dimension, reward.value) for reward in detail.rewards]
    worked = agent_worked(trial.harbor_payload, trial.n_output_tokens)
    reward_dimension, reward = display_reward(
        values, rule, agent_name=trial.agent_name, worked=worked
    )
    if trial.agent_name == TEAM_HARNESS:
        solved = display_solved(
            values, rule, agent_name=trial.agent_name, worked=worked
        )
    else:
        solved = await session.scalar(
            sa.select(TrialOutcome.solved).where(
                TrialOutcome.trial_id == trial.trial_id
            )
        )
    apply_trial_grade_summary(
        detail,
        grade_status=trial.grade_status,
        reward_dimension=reward_dimension,
        reward=reward,
        solved=solved,
    )
    detail.human_preference = (
        preferences.get(trial.trial_id)
        if preferences is not None
        else await trial_preference(session, principal, trial.trial_id, trial.job_id)
    )
    detail.judge = (
        (await judge_selectors_for_jobs(session, [trial.job_id])).get(trial.job_id)
        if trial.job_id is not None
        else None
    )
    source_job = (
        await session.get(JobSubmission, trial.job_id)
        if trial.job_id is not None
        else None
    )
    if source_job is not None:
        detail.n_reasoning_tokens = await _current_reasoning_tokens(
            session, trial, source_job
        )
    detail.can_analyze = (
        not detail.redacted
        and trial.finished_at is not None
        and source_job is not None
        and source_job.output_dir is not None
        and source_job.purged_at is None
    )
    # Review (2026-11-18), shown invalid: `agent_phase_source` returns before its
    # query when `regraded_source(trial)` finds none, so an unregraded trial costs none.
    detail.agent_phase_folder = (
        detail.can_analyze
        and viewer_owns(trial, principal)
        and await agent_phase_source(session, trial, source_job) is not None
    )
    if grading_actions and trial.submitted_by == principal.user_id:
        # A replacement trial regrades the attempt at its lineage root, so
        # its eligibility and replacement history are the root's.
        try:
            root = await regrade_root_trial(session, trial)
        except JobSubmissionRefused as exc:
            root = trial
            detail.grading_retry_reason = str(exc)
        # Retry grading is a replace, which only the run's owner may send (`may_grade`).
        if detail.grading_retry_reason is None and not await may_grade(
            session, root, principal, REPLACE_GRADING
        ):
            detail.grading_retry_reason = OWNER_REGRADES_THE_RUN
        if detail.grading_retry_reason is None:
            try:
                await regrade_root_trial(session, root, check_source=True)
            except JobSubmissionRefused as exc:
                detail.grading_retry_reason = str(exc)
        root_job = (
            source_job
            if root is trial
            else (
                await session.get(JobSubmission, root.job_id)
                if root.job_id is not None
                else None
            )
        )
        # Evidence and eligibility are the root's; the grading settings a
        # regrade keeps are this trial's own job (Codex PR 397 r2).
        detail.grading_source_judge = await grading_source_judge(session, source_job)
        retry_job = await session.scalar(replacement_gradings(root.trial_id).limit(1))
        if retry_job is not None:
            detail.grading_retry_job_id = retry_job.job_id
            detail.grading_retry_job_status = str(retry_job.status)
            if grading_replacement_is_active(retry_job):
                detail.grading_retry_reason = GRADING_ACTIVE_REPLACEMENT
        if root is trial:
            # Only the original names a regrade: the one the leaderboards count, so a
            # pending, failed, errored, purged or outranked regrade is never shown.
            detail.grading_retry_trial_id = await session.scalar(
                sa.select(Trial.trial_id)
                .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
                .where(
                    JobSubmission.retry_of_trial_id == trial.trial_id,
                    JobSubmission.status == RunStatus.SUCCEEDED,
                    JobSubmission.purged_at.is_(None),
                    authoritative_trial(Trial),
                    complete_grade(),
                )
                .order_by(Trial.trial_id.desc())
                .limit(1)
            )
        if detail.grading_retry_reason is None:
            proven = (
                root_job is not None
                and root_job.source_agent_provenance is not None
                and provenance_failure(root_job.source_agent_provenance) is None
            )
            if not agent_outputs_recorded(root.harbor_payload):
                detail.grading_retry_reason = "agent execution did not complete"
            elif refusal := (
                None
                if proven
                else source_agent_refusal(
                    root.harbor_payload,
                    source_agent_requests(
                        root.harbor_payload,
                        (
                            await source_job_trial_counts(
                                session,
                                [root.job_id] if root.job_id is not None else [],
                            )
                        ).get(root.job_id)
                        if root.job_id is not None
                        else None,
                    ),
                )
            ) or grading_evidence_refusal(root_job, root):
                detail.grading_retry_reason = refusal
            else:
                try:
                    choices = await regrade_task_choices(
                        session,
                        root,
                        principal=principal,
                        storage=services.storage,
                        before_io=before_io,
                    )
                except (RegradeEligibilityUnavailable, TaskStorageUnreachable):
                    logger.warning(
                        "grading retry eligibility unavailable for trial %s",
                        trial.trial_id,
                        exc_info=True,
                    )
                    detail.grading_retry_reason = (
                        "grading retry eligibility is temporarily unavailable"
                    )
                else:
                    chosen = await latest_regrade_choice(session, choices, principal)
                    detail.grading_task_versions = [
                        GradingTaskVersionRead(
                            task_id=choice.task.task_id,
                            version=choice.task.version,
                            refusal=choice.refusal,
                            default=choice is chosen,
                        )
                        for choice in choices
                    ]
                    if chosen is None:
                        detail.grading_retry_reason = "task evidence is unavailable"
                    else:
                        detail.grading_retry_reason = chosen.refusal
                        detail.grading_retryable = chosen.refusal is None
        # The rerun does not depend on regrading: a recorded agent failure that
        # refuses a regrade still leaves this trial's task runnable at its fix.
        if rerun_offer and not agent_outputs_recorded(root.harbor_payload):
            detail.latest_version_rerun = await _latest_version_rerun(
                session, principal, root
            )
    # Review finding (a public trial hides its start from the task's author) shown
    # invalid: another person's trial record stays theirs. The author reads what a
    # start of the task does on the task page, from its gate run (`read_gate_start`).
    if not detail.redacted and (source_job is None or source_job.purged_at is None):
        detail.harbor_payload = await _readable_payload(session, principal, trial)
    if (
        source_job is not None
        and source_job.imported_history is not None
        and viewer_owns(trial, principal)
    ):
        detail.imported = _trial_imported(source_job, trial)
    return detail


def _trial_imported(job: JobSubmission, trial: Trial) -> TrialImportedRead | None:
    """The import record *trial*'s page shows: the shared run facts, the revision
    and the roster, for a job that carries one."""
    read = imported_run_read(
        job, trial.trial_id, trial.model_name, trial.evaluation_config_digest
    )
    if read is None:
        return None
    history = job.imported_history or {}
    return TrialImportedRead(
        **read.model_dump(),
        revision=history.get("revision"),
        seats={
            seat: ImportedSeatRead.model_validate(data)
            for seat, data in (history.get("roster") or {}).items()
            if isinstance(data, dict)
        },
    )
