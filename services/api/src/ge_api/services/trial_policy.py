"""Shared policy for selecting authoritative Harbor trials."""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH
from sqlalchemy.orm import InstrumentedAttribute, aliased

from ge_api.db.tables import (
    Job,
    JobProviderPhase,
    JobSubmission,
    Trial,
    TrialReward,
    TrialTeamMember,
)
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_api.services.run_outputs import LOCAL_SHIP_PHASE
from ge_cli_core.team import TEAM_HARNESS
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    NO_ANSWER,
    SCORE_REASON_KEY,
    VERIFIER_NOT_SCORED,
)
from ge_core.harbor.step_agents import STEPS_WITH_AGENT_JSONPATH
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY, metric_number
from ge_core.lanes import WORKER_LOCAL_ENVIRONMENTS
from ge_core.models.trial import RewardStatus
from ge_core.ports.runner import RunStatus

#: A replacement in these statuses blocks another regrade.
GRADING_REPLACEMENT_ACTIVE = (RunStatus.PENDING, RunStatus.RUNNING)

#: `Trial.grade_status` values that never project or display a scored reward.
UNSCORED_GRADE_STATUSES = frozenset({"withheld", "incomplete", "errored"})
_UNSCORED_GRADE_BINDS: tuple[sa.BindParameter[str], ...] = tuple(
    sa.bindparam(None, status, unique=True)
    for status in sorted(UNSCORED_GRADE_STATUSES)
)


def grade_status_unscored(grade_status: str | None) -> bool:
    """Whether *grade_status* suppresses scored reward and solved projection/display."""
    return grade_status in UNSCORED_GRADE_STATUSES


def recorded_agent() -> sa.ColumnElement[bool]:
    """A team agent its run left a record of, not one known only from its job's plan."""
    # Review finding (count a version alone) shown invalid: both launchers record a CLI
    # for every agent, and a hub record of only a version reads as never assigned.
    return sa.or_(
        TrialTeamMember.planned_cli.is_(None),
        TrialTeamMember.lifecycle_status != "unknown",
        TrialTeamMember.assigned.is_not(None),
        TrialTeamMember.observed_cli.is_not(None),
        TrialTeamMember.observed_model.is_not(None),
        TrialTeamMember.observed_reasoning.is_not(None),
    )


def authoritative_trial(trial: type[Trial]) -> sa.ColumnElement[bool]:
    """Exclude a trial once a successful, completely graded retry replaced it, and a
    replacement once a later one did; an errored regrade replaces nothing (PR 1135).
    An additional judge's grading neither replaces nor is ever counted itself."""
    replacement_job = sa.orm.aliased(JobSubmission)
    replacement_trial = sa.orm.aliased(Trial)
    superseded = sa.exists(
        sa.select(1)
        .select_from(replacement_job)
        .join(replacement_trial, replacement_trial.job_id == replacement_job.job_id)
        .where(
            replacement_job.retry_of_trial_id == trial.trial_id,
            replacement_job.replaces_grade,
            replacement_job.status == RunStatus.SUCCEEDED,
            replacement_job.purged_at.is_(None),
            complete_grade(replacement_trial),
        )
        .correlate(trial)
    )
    own_job = sa.orm.aliased(JobSubmission)
    later_job = sa.orm.aliased(JobSubmission)
    later_trial = sa.orm.aliased(Trial)
    outranked = sa.exists(
        sa.select(1)
        .select_from(own_job)
        .join(
            later_job,
            sa.and_(
                later_job.retry_of_trial_id == own_job.retry_of_trial_id,
                later_job.job_id != own_job.job_id,
                later_job.replaces_grade,
                later_job.status == RunStatus.SUCCEEDED,
                later_job.purged_at.is_(None),
                # Total order: a submitted_at tie breaks on job_id (Codex PR 397 r2).
                sa.or_(
                    later_job.submitted_at > own_job.submitted_at,
                    sa.and_(
                        later_job.submitted_at == own_job.submitted_at,
                        later_job.job_id > own_job.job_id,
                    ),
                ),
            ),
        )
        .join(later_trial, later_trial.job_id == later_job.job_id)
        .where(
            own_job.job_id == trial.job_id,
            own_job.retry_of_trial_id.is_not(None),
            complete_grade(later_trial),
        )
        .correlate(trial)
    )
    grading_job = sa.orm.aliased(JobSubmission)
    additional = (
        sa.exists()
        .where(
            grading_job.job_id == trial.job_id,
            grading_job.adds_grade,
        )
        .correlate(trial)
    )
    return sa.and_(~superseded, ~outranked, ~additional)


def outcome_class(
    trial: type[Trial],
    *,
    errored: sa.ColumnElement[bool],
    scored: sa.ColumnElement[bool],
) -> sa.ColumnElement[str]:
    """A trial's outcome by precedence: failed attempt, void (exception or an errored
    grade), scored, else unscored; run groups and stored outcomes share this rule."""
    return sa.case(
        (failed_attempt(trial), "failed"),
        (void_trial(trial, errored=errored), "void"),
        (
            sa.and_(
                scored,
                trial.grade_status.is_distinct_from("withheld"),
                trial.grade_status.is_distinct_from("incomplete"),
                trial.grade_status.is_distinct_from("errored"),
            ),
            "scored",
        ),
        else_="unscored",
    )


def failed_attempt(trial: type[Trial]) -> sa.ColumnElement[bool]:
    """The outcome class `failed`: the agent's own attempt failed."""
    return trial.harbor_payload[ATTEMPT_OUTCOME_KEY].astext == "failed"


def void_trial(
    trial: type[Trial], *, errored: sa.ColumnElement[bool]
) -> sa.ColumnElement[bool]:
    """The outcome class `void` once `failed` is ruled out: the trial raised, or a
    reward errored (*errored*)."""
    return sa.or_(trial.exception_type.is_not(None), errored)


def agent_output(trial: type[Trial]) -> sa.ColumnElement[bool]:
    """`agent_outputs_recorded` in SQL, the rule the trial Regrade checks: every step
    that ran an agent has a result, else the trial's own; none if it never came up."""

    def has(path: str) -> sa.ColumnElement[bool]:
        """Whether *path* matches anything in the trial's Harbor payload."""
        return sa.func.jsonb_path_exists(trial.harbor_payload, sa.cast(path, JSONPATH))

    return sa.case(
        (
            # Not `$.step_results[0]`: lax mode wraps a single-step `null` as an array.
            has('$ ? (@.step_results.type() == "array" && @.step_results.size() > 0)'),
            ~has(
                # Lax mode: a step with no `agent_skipped` key stays (see step_agents).
                f"{STEPS_WITH_AGENT_JSONPATH}"
                " ? (!(exists(@.agent_result)) || @.agent_result == null)"
            ),
        ),
        else_=has("$.agent_result ? (@ != null)"),
    )


def agent_step_count(payload: InstrumentedAttribute[Any]) -> sa.ColumnElement[int]:
    """How many of a multi-step trial's steps started an agent; 0 for a single step."""
    return sa.func.jsonb_array_length(
        sa.case(
            (
                sa.func.jsonb_typeof(payload["step_results"]) == "array",
                sa.func.jsonb_path_query_array(
                    payload, sa.cast(STEPS_WITH_AGENT_JSONPATH, JSONPATH)
                ),
            ),
            else_=sa.literal([], type_=JSONB),
        )
    )


def counted_evidence(trial: type[Trial]) -> sa.ColumnElement[bool]:
    """Every trial's grade counts except a cancelled ("absent") one; the attestation
    label is recorded and shown, never a gate (principal, 2026-10-19)."""
    return trial.harbor_payload["_ge_evidence_authority"].astext.is_distinct_from(
        "absent"
    )


def timeout_grade_evidence(authority: object) -> bool:
    """Whether a graded agent error counts: the same rule as `counted_evidence`."""
    return authority != "absent"


def complete_grade(trial: type[Trial] = Trial) -> sa.ColumnElement[bool]:
    """A trial whose primary `reward` scored, no dimension errored, and grade is not
    withheld, incomplete, or errored."""
    primary_score = (
        sa.exists()
        .where(
            TrialReward.trial_id == trial.trial_id,
            TrialReward.dimension == PREFERRED_REWARD_DIMENSION,
            TrialReward.status == RewardStatus.SCORED,
        )
        .correlate(trial)
    )
    errored_grade = (
        sa.exists()
        .where(
            TrialReward.trial_id == trial.trial_id,
            TrialReward.status == RewardStatus.ERRORED,
        )
        .correlate(trial)
    )
    not_withheld_or_incomplete = sa.and_(
        *(
            trial.grade_status.is_distinct_from(status)
            for status in _UNSCORED_GRADE_BINDS
        )
    )
    return sa.and_(primary_score, ~errored_grade, not_withheld_or_incomplete)


def counted_grade(trial: type[Trial] = Trial) -> sa.ColumnElement[bool]:
    """Whether *trial*, outer joined to its `JobSubmission`, holds its run's counted
    grade: complete, not replaced, and any replacing regrade's own job succeeded."""
    # A replacing regrade counts only once its job succeeded, as `authoritative_trial`
    # keeps the original counted until then.
    settled = sa.or_(
        JobSubmission.retry_of_trial_id.is_(None),
        sa.func.coalesce(JobSubmission.replaces_grade, False).is_(False),
        sa.and_(
            JobSubmission.status == RunStatus.SUCCEEDED,
            JobSubmission.purged_at.is_(None),
        ),
    )
    return sa.and_(authoritative_trial(trial), complete_grade(trial), settled)


#: Output a trial's or step's agent reported, or that is known of a team; one unmeasured
#: step or seat leaves the total NULL.
_REPORTED_OUTPUT = (
    "$ ? (@.agent_result.n_output_tokens > 0"
    " || @.step_results[*].agent_result.n_output_tokens > 0"
    f' || (@.agent_info.name == "{TEAM_HARNESS}"'
    f" && @.{RETAINED_METRICS_KEY}.known_completion_tokens > 0))"
)


def agent_worked_sql(trial: type[Trial] = Trial) -> sa.ColumnElement[bool]:
    """Whether the agent produced output tokens, on the trial or a step: the work a
    no-answer and a reward map sentinel need to count as a scored 0."""
    return sa.or_(
        sa.func.coalesce(trial.n_output_tokens, 0) > 0,
        sa.func.jsonb_path_exists(
            trial.harbor_payload, sa.cast(_REPORTED_OUTPUT, JSONPATH)
        ),
    )


def answered_or_worked(trial: type[Trial] = Trial) -> sa.ColumnElement[bool]:
    """Not a no-answer, or one whose agent produced output tokens: an empty answer after
    real work is the agent's failure and scores 0; one with no output is not counted."""
    return sa.or_(
        trial.harbor_payload[SCORE_REASON_KEY].astext.is_distinct_from(NO_ANSWER),
        agent_worked_sql(trial),
    )


def agent_worked(payload: object, n_output_tokens: int | None) -> bool:
    """`agent_worked_sql` for a loaded trial: output tokens on the trial or a step."""
    if (n_output_tokens or 0) > 0:
        return True
    if not isinstance(payload, dict):
        return False
    info, retained = payload.get("agent_info"), payload.get(RETAINED_METRICS_KEY)
    if (
        isinstance(info, dict)
        and info.get("name") == TEAM_HARNESS
        and isinstance(retained, dict)
        and (metric_number(retained.get("known_completion_tokens")) or 0) > 0
    ):
        return True
    steps = payload.get("step_results")
    contexts = [payload, *(steps if isinstance(steps, list) else [])]
    return any(
        isinstance(context, dict)
        and isinstance(agent := context.get("agent_result"), dict)
        and (metric_number(agent.get("n_output_tokens")) or 0) > 0
        for context in contexts
    )


def no_answer_counts(payload: object, n_output_tokens: int | None) -> bool:
    """Whether a no-answer is a scored 0 by `answered_or_worked`'s output test; which
    grade a board counts stays `counted_trial`'s, not this flag's."""
    if not isinstance(payload, dict) or payload.get(SCORE_REASON_KEY) != NO_ANSWER:
        return False
    return agent_worked(payload, n_output_tokens)


def trial_runtime_seconds(trial: type[Trial] = Trial) -> sa.ColumnElement[Any]:
    """Seconds from a trial's start to its finish; NULL when it finished before it
    started, as the metric registry reads a negative elapsed time."""
    elapsed = sa.extract("epoch", trial.finished_at - trial.started_at)
    return sa.case((trial.finished_at >= trial.started_at, elapsed))


def counted_trial(trial: type[Trial] = Trial) -> sa.ColumnElement[bool]:
    """A finished trial whose agent answered or worked and whose grade is complete: the
    trials a score counts, each on its own whatever its siblings in the job did."""
    return sa.and_(
        trial.finished_at.is_not(None),
        trial.exception_type.is_(None),
        counted_evidence(trial),
        trial.harbor_payload[ATTEMPT_OUTCOME_KEY].astext.is_distinct_from("failed"),
        answered_or_worked(trial),
        # A no-answer counts through the same scored `reward` row as any grade: all 13
        # production no-answers with output carry one (2026-11-01, CodeRabbit PR 1365).
        complete_grade(trial),
    )


def leaderboard_counted_trial(trial: type[Trial] = Trial) -> sa.ColumnElement[bool]:
    """A trial a leaderboard counts once it has a record: `counted_trial`, and no
    completed regrade replaced it (`authoritative_trial`). Every reason read uses it."""
    return sa.and_(counted_trial(trial), authoritative_trial(trial))


def completed_graded_run(
    *, status: RunStatus | None = RunStatus.SUCCEEDED
) -> sa.ColumnElement[bool]:
    """Jobs of the selected status and full inventory holding a counted trial; `None`
    skips the status."""
    complete = counted_trial(Trial)
    persisted_count = (
        sa.select(sa.func.count(Trial.trial_id))
        .where(Trial.job_id == JobSubmission.job_id)
        .correlate(JobSubmission)
        .scalar_subquery()
    )
    full_inventory = (
        sa.exists()
        .where(
            Job.job_id == JobSubmission.job_id,
            Job.n_total_trials > 0,
            Job.n_total_trials == persisted_count,
        )
        .correlate(JobSubmission)
    )
    retained = (Trial.job_id == JobSubmission.job_id, authoritative_trial(Trial))
    status_matches = JobSubmission.status == status if status is not None else sa.true()
    counted = sa.exists().where(*retained, complete).correlate(JobSubmission)
    # Review: this predicate feeds public rankings, deletion protection and the
    # platform grade count. Uploads have no platform attestation. Their owners
    # see every result via listed_graded_run, including ungraded and control attempts.
    return sa.and_(
        status_matches,
        full_inventory,
        counted,
        JobSubmission.imported_history.is_(None),
    )


def listed_graded_rules() -> tuple[sa.ColumnElement[bool], ...]:
    """The rules a viewer's graded lists and counts admit a run by, no run meeting two:
    a completed graded run, or any import. Neither says who may read the run."""
    # Review (cubic, PR 4303): an import on a public task reaches no one else. It is
    # `owner_only`, and each read's own clause or stored keys drop it for other readers.
    return completed_graded_run(), JobSubmission.imported_history.is_not(None)


def listed_graded_run() -> sa.ColumnElement[bool]:
    """Whether a viewer's graded lists admit a run; rankings, deletion protection and
    public visibility keep `completed_graded_run`."""
    return sa.or_(*listed_graded_rules())


def _errored_reward(trial: type[Trial]) -> sa.ColumnElement[bool]:
    """Whether some reward of *trial* errored."""
    return (
        sa.exists()
        .where(
            TrialReward.trial_id == trial.trial_id,
            TrialReward.status == RewardStatus.ERRORED,
        )
        .correlate(trial)
    )


def missing_trial(trial: type[Trial] = Trial) -> sa.ColumnElement[bool]:
    """A trial of outcome class `failed` or `void`: a round is missing it."""
    return sa.or_(
        failed_attempt(trial), void_trial(trial, errored=_errored_reward(trial))
    )


def _run_tree_kept(trial: type[Trial]) -> sa.ColumnElement[bool]:
    """`grading_evidence_refusal`'s data rule in SQL: the run kept the tree a regrade
    reads, a worker-local lane's shipped tree or a remote lane's `cas:` output."""
    job = aliased(JobSubmission)
    shipped = sa.exists().where(
        JobProviderPhase.job_id == job.job_id,
        JobProviderPhase.phase == LOCAL_SHIP_PHASE,
        JobProviderPhase.output_digest.is_not(None),
    )
    return (
        sa.exists()
        .where(
            job.job_id == trial.job_id,
            sa.case(
                (
                    job.environment.in_(WORKER_LOCAL_ENVIRONMENTS),
                    sa.and_(job.output_dir.is_not(None), shipped),
                ),
                else_=job.retained_output_ref.is_not(None),
            ),
        )
        .correlate(trial)
    )


def regrade_evidence(trial: type[Trial] = Trial) -> sa.ColumnElement[bool]:
    """Whether a regrade can read the trial: it kept its agent output and run tree."""
    return sa.and_(agent_output(trial), _run_tree_kept(trial))


def regradable_trial(trial: type[Trial] = Trial) -> sa.ColumnElement[bool]:
    """Of a missing trial, whether the trial Regrade grades it again instead of a rerun:
    it kept its regrade evidence, and is void or its grader did not score."""
    payload = trial.harbor_payload
    return sa.and_(
        regrade_evidence(trial),
        sa.or_(
            payload[ATTEMPT_OUTCOME_KEY].astext.is_distinct_from("failed"),
            # Code, not phase (review, issue 1870): the issue names only this code, and
            # the other verifier-phase codes rerun until the principal rules on them.
            payload[ATTEMPT_FAILURE_KEY]["code"].astext.is_not_distinct_from(
                VERIFIER_NOT_SCORED
            ),
        ),
    )


def rerunnable_trial(trial: type[Trial] = Trial) -> sa.ColumnElement[bool]:
    """A missing trial the agent must run again: one `regradable_trial` leaves out."""
    return sa.and_(missing_trial(trial), ~regradable_trial(trial))


def scored_attempt(trial: type[Trial] = Trial) -> sa.ColumnElement[bool]:
    """A trial whose agent finished and whose grade is complete: the outcome class
    `scored`, the only kind of trial another judge may grade."""
    return sa.and_(
        trial.harbor_payload[ATTEMPT_OUTCOME_KEY].astext.is_distinct_from("failed"),
        trial.exception_type.is_(None),
        complete_grade(trial),
    )
