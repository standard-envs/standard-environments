"""Runs: the job-shaped view of everything that has been executed (ticket 139-A).

A *run* is one `job_submissions` row of kind `harbor_run`, read together with
the things that make it legible after the fact: the Harbor `jobs` stats row it
produced, the task it aimed at, the canonical dataset that task belongs to, and
the best reward any of its trials scored. Nothing here is a new table and
nothing here recomputes a Harbor metric -- `best_reward` is the stored
`job_outcomes` grade for display and sorting, in the same spirit as `/trials`'
`min_reward`/`max_reward` filters, not a scoring rule (D11, SPEC 8.7).

**Why a module rather than more route code.** Three things had to stop being
imperative `if`s inside handlers:

* `job_visible_to` is a `ColumnElement[bool]`, for the reason
  `services.visibility` gives at length: a predicate in the `WHERE` applies to
  the `count()` as well as the page, so a read path that forgets it is a
  missing argument in review rather than a silent leak, and a page whose total
  disagrees with its rows is a loud bug.
* `run_read` is one projection, so the list and the active list cannot drift
  apart about what a stranger reads -- the same split `trial_projection` makes
  between *who may read a row* and *what that row says*.
* `reward_rules.display_reward` states the reward-summary policy once, and every
  trial read uses it so a trial's summary reward and a run's mean the same thing.

**Agent and model are read out of `harbor_job_config` here.** They live only in
that JSONB document (`{"agents": [{"name": ..., "model_name": ...}]}`) and the
round-2 survey found no column for either. Promoting them at read time is
deliberate: a generated column or a migration is a later optimization, and the
extraction is a pure function of a document we already load.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import datetime
from enum import StrEnum
from typing import Any, NamedTuple
from uuid import UUID

import sqlalchemy as sa
from pydantic import BaseModel, ValidationError
from sqlalchemy.dialects.postgresql import JSONPATH
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import Select, Subquery

from ge_api.db.base import uuid_array
from ge_api.db.load_setting_columns import load_setting_columns, load_settings_from
from ge_api.db.sampling_columns import sampling_columns, sampling_from
from ge_api.db.tables import (
    CanonicalDatasetTask,
    CustomBenchmarkTask,
    Dataset,
    DraftRevision,
    DraftRevisionRun,
    Job,
    JobGatewayRoute,
    JobOutcome,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupJob,
    Task,
    TaskDraft,
    Trial,
    TrialReward,
)
from ge_api.schemas import (
    EvaluationConfigurationRead,
    HumanPreferenceRead,
    ImportedRunRead,
    JobEnvSelectors,
    RunContinuationRead,
    RunRead,
    RunSkillOverlayRead,
    RunTrialSummaryRead,
    SelfHostedReasoningRead,
    UnrecordedReasonCountRead,
)
from ge_api.services.agent_receipts import replaced_by_retry
from ge_api.services.benchmark_access import shared_group
from ge_api.services.continuation import CONTINUATION_CONFIG_KEY
from ge_api.services.dataset_reads import dataset_run_filter
from ge_api.services.effective_effort import TEAM_SEATS, team_levels
from ge_api.services.evaluation_config import (
    RETAINED_REASONING_EFFORTS_KEY,
    explicit_reasoning_effort,
    has_own_effort,
    public_evaluation_configuration_digest,
    public_reasoning_effort,
)
from ge_api.services.failure_evidence import (
    FailureTrialEvidence,
    failure_evidence_columns,
    matching_failure_trial,
)
from ge_api.services.human_review_results import run_preferences
from ge_api.services.imported_runs import imported_run_read, run_version
from ge_api.services.retained_job_metrics import PARTIAL_TRIAL_COST_KEY
from ge_api.services.retained_metrics import (
    combine_trial_summaries,
    retained_metrics_read,
)
from ge_api.services.reward_rules import (
    display_reward,
    display_solved,
    reward_agent_name,
    reward_rows,
    row_of,
)
from ge_api.services.run_group_visibility import (
    BoundViewer,
    bound_ids,
    viewer_statement,
)
from ge_api.services.run_visibility import (
    HARBOR_RUN_KIND,
    family_task_ids,
    job_visible_to,
    pinned_version_of,
    run_family,
)
from ge_api.services.sandbox_stage import sandbox_stage
from ge_api.services.task_access import QueryViewer
from ge_api.services.trial_policy import (
    agent_worked_sql,
    authoritative_trial,
    counted_trial,
    grade_status_unscored,
    leaderboard_counted_trial,
    listed_graded_run,
)
from ge_api.services.visibility import (
    public_task_trial_clause,
    runnable_to,
    trial_evidence_allowed,
    trial_visible_to,
    visible_to,
)
from ge_cli_core.models.job_env import (
    refused_job_env_selector_names,
    safe_job_env_selectors,
)
from ge_cli_core.models.model_shapes import is_self_hosted_alias
from ge_cli_core.team import TEAM_HARNESS
from ge_core.bundle import SKILL_OVERLAY_CONFIG_KEY
from ge_core.gcp_batch.start_sh import start_sh_args
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.models.load_settings import (
    LOAD_SETTINGS,
    LoadSettingValues,
    published_load_settings,
)
from ge_core.models.sampling import SamplingValues
from ge_core.models.trial import (
    PREFERRED_REWARD_DIMENSION,
    CostMeasurementSource,
    RewardStatus,
)
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus


def _retry_execution_access(principal: Principal | None) -> sa.ColumnElement[bool]:
    """Project current task or owned draft execution access in the existing read."""
    if principal is None:
        return sa.false()
    current_draft = (
        sa.select(1)
        .select_from(DraftRevisionRun)
        .join(DraftRevision, DraftRevision.revision_id == DraftRevisionRun.revision_id)
        .join(TaskDraft, TaskDraft.draft_id == DraftRevision.draft_id)
        .where(
            DraftRevisionRun.job_id == JobSubmission.job_id,
            TaskDraft.contributor_id == principal.user_id,
            TaskDraft.current_revision_id == DraftRevisionRun.revision_id,
        )
        .correlate_except(DraftRevisionRun, DraftRevision, TaskDraft)
        .exists()
    )
    return sa.and_(
        JobSubmission.submitted_by == principal.user_id,
        sa.or_(
            sa.and_(JobSubmission.task_id.is_(None), current_draft),
            sa.and_(JobSubmission.task_id.is_not(None), runnable_to(principal)),
        ),
    )


class RunSort(StrEnum):
    """The sortable columns. First sort parameter in this API.

    Deliberately a closed enum rather than a free-text column name: a string
    that reaches `order_by` is an injection surface and an invitation to sort
    by a column whose index does not exist.
    """

    SUBMITTED_AT = "submitted_at"
    STATUS = "status"
    REWARD = "reward"


class SortOrder(StrEnum):
    ASC = "asc"
    DESC = "desc"


@dataclass(frozen=True, slots=True)
class RunRow:
    """One run and everything joined onto it, carried as a record.

    A dataclass rather than a tuple so the projection reads by name -- five
    positional elements of which three are nullable is exactly the shape that
    gets mis-indexed during a later edit.
    """

    job: JobSubmission
    stats: Job | None
    task: Task | None
    dataset: Dataset | None
    best_reward: float | None
    trial_ids: tuple[UUID, ...]
    evaluation_configurations: tuple[EvaluationConfigurationRead, ...]
    evaluation_configuration_unresolved_count: int
    evaluation_configuration_unrecorded: tuple[UnrecordedReasonCountRead, ...]
    reasoning_efforts: tuple[str, ...]
    replaced_by_job_id: UUID | None
    replaced_by_job_status: str | None
    model_quantization: str | None = None
    model_reasoning: SelfHostedReasoningRead | None = None
    model_sampling: SamplingValues | None = None
    model_load_settings: LoadSettingValues | None = None
    model_parallel_slots: int | None = None
    trial_rewards: dict[UUID, float | None] | None = None
    retained_cost_usd: float | None = None
    retained_metrics: dict[str, Any] | None = None
    can_retry_agent: bool = False
    solved: bool | None = None
    human_preference: HumanPreferenceRead | None = None
    failure_trial_id: UUID | None = None
    imported: ImportedRunRead | None = None
    has_dimension_scores: bool = False


@dataclass(frozen=True, slots=True)
class RunRowSeed:
    """The joined columns needed before bounded row hydration."""

    job: JobSubmission
    stats: Job | None
    task: Task | None
    dataset: Dataset | None
    best_reward: float | None
    can_retry_agent: bool = False
    solved: bool | None = None


# --------------------------------------------------------------------------
# who may read a run
# --------------------------------------------------------------------------


def viewer_owns(job: JobSubmission, principal: Principal | None) -> bool:
    """Whether *principal* submitted this run (or is an admin).

    Admins read unredacted for the same reason they do on a trial: an admin who
    cannot see the external reference of a stuck job cannot go and kill it.
    """
    if principal is None:
        return False
    from ge_api.services.visibility import private_job

    return job.submitted_by == principal.user_id or (
        principal.is_admin and not private_job(job)
    )


# --------------------------------------------------------------------------
# reward summary policy -- stated once, used by /runs and /trials
# --------------------------------------------------------------------------


def best_reward_summary(
    job_ids: Select[tuple[UUID]] | None = None,
) -> Subquery:
    """Each job's stored best grade and solved flag from `job_outcomes`, which the score
    projection writes through the reward map; a multi-family import gets its top row."""
    # Review (#1265): the grade's own commit projects its family (`project_on_commit`),
    # so a graded job has its row; only a failed projection leaves one out, and none
    # was queued failed on 2026-10-28. The leaderboards' updating hint covers the rest.
    statement = sa.select(
        JobOutcome.job_id.label("job_id"),
        sa.func.max(JobOutcome.best_display_reward).label("best_reward"),
        sa.func.bool_or(JobOutcome.solved).label("solved"),
    ).group_by(JobOutcome.job_id)
    if job_ids is not None:
        statement = statement.where(JobOutcome.job_id.in_(job_ids))
    return statement.subquery("run_reward")


class TrialGradeSummary(NamedTuple):
    """One trial's resolved grade and whether it counts toward run outcomes."""

    dimension: str | None
    display_reward: float | None
    solved: bool | None
    counted: bool
    family: tuple[str, str] | None = None
    has_dimension_scores: bool = False


async def trial_grade_summaries(
    session: AsyncSession, trial_ids: Sequence[UUID]
) -> dict[UUID, TrialGradeSummary]:
    """Resolve display grades and dimension-only team results in the same batch."""
    from ge_api.services.dataset_leaderboard import has_seats

    if not trial_ids:
        return {}
    ids = sa.any_(sa.literal(list(trial_ids), sa.ARRAY(sa.Uuid)))
    tasks: dict[UUID, UUID | None] = {}
    worked: dict[UUID, bool] = {}
    counted: dict[UUID, bool] = {}
    families: dict[UUID, tuple[str, str] | None] = {}
    agents: dict[UUID, str] = {}
    grade_statuses: dict[UUID, str | None] = {}
    payload = Trial.harbor_payload
    lineup = payload["lineup_digest"].astext
    # Older trials can retain seats in the result alone. Fetch their payload only
    # when it could contain a roster, for the same seat validation detail uses.
    roster = sa.func.jsonb_path_exists(
        payload,
        sa.cast(
            "$ ? (exists(@.agent_result.metadata.team.seats)"
            " || exists(@.step_results[*].agent_result.metadata.team.seats))",
            JSONPATH,
        ),
    )
    for (
        trial_id,
        task_id,
        did_work,
        is_counted,
        org,
        name,
        agent,
        grade_status,
        team,
        retained,
    ) in await session.execute(
        sa.select(
            Trial.trial_id,
            Trial.task_id,
            agent_worked_sql(Trial),
            counted_trial(Trial),
            Task.org,
            Task.name,
            Trial.agent_name,
            Trial.grade_status,
            sa.or_(has_seats(Trial.evaluation_config), lineup.is_not(None)),
            sa.case(
                (
                    sa.and_(Trial.agent_name != TEAM_HARNESS, lineup.is_(None), roster),
                    payload,
                )
            ),
        )
        .outerjoin(Task, Task.task_id == Trial.task_id)
        .where(Trial.trial_id == ids)
    ):
        agents[trial_id] = reward_agent_name(agent, retained, recorded_team=team)
        grade_statuses[trial_id] = grade_status
        tasks[trial_id] = task_id
        worked[trial_id] = bool(did_work)
        counted[trial_id] = bool(is_counted)
        families[trial_id] = (org, name) if org and name else None
    rules = await reward_rows(session, {t for t in tasks.values() if t is not None})
    rows = await session.execute(
        sa.select(
            TrialReward.trial_id,
            TrialReward.dimension,
            TrialReward.value,
            TrialReward.status,
        )
        .where(TrialReward.trial_id == ids)
        .order_by(TrialReward.trial_id, TrialReward.dimension)
    )
    grouped: dict[UUID, list[tuple[str, float | None]]] = {}
    scored: dict[UUID, list[tuple[str, float | None]]] = {}
    for trial_id, dimension, value, status in rows.all():
        grouped.setdefault(trial_id, []).append((dimension, value))
        if status == RewardStatus.SCORED:
            scored.setdefault(trial_id, []).append((dimension, value))
    grades: dict[UUID, TrialGradeSummary] = {}
    for trial_id, entries in grouped.items():
        if grade_status_unscored(grade_statuses.get(trial_id)):
            grades[trial_id] = TrialGradeSummary(
                None,
                None,
                None,
                False,
                families.get(trial_id),
            )
            continue
        rule, did_work = row_of(rules, tasks.get(trial_id)), worked.get(trial_id, False)
        dimension, reward = display_reward(
            entries, rule, worked=did_work, agent_name=agents[trial_id]
        )
        solved = display_solved(
            scored.get(trial_id, ()), rule, worked=did_work, agent_name=agents[trial_id]
        )
        grades[trial_id] = TrialGradeSummary(
            dimension,
            reward,
            solved,
            counted.get(trial_id, False),
            families.get(trial_id),
            has_dimension_scores=(
                agents[trial_id] == TEAM_HARNESS
                and grade_statuses[trial_id] == "complete"
                and len(scored.get(trial_id, ())) == len(entries)
                and all(
                    name and name != PREFERRED_REWARD_DIMENSION and value is not None
                    for name, value in entries
                )
            ),
        )
    return grades


def _has_dimension_scores(
    trial_ids: Iterable[UUID], grades: Mapping[UUID, TrialGradeSummary]
) -> bool:
    """Does any authoritative trial in this run have readable dimension-only scores?"""
    return any(grades[t].has_dimension_scores for t in trial_ids if t in grades)


# Review finding (share _job_best in score_projection or reward_rules) shown invalid:
# score_projection is owned by sibling lanes (spec scopes this lane to runs.py and
# run_list_rows.py), and reward_rules holds only single-trial dimension rules.
def best_of_trials(
    trial_ids: Iterable[UUID], grades: Mapping[UUID, TrialGradeSummary]
) -> tuple[float | None, bool | None]:
    """`(best_reward, solved)` over *trial_ids*, counted-first per family."""
    by_family: dict[tuple[str, str] | None, list[TrialGradeSummary]] = {}
    for trial_id in trial_ids:
        if (
            grade := grades.get(trial_id)
        ) is not None and grade.display_reward is not None:
            by_family.setdefault(grade.family, []).append(grade)
    if not by_family:
        return None, None
    rewards: list[float] = []
    flags: list[bool] = []
    for family_grades in by_family.values():
        pool = [g for g in family_grades if g.counted] or family_grades
        rewards.extend(g.display_reward for g in pool if g.display_reward is not None)
        family_flags = [g.solved for g in pool if g.solved is not None]
        if family_flags:
            flags.append(any(family_flags))
    return max(rewards), (any(flags) if flags else None)


async def trial_reward_summaries(
    session: AsyncSession, trial_ids: Sequence[UUID]
) -> dict[UUID, tuple[str | None, float | None]]:
    """Summarize each trial's score in one query using a single UUID-array bind."""
    grades = await trial_grade_summaries(session, trial_ids)
    return {
        trial_id: (grade.dimension, grade.display_reward)
        for trial_id, grade in grades.items()
    }


# --------------------------------------------------------------------------
# reading agent + model out of the Harbor config
# --------------------------------------------------------------------------


def config_agent_entries(config: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Read object entries from historical Harbor agent arrays."""
    entries = (config or {}).get("agents")
    return (
        [entry for entry in entries if isinstance(entry, dict)]
        if isinstance(entries, list)
        else []
    )


def runs_team(config: dict[str, Any] | None) -> bool:
    """Whether a job runs one team lineup, whose rows hold its seats; a launch from a
    package's own `start.sh` names the same agent and brings its team itself."""
    return start_sh_args(config or {}) is None and [
        entry.get("name") for entry in config_agent_entries(config)
    ] == [TEAM_HARNESS]


def slot_agent_index(
    entries: Sequence[object], target_ordinal: int, attempt_number: int
) -> int:
    """The entry of a job's `agents` a slot runs: a job with one agent, or a
    replacement, runs only its slot's target; a first job lists every target."""
    return 0 if attempt_number or len(entries) == 1 else target_ordinal


def config_agents(config: dict[str, Any] | None) -> tuple[list[str], list[str]]:
    """`(agents, models)` from a Harbor `JobConfig`, deduplicated, order kept.

    `task_job_config` expands agents x models into one entry per pair, so the
    document holds the matrix rather than two lists and reading it back is
    two projections of the same array. Order is the config's, not sorted: the
    first agent named is the one a user thinks of as "the" agent of the run.

    Tolerant of every shape a historical row can hold -- a missing key, a
    string where an object was expected -- because this reads rows written
    before the key existed and a `TypeError` here would take out the whole
    list rather than one field of one row.
    """
    entries = config_agent_entries(config)
    agents: list[str] = []
    models: list[str] = []
    for entry in entries:
        name = entry.get("name")
        if isinstance(name, str) and name and name not in agents:
            agents.append(name)
        model = entry.get("model_name")
        if isinstance(model, str) and model and model not in models:
            models.append(model)
    return (agents, models)


def config_reasoning_efforts(config: dict[str, Any] | None) -> list[str]:
    """Return registry-validated configured efforts in config order.

    Malformed historical values remain absent rather than becoming public strings.
    """
    efforts: list[str] = []
    for entry in config_agent_entries(config):
        if not has_own_effort(entry.get("name")):
            continue
        effort = public_reasoning_effort(
            harness=entry.get("name"), kwargs=entry.get("kwargs")
        )
        if effort is None:
            continue
        if effort not in efforts:
            efforts.append(effort)
    return efforts


def agent_filter(agent: str) -> sa.ColumnElement[bool]:
    """`?agent=` as a predicate, over the JSONB the name lives in.

    `@>` containment rather than a text `LIKE` over the serialized document:
    containment matches the *structure* (`agents` holds an object whose `name`
    is this), so an agent named in a model string or a bundle path cannot
    match. It is also the operator a `jsonb_path_ops` index would serve if this
    filter ever gets hot enough to need one.
    """
    return JobSubmission.harbor_job_config["agents"].contains([{"name": agent}])


def text_search(q: str) -> sa.ColumnElement[bool]:
    """Match task identity, job ID, and agent/model values without JSON keys.

    Server-side filtering keeps the page rows and total under one predicate.
    """
    pattern = f"%{q}%"
    return sa.or_(*(field.ilike(pattern) for field in search_fields()))


def search_fields() -> tuple[sa.SQLColumnExpression[Any], ...]:
    """What `text_search` matches: the task's org, name and title, the job ID, and the
    agent and model name arrays, over `job_submissions` outer-joined to `tasks`."""
    agent_names = sa.func.jsonb_path_query_array(
        JobSubmission.harbor_job_config,
        sa.cast(sa.literal("$.agents[*].name"), JSONPATH),
    )
    model_names = sa.func.jsonb_path_query_array(
        JobSubmission.harbor_job_config,
        sa.cast(sa.literal("$.agents[*].model_name"), JSONPATH),
    )
    return (
        Task.org,
        Task.name,
        Task.title,
        sa.cast(JobSubmission.job_id, sa.String),
        sa.cast(agent_names, sa.String),
        sa.cast(model_names, sa.String),
    )


# --------------------------------------------------------------------------
# the projection -- what a row says, as opposed to whether it is returned
# --------------------------------------------------------------------------


def _continuation_read(config: Mapping[str, Any]) -> RunContinuationRead | None:
    """The job config's continuation record; a malformed one reads as absent."""
    record = config.get(CONTINUATION_CONFIG_KEY)
    if not isinstance(record, Mapping) or record.get("requested") is not True:
        return None
    try:
        return RunContinuationRead.model_validate(
            {name: record.get(name) or [] for name in ("applied", "unsupported")}
        )
    except ValueError:
        return None


def skill_overlay_read(config: Mapping[str, Any]) -> RunSkillOverlayRead | None:
    """The job config's skill overlay record; a malformed one reads as absent."""
    record = config.get(SKILL_OVERLAY_CONFIG_KEY)
    if not isinstance(record, Mapping):
        return None
    try:
        return RunSkillOverlayRead.model_validate(record)
    except ValueError:
        return None


def run_read(row: RunRow, principal: Principal | None) -> RunRead:
    """One run row, redacted unless the caller owns it.

    **Fully public means fully public.** `last_error`, `estimated_usd`, and
    `cost_usd` are on a stranger's row by ruling: "In runs, we should show some
    type of an error log, or something as opposed to this" is round 2 item 5,
    and an error hidden from everyone but its author is the state that item
    describes. `submitted_by` stays too (principal ruling, 2026-08-27):
    attribution is part of a public run row, unlike on trials, whose
    projection predates public runs and still redacts it. What a stranger
    does not get is the operator's machine -- `external_ref` and the
    reviewed `env` selectors -- and no caller at any
    level gets the `harbor_job_config` bundle paths, which are an absolute
    filesystem location on the worker host and never a fact about the run.

    `trial_ids` are listed for everyone who may see the row. They are ids, not
    contents: whether any of them opens is `trial_visible_to`'s decision at
    `/trials/{id}`, and duplicating that rule here would create a second place
    for it to be wrong.
    """
    read = run_public_read(row)
    if not viewer_owns(row.job, principal):
        return read
    return run_viewer_overlay(read, run_owner_part(row))


class RunOwnerPart(BaseModel):
    """The one list of what only a run's owner or an admin reads, laid over
    `run_public_read`, which sets none of these but a load-settings fingerprint."""

    external_ref: str | None
    env: JobEnvSelectors
    refused_env_names: list[str]
    refused_env_count: int
    skill_overlay: RunSkillOverlayRead | None
    model_load_settings: dict[str, str | list[str]]


def run_owner_part(row: RunRow) -> RunOwnerPart:
    """The run's owner part: the operator's machine, the reviewed env selectors, the
    skill overlay and the load settings' own text, where others read a fingerprint."""
    job = row.job
    raw_env = {entry.name: entry.value for entry in job.env}
    refused = sorted(refused_job_env_selector_names(raw_env))
    return RunOwnerPart(
        external_ref=job.external_ref,
        env=JobEnvSelectors.from_mapping(safe_job_env_selectors(raw_env)),
        refused_env_names=refused,
        refused_env_count=len(refused),
        skill_overlay=skill_overlay_read(job.harbor_job_config),
        model_load_settings={
            name: value if isinstance(value, str) else list(value)
            for name, value in (row.model_load_settings or {}).items()
        },
    )


def run_viewer_overlay(read: RunRead, owner: RunOwnerPart) -> RunRead:
    """*read* with *owner* laid over it, for a viewer the caller found owns the run
    (`viewer_owns`); anyone else reads *read* as it is."""
    return read.model_copy(update={**dict(owner), "redacted": False})


def run_public_read(row: RunRow) -> RunRead:
    """What every viewer of a run reads, the owner part withheld; the viewer-dependent
    fields are the ones *row* was hydrated for."""
    job = row.job
    result = (
        row.stats if row.stats is not None and row.stats.has_ingested_result else None
    )
    retained = retained_metrics_read(row.retained_metrics)
    cost_usd = (
        row.stats.cost_usd
        if row.stats is not None and row.stats.cost_usd is not None
        else row.retained_cost_usd
    )
    provisional = (
        result is not None
        and isinstance(result.harbor_payload, dict)
        and result.harbor_payload.get(PARTIAL_TRIAL_COST_KEY) is True
    )
    if (
        result is not None
        and (provisional or cost_usd == 0)
        and retained is not None
        and retained.known_cost_usd is not None
        and retained.known_cost_usd >= 0
        and not retained.missing_trajectory_inventory
        and retained.total_trajectories > 0
        and retained.cost_usd_covered_trajectories == retained.total_trajectories
    ):
        cost_usd = retained.known_cost_usd
    elif provisional:
        cost_usd = None
    agents, models = config_agents(job.harbor_job_config)
    return RunRead(
        job_id=job.job_id,
        kind=job.kind,
        status=str(job.status),
        stage=sandbox_stage(
            job.environment,
            RunStatus(job.status),
            job.external_ref,
            preflight_pending=job.wait_reason == "sandbox_preflight",
            publish_pending=job.wait_reason == "image_publish",
            runner_pending=job.wait_reason == "runner_image",
        ),
        terminal_status=str(job.terminal_status) if job.terminal_status else None,
        cancel_requested_at=job.cancel_requested_at,
        task_id=job.task_id,
        task_org=row.task.org if row.task else None,
        task_name=row.task.name if row.task else None,
        # Review finding shown invalid: a list row stored before this keeps its old
        # version only until `CALCULATION_VERSION` 11, in the same release, asks for
        # every stored row again (STA-1589, STA-1591).
        task_version=run_version(
            job.imported_history, row.task.version if row.task else None
        ),
        task_title=row.task.title if row.task else None,
        task_visibility=row.task.visibility if row.task else None,
        dataset_id=row.dataset.dataset_id if row.dataset else None,
        dataset_name=row.dataset.name if row.dataset else None,
        agents=agents,
        models=models,
        reasoning_efforts=list(row.reasoning_efforts),
        model_quantization=row.model_quantization,
        model_reasoning=row.model_reasoning,
        model_sampling=row.model_sampling,
        # Arguments are the submitter's own text; anyone else reads a fingerprint.
        model_load_settings={**published_load_settings(row.model_load_settings)},
        model_parallel_slots=row.model_parallel_slots,
        continuation=_continuation_read(job.harbor_job_config),
        submitted_by=job.submitted_by,
        submitted_at=job.submitted_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        purged_at=job.purged_at,
        attempts=job.attempts,
        last_error=job.last_error,
        failure_stage=job.failure_stage,
        failure_reason=job.failure_reason,
        failure_retryable=job.failure_retryable,
        failure_trial_id=row.failure_trial_id,
        can_retry_agent=row.can_retry_agent,
        retry_of_job_id=job.retry_of_job_id,
        retry_of_trial_id=job.retry_of_trial_id,
        replaced_by_job_id=row.replaced_by_job_id,
        replaced_by_job_status=row.replaced_by_job_status,
        estimated_usd=job.estimated_usd,
        retained_metrics=retained,
        cost_usd=cost_usd,
        n_input_tokens=row.stats.n_input_tokens if row.stats else None,
        n_cache_tokens=row.stats.n_cache_tokens if row.stats else None,
        n_output_tokens=row.stats.n_output_tokens if row.stats else None,
        n_total_trials=result.n_total_trials if result else None,
        n_completed_trials=result.n_completed_trials if result else None,
        n_errored_trials=result.n_errored_trials if result else None,
        n_running_trials=result.n_running_trials if result else None,
        n_pending_trials=result.n_pending_trials if result else None,
        n_cancelled_trials=result.n_cancelled_trials if result else None,
        best_reward=row.best_reward,
        has_dimension_scores=row.has_dimension_scores,
        solved=row.solved,
        human_preference=row.human_preference,
        imported=row.imported,
        trial_ids=list(row.trial_ids),
        trial_rewards=row.trial_rewards or {},
        trial_summaries_deferred=bool(row.trial_ids),
        evaluation_configurations=list(row.evaluation_configurations),
        evaluation_configuration_unresolved_count=(
            row.evaluation_configuration_unresolved_count
        ),
        evaluation_configuration_unrecorded=list(
            row.evaluation_configuration_unrecorded
        ),
        redacted=True,
    )


# --------------------------------------------------------------------------
# the queries
# --------------------------------------------------------------------------


def _membership(task_ids: Select[tuple[UUID | None]]) -> sa.Subquery:
    """One canonical dataset per version of the tasks in the one-column *task_ids*, as a
    joinable subquery: the lowest id pinning that version or a newer one."""
    pinned = sa.orm.aliased(Task)
    ran = run_family("ran")
    page = task_ids.distinct().subquery("page_tasks")
    # One lateral probe per task: `ran.task_id IN (...)` is planned as most of `tasks`.
    pins = (
        sa.select(
            ran.c.task_id.label("task_id"),
            ran.c.digest.label("task_digest"),
            CanonicalDatasetTask.dataset_id.label("dataset_id"),
        )
        .select_from(CanonicalDatasetTask)
        .join(pinned, pinned.task_id == CanonicalDatasetTask.task_id)
        .join(ran, pinned_version_of(ran.c, pinned))
        .where(ran.c.task_id == page.c.task_id)
        .distinct(ran.c.task_id, ran.c.digest)
        .order_by(ran.c.task_id, ran.c.digest, CanonicalDatasetTask.dataset_id)
        .correlate(page)
        .lateral("pins")
    )
    return (
        sa.select(pins.c.task_id, pins.c.task_digest, pins.c.dataset_id)
        .select_from(page)
        .join(pins, sa.true())
        .where(page.c.task_id.is_not(None))
        .subquery()
    )


def after_cursor(
    submitted_at: Any, job_id: Any, after: tuple[datetime, UUID]
) -> sa.ColumnElement[bool]:
    """Rows after *after* in the `submitted_at DESC, job_id DESC` order."""
    when, last = after
    return sa.or_(submitted_at < when, sa.and_(submitted_at == when, job_id < last))


def _order_by(
    sort: RunSort,
    order: SortOrder,
    best_reward: sa.ColumnElement[float | None],
    *,
    submitted_at: Any = JobSubmission.submitted_at,
    status: Any = JobSubmission.status,
    job_id: Any = JobSubmission.job_id,
) -> list[sa.ColumnElement[Any]]:
    """The `ORDER BY`, always ending in a total order.

    `job_id` is the tiebreaker on every sort. Ordering by a non-total order
    makes pagination drop and repeat rows -- the same reason
    `list_publications` orders by `(created_at, dataset_id)` -- and `status`
    especially is a five-value column over which ties are the normal case.

    Nulls sort last in both directions deliberately: a run with no reward yet
    is not the worst-scoring run, and a descending leaderboard that opens with
    a page of blanks is the version of this that gets reported as a bug.
    """
    columns = {
        RunSort.SUBMITTED_AT: submitted_at,
        # Postgres orders an enum by its declared order, which for `run_status`
        # is pending, running, succeeded, failed, cancelled -- lifecycle order,
        # so ascending puts what is still happening first.
        RunSort.STATUS: status,
        RunSort.REWARD: best_reward,
    }
    column = columns[sort]
    directed = column.asc() if order is SortOrder.ASC else column.desc()
    return [directed.nullslast(), job_id.desc()]


@dataclass(frozen=True, slots=True)
class RunFilters:
    """What narrows a list of runs, for `list_runs` and the stored reads alike."""

    statuses: Sequence[RunStatus] | None = None
    task_id: UUID | None = None
    all_versions: bool = False
    dataset_id: UUID | None = None
    custom_benchmark_id: UUID | None = None
    grouped: bool | None = None
    graded_only: bool = False
    agent: str | None = None
    submitted_by: str | None = None
    q: str | None = None
    since: datetime | None = None
    include_purged: bool = False


def run_conditions(
    principal: Principal | None, filters: RunFilters
) -> sa.ColumnElement[bool]:
    """Which runs `list_runs` lists *principal* under *filters*, over `JobSubmission`
    with its `Task` outer-joined."""
    conditions: list[sa.ColumnElement[bool]] = [
        JobSubmission.kind == HARBOR_RUN_KIND,
        job_visible_to(principal),
        # Another judge's grading is no run: it shows in Analyze and on the trial page.
        ~JobSubmission.adds_grade,
    ]
    if filters.graded_only:
        conditions.extend((listed_graded_run(), ~replaced_by_retry()))
    if not filters.include_purged:
        # 455: a purged run's files are gone; it is listed only when asked for.
        conditions.append(JobSubmission.purged_at.is_(None))
    if filters.statuses:
        conditions.append(JobSubmission.status.in_(list(filters.statuses)))
    if filters.task_id is not None and filters.all_versions:
        # Every version of the task: the runs a row tracks across imports.
        conditions.append(
            family_task_ids(principal, filters.task_id, JobSubmission.task_id)
        )
    elif filters.task_id is not None:
        conditions.append(JobSubmission.task_id == filters.task_id)
    if filters.submitted_by:
        # A filter, not a widening: it narrows what the predicate already
        # allows. Passing your own id is the "only mine" checkbox; passing
        # someone else's shows their runs that were already public to you, and
        # cannot show one that was not.
        conditions.append(JobSubmission.submitted_by == filters.submitted_by)
    if filters.q:
        conditions.append(text_search(filters.q))
    if filters.dataset_id is not None:
        # `dataset_run_filter` is a predicate over `tasks`, so it is wrapped in the
        # EXISTS that ties this job to its task rather than re-implemented against
        # `job_submissions`; it takes runs of every version up to the pinned one.
        conditions.append(
            sa.exists()
            .where(
                sa.and_(
                    Task.task_id == JobSubmission.task_id,
                    dataset_run_filter(filters.dataset_id),
                )
            )
            .correlate(JobSubmission)
        )
    if filters.custom_benchmark_id is not None:
        # A narrowing like `submitted_by`: the router has proved ownership and
        # `job_visible_to` above still decides which member runs are readable.
        conditions.append(
            JobSubmission.task_id.in_(
                sa.select(CustomBenchmarkTask.task_id).where(
                    CustomBenchmarkTask.benchmark_id == filters.custom_benchmark_id
                )
            )
        )
    if filters.grouped is not None:
        grouped_child = (
            sa.exists()
            .where(RunGroupAttemptExecution.job_id == JobSubmission.job_id)
            .correlate(JobSubmission)
        )
        conditions.append(grouped_child if filters.grouped else ~grouped_child)
    if filters.agent:
        conditions.append(agent_filter(filters.agent))
    if filters.since is not None:
        conditions.append(JobSubmission.submitted_at >= filters.since)
    return sa.and_(*conditions)


async def list_runs(
    session: AsyncSession,
    principal: Principal | None,
    filters: RunFilters | None = None,
    *,
    sort: RunSort = RunSort.SUBMITTED_AT,
    order: SortOrder = SortOrder.DESC,
    limit: int,
    offset: int,
    after: tuple[datetime, UUID] | None = None,
) -> tuple[list[RunRow], int]:
    """Select an authorized page before loading its scores and benchmark membership."""
    where = run_conditions(principal, filters or RunFilters())

    def filtered(statement: sa.Select[Any]) -> sa.Select[Any]:
        """Apply the same visibility and search predicate to counts and pages."""
        return (
            statement.select_from(JobSubmission)
            .outerjoin(Task, Task.task_id == JobSubmission.task_id)
            .where(where)
        )

    total = await session.scalar(filtered(sa.select(sa.func.count())))
    page = filtered(sa.select(JobSubmission.job_id, JobSubmission.task_id))
    if after is not None:
        page = page.where(
            after_cursor(JobSubmission.submitted_at, JobSubmission.job_id, after)
        )
    sort_reward: sa.ColumnElement[Any] = sa.null()
    if sort is RunSort.REWARD:
        ranking_rewards = best_reward_summary()
        sort_reward = ranking_rewards.c.best_reward
        page = page.outerjoin(
            ranking_rewards, ranking_rewards.c.job_id == JobSubmission.job_id
        )
    candidates = (
        page.order_by(*_order_by(sort, order, sort_reward))
        .limit(limit)
        .offset(offset)
        .cte("run_page")
        .prefix_with("MATERIALIZED")
    )
    statement, best_reward = _seed_statement(candidates, principal)
    fetched = (
        await session.execute(statement.order_by(*_order_by(sort, order, best_reward)))
    ).all()
    return await _hydrate_run_rows(session, _seeds(fetched), principal), total or 0


def _seed_statement(
    page: Any, principal: Principal | None
) -> tuple[sa.Select[Any], sa.ColumnElement[float | None]]:
    """Each run *page* names (by `job_id` and `task_id`) with its stats, task, canonical
    dataset and stored grade, and the grade column to sort on."""
    membership = _membership(sa.select(page.c.task_id))
    reward_summary = best_reward_summary(sa.select(page.c.job_id))
    statement = (
        sa.select(
            JobSubmission,
            Job,
            Task,
            Dataset,
            reward_summary.c.best_reward,
            _retry_execution_access(principal),
            reward_summary.c.solved,
        )
        .select_from(page)
        .join(JobSubmission, JobSubmission.job_id == page.c.job_id)
        .outerjoin(Job, Job.job_id == JobSubmission.job_id)
        .outerjoin(Task, Task.task_id == JobSubmission.task_id)
        .outerjoin(
            membership,
            sa.and_(
                membership.c.task_id == Task.task_id,
                membership.c.task_digest == Task.digest,
            ),
        )
        .outerjoin(Dataset, Dataset.dataset_id == membership.c.dataset_id)
        .outerjoin(reward_summary, reward_summary.c.job_id == JobSubmission.job_id)
    )
    return statement, reward_summary.c.best_reward


def _seeds(fetched: Sequence[sa.Row[Any]]) -> list[RunRowSeed]:
    """The seed of each row `_seed_statement` fetched, in order."""
    return [
        RunRowSeed(
            job=row[0],
            stats=row[1],
            task=row[2],
            dataset=row[3],
            best_reward=row[4],
            can_retry_agent=bool(row[5]),
            solved=row[6],
        )
        for row in fetched
    ]


#: The job columns a run read can use; asks share this set. `imported_history` is loaded
#: beside it: later only `task_history._fill_version` changes what shows, and it asks.
RUN_JOB_COLUMNS = (
    JobSubmission.job_id,
    JobSubmission.kind,
    JobSubmission.status,
    JobSubmission.environment,
    JobSubmission.external_ref,
    JobSubmission.wait_reason,
    JobSubmission.terminal_status,
    JobSubmission.cancel_requested_at,
    JobSubmission.task_id,
    JobSubmission.harbor_job_config,
    JobSubmission.submitted_by,
    JobSubmission.submitted_at,
    JobSubmission.started_at,
    JobSubmission.finished_at,
    JobSubmission.purged_at,
    JobSubmission.attempts,
    JobSubmission.last_error,
    JobSubmission.failure_stage,
    JobSubmission.failure_reason,
    JobSubmission.failure_retryable,
    JobSubmission.retry_of_job_id,
    JobSubmission.retry_of_trial_id,
    JobSubmission.estimated_usd,
)

#: The columns the projection reads off each joined row; unlisted reads raise.
_PROJECTED = (
    sa.orm.load_only(*RUN_JOB_COLUMNS, JobSubmission.imported_history, raiseload=True),
    sa.orm.load_only(
        Job.job_id,
        Job.harbor_payload,
        Job.cost_usd,
        Job.n_input_tokens,
        Job.n_cache_tokens,
        Job.n_output_tokens,
        Job.n_total_trials,
        Job.n_completed_trials,
        Job.n_errored_trials,
        Job.n_running_trials,
        Job.n_pending_trials,
        Job.n_cancelled_trials,
        raiseload=True,
    ),
    sa.orm.load_only(
        Task.task_id,
        Task.org,
        Task.name,
        Task.version,
        Task.title,
        Task.visibility,
        raiseload=True,
    ),
    sa.orm.load_only(Dataset.dataset_id, Dataset.name, raiseload=True),
    sa.orm.selectinload(JobSubmission.env),
    sa.orm.raiseload("*"),
)


async def visitor_run_rows(
    session: AsyncSession, job_ids: Sequence[UUID]
) -> list[RunRow]:
    """The listed runs among *job_ids* in a visitor's shape, private and purged too:
    only the row rebuild calls it, and readers reach a stored row through its keys."""
    page = (
        sa.select(JobSubmission.job_id, JobSubmission.task_id)
        .where(
            JobSubmission.job_id
            == sa.any_(sa.literal(list(job_ids), sa.ARRAY(sa.Uuid))),
            JobSubmission.kind == HARBOR_RUN_KIND,
            ~JobSubmission.adds_grade,
        )
        .cte("asked_runs")
    )
    statement, _best_reward = _seed_statement(page, None)
    # Review of 2a: this was said to leave objects the session already holds raising on
    # columns outside the projection; it does not (STA-107 deleted the test that
    # held that).
    fetched = (
        await session.execute(
            statement.options(*_PROJECTED).execution_options(populate_existing=True)
        )
    ).all()
    return await _hydrate_run_rows(session, _seeds(fetched), None, all_trials=True)


async def live_run_reads(
    session: AsyncSession,
    principal: Principal | None,
    job_ids: Sequence[UUID],
    listed: sa.ColumnElement[bool],
) -> dict[UUID, RunRead]:
    """The runs among *job_ids* the *listed* rule still lists, as `list_runs` reads
    them for *principal*, for stored rows the reader cannot use."""
    page = (
        sa.select(JobSubmission.job_id, JobSubmission.task_id)
        .outerjoin(Task, Task.task_id == JobSubmission.task_id)
        .where(JobSubmission.job_id == sa.any_(uuid_array(job_ids)), listed)
        .cte("live_runs")
    )
    statement, _best_reward = _seed_statement(page, principal)
    fetched = (await session.execute(statement)).all()
    rows = await _hydrate_run_rows(session, _seeds(fetched), principal)
    return {row.job.job_id: run_read(row, principal) for row in rows}


async def retry_access(
    session: AsyncSession, principal: Principal, job_ids: Sequence[UUID]
) -> set[UUID]:
    """The runs among *job_ids* whose agent *principal* may retry (`can_retry_agent`),
    the one field no stored row holds."""
    allowed = await session.scalars(
        sa.select(JobSubmission.job_id)
        .outerjoin(Task, Task.task_id == JobSubmission.task_id)
        .where(
            JobSubmission.job_id == sa.any_(uuid_array(job_ids)),
            _retry_execution_access(principal),
        )
    )
    return set(allowed)


def graded_run_conditions(principal: Principal | None) -> sa.ColumnElement[bool]:
    """Which runs a task's graded history (`list_graded_runs_by_tasks`) lists for
    *principal*: graded or imported, not replaced by a retry, not purged."""
    return sa.and_(
        JobSubmission.kind == HARBOR_RUN_KIND,
        job_visible_to(principal),
        listed_graded_run(),
        ~replaced_by_retry(),
        JobSubmission.purged_at.is_(None),
    )


def _graded_runs_by_tasks_statement(
    principal: Principal,
    *,
    task_ids: Sequence[UUID],
    limit: int,
    offset: int = 0,
) -> Select:
    """Materialize completion checks once, then take each task's bounded page."""
    requested_tasks = (
        sa.values(
            sa.column("task_id", sa.Uuid),
            name="requested_tasks",
        )
        .data([(task_id,) for task_id in task_ids])
        .alias()
    )
    # Each requested task the caller can see, by its org/name: a row lists the runs
    # of every version, and a hidden id never names the task it belongs to.
    seeds = (
        sa.select(
            requested_tasks.c.task_id.label("requested_id"),
            Task.org.label("org"),
            Task.name.label("name"),
        )
        .join(Task, Task.task_id == requested_tasks.c.task_id)
        .where(visible_to(principal))
        .cte("requested_families")
    )
    # One family's runs are read once, however many of its versions were asked for.
    families = sa.select(seeds.c.org, seeds.c.name).distinct().subquery()
    all_families = run_family("ran")
    ran = (
        sa.select(all_families.c.task_id, all_families.c.org, all_families.c.name)
        .join(
            families,
            sa.and_(
                families.c.org == all_families.c.org,
                families.c.name == all_families.c.name,
            ),
        )
        .cte("requested_run_families")
        .prefix_with("MATERIALIZED")
    )
    eligible_runs = (
        sa.select(
            JobSubmission.job_id.label("job_id"),
            ran.c.org.label("org"),
            ran.c.name.label("name"),
            JobSubmission.submitted_at.label("submitted_at"),
        )
        .select_from(JobSubmission)
        .join(ran, ran.c.task_id == JobSubmission.task_id)
        .where(graded_run_conditions(principal))
        .cte("eligible_runs")
        .prefix_with("MATERIALIZED")
    )
    # Offset paging was verified with retained benchmark runs in the app;
    # the owner requires real-data QA rather than synthetic regression tests.
    candidates = (
        sa.select(eligible_runs.c.job_id)
        .where(eligible_runs.c.org == seeds.c.org, eligible_runs.c.name == seeds.c.name)
        .order_by(
            eligible_runs.c.submitted_at.desc().nullslast(),
            eligible_runs.c.job_id.desc(),
        )
        .limit(limit + 1)
        .offset(offset)
        .correlate(seeds)
        .lateral("candidate_runs")
    )
    candidate_jobs = (
        sa.select(
            seeds.c.requested_id.label("task_id"),
            candidates.c.job_id,
        )
        .select_from(seeds)
        .join(candidates, sa.true())
        .cte("candidate_jobs")
    )
    membership = _membership(
        sa.select(JobSubmission.task_id).where(
            JobSubmission.job_id.in_(sa.select(candidate_jobs.c.job_id))
        )
    )
    reward_summary = best_reward_summary(sa.select(candidate_jobs.c.job_id))
    statement = (
        sa.select(
            JobSubmission,
            Job,
            Task,
            Dataset,
            reward_summary.c.best_reward,
            candidate_jobs.c.task_id,
            _retry_execution_access(principal),
            reward_summary.c.solved,
        )
        .select_from(candidate_jobs)
        .join(JobSubmission, JobSubmission.job_id == candidate_jobs.c.job_id)
        .outerjoin(Job, Job.job_id == JobSubmission.job_id)
        .outerjoin(Task, Task.task_id == JobSubmission.task_id)
        .outerjoin(
            membership,
            sa.and_(
                membership.c.task_id == Task.task_id,
                membership.c.task_digest == Task.digest,
            ),
        )
        .outerjoin(Dataset, Dataset.dataset_id == membership.c.dataset_id)
        .outerjoin(reward_summary, reward_summary.c.job_id == JobSubmission.job_id)
        .order_by(
            candidate_jobs.c.task_id,
            JobSubmission.submitted_at.desc().nullslast(),
            JobSubmission.job_id.desc(),
        )
        .options(
            sa.orm.load_only(
                *RUN_JOB_COLUMNS, JobSubmission.imported_history, raiseload=True
            ),
            sa.orm.selectinload(JobSubmission.env),
            sa.orm.noload(JobSubmission.credentials),
            sa.orm.noload(JobSubmission.model_route),
            sa.orm.noload(JobSubmission.gateway_route),
            sa.orm.noload(JobSubmission.sandbox_images),
            sa.orm.noload(JobSubmission.provider_phases),
        )
    )
    return statement


async def list_graded_runs_by_tasks(
    session: AsyncSession,
    principal: Principal,
    *,
    task_ids: Sequence[UUID],
    limit: int,
    offset: int = 0,
) -> dict[UUID, tuple[list[RunRow], bool]]:
    """The newest graded or imported runs per task in one bounded query."""
    requested = list(task_ids)
    if not requested:
        return {}

    statement = _graded_runs_by_tasks_statement(
        principal,
        task_ids=requested,
        limit=limit,
        offset=offset,
    )
    fetched = (await session.execute(statement)).all()
    grouped: dict[UUID, list[RunRowSeed]] = {task_id: [] for task_id in requested}
    for row in fetched:
        job, stats, task, dataset, best_reward, task_id, can_retry_agent, solved = row
        grouped[task_id].append(
            RunRowSeed(
                job=job,
                stats=stats,
                task=task,
                dataset=dataset,
                best_reward=best_reward,
                can_retry_agent=bool(can_retry_agent),
                solved=solved,
            )
        )

    selected = [row for task_id in requested for row in grouped[task_id][:limit]]
    hydrated = iter(await _hydrate_run_rows(session, selected, principal))
    result: dict[UUID, tuple[list[RunRow], bool]] = {}
    for task_id in requested:
        count = min(len(grouped[task_id]), limit)
        result[task_id] = (
            [next(hydrated) for _ in range(count)],
            len(grouped[task_id]) > limit,
        )
    return result


def _trial_reasoning_efforts(
    *,
    harness: object,
    retained: object,
    kwargs: object,
    seats: Any,
    configured: object = None,
) -> tuple[str, ...]:
    """A team's own agents. A harness with an effort of its own: validated retained
    efforts, then evaluated identity and agent kwargs. A control run has none."""
    if seats or harness == TEAM_HARNESS:
        # Ingest keeps a team's logged levels only as each agent's own CLI names them.
        return tuple(team_levels(seats, retained))
    if not has_own_effort(harness):
        return ()
    efforts = [
        accepted
        for value in (retained if isinstance(retained, list) else [])
        if (accepted := explicit_reasoning_effort(harness=harness, value=value))
        is not None
    ]
    fallback = explicit_reasoning_effort(harness=harness, value=configured)
    fallback = fallback or public_reasoning_effort(harness=harness, kwargs=kwargs)
    return tuple(dict.fromkeys(efforts or ([fallback] if fallback else [])))


def _measured_trial_cost() -> sa.ColumnElement[float | None]:
    """Positive historical costs are measured; zero needs explicit ATIF authority."""
    return sa.case(
        (
            sa.or_(
                Trial.cost_usd > 0,
                Trial.cost_measurement_source
                == CostMeasurementSource.ATIF_FINAL_METRICS,
            ),
            Trial.cost_usd,
        ),
        else_=None,
    )


def viewer_trial_clause(principal: QueryViewer | None) -> sa.ColumnElement[bool]:
    """The trials a run read shows *principal*; a visitor sees those of public tasks."""
    return trial_visible_to(principal) if principal else public_task_trial_clause()


def _trial_summary_columns(job: Any) -> tuple[Any, ...]:
    """Projected trial and owning-job columns shared by every summary read path."""
    return (
        Trial.trial_id,
        Trial.started_at,
        Trial.finished_at,
        Trial.agent_name,
        Trial.agent_version,
        Trial.model_name,
        _measured_trial_cost().label("cost_usd"),
        Trial.n_input_tokens,
        Trial.n_cache_tokens,
        Trial.n_output_tokens,
        Trial.harbor_payload[RETAINED_METRICS_KEY].label("metrics"),
        Trial.harbor_payload[RETAINED_REASONING_EFFORTS_KEY].label("efforts"),
        Trial.harbor_payload["config"]["agent"]["kwargs"].label("kwargs"),
        TEAM_SEATS.label("team_seats"),
        Trial.evaluation_config["reasoning_effort"].astext.label("configured_effort"),
        Trial.evaluation_config_digest,
        job.imported_history,
        job.retry_of_trial_id,
        job.status,
    )


def _trial_summary_read(row: Any) -> RunTrialSummaryRead:
    """Decode one projected trial-summary row into the public summary schema."""
    metrics = retained_metrics_read(
        row.metrics if isinstance(row.metrics, dict) else None
    )
    return RunTrialSummaryRead(
        started_at=row.started_at,
        finished_at=row.finished_at,
        agent=row.agent_name,
        agent_version=row.agent_version,
        model=row.model_name,
        reasoning_efforts=list(
            _trial_reasoning_efforts(
                harness=row.agent_name,
                retained=row.efforts,
                kwargs=row.kwargs,
                seats=row.team_seats,
                configured=row.configured_effort,
            )
        ),
        n_input_tokens=row.n_input_tokens,
        n_cache_tokens=row.n_cache_tokens,
        n_output_tokens=row.n_output_tokens,
        cost_usd=row.cost_usd,
        retained_metrics=metrics,
        imported=imported_run_read(
            row, row.trial_id, row.model_name, row.evaluation_config_digest
        ),
    )


def _direct_trial_summary_grant(
    viewer: QueryViewer, job: Any
) -> sa.ColumnElement[bool]:
    """Own, public-task, or direct shared-group grant needing no lineage walk."""
    public = public_task_trial_clause()
    plain = sa.and_(
        sa.or_(Trial.submitted_by == viewer.user_id, public),
        sa.or_(
            job.submitted_by == viewer.user_id,
            sa.and_(job.task_id == Trial.task_id, public),
        ),
    )
    direct_group = (
        sa.select(1)
        .select_from(RunGroupJob)
        .join(RunGroup, RunGroupJob.group_id == RunGroup.group_id)
        .where(RunGroupJob.job_id == Trial.job_id, shared_group(viewer))
        .correlate(Trial)
        .exists()
    )
    return sa.or_(plain, direct_group)


def _visible_summaries_query(viewer: QueryViewer | None) -> sa.Select[Any]:
    """The bound trials' summaries an admin or visitor reads, which need no lineage."""
    # An alias: the visibility rules below query `job_submissions` themselves.
    job = sa.orm.aliased(JobSubmission)
    return (
        sa.select(*_trial_summary_columns(job))
        .join(job, job.job_id == Trial.job_id)
        .where(
            Trial.trial_id == sa.any_(bound_ids("trial_ids")),
            Trial.job_id.in_(
                sa.select(JobSubmission.job_id).where(
                    JobSubmission.kind == HARBOR_RUN_KIND,
                    JobSubmission.purged_at.is_(None),
                    job_visible_to(viewer),
                )
            ),
            authoritative_trial(Trial),
            viewer_trial_clause(viewer),
        )
    )


def _direct_summaries_query(viewer: QueryViewer) -> sa.Select[Any]:
    """The bound trials' summaries a direct grant opens, with a NULL row for each trial
    only the lineage and organization rules can settle."""
    checked_job = sa.orm.aliased(JobSubmission)
    checked = (
        sa.select(
            Trial.trial_id,
            _direct_trial_summary_grant(viewer, checked_job).label("permitted"),
        )
        .join(checked_job, checked_job.job_id == Trial.job_id)
        .where(
            Trial.trial_id == sa.any_(bound_ids("trial_ids")),
            checked_job.kind == HARBOR_RUN_KIND,
            checked_job.purged_at.is_(None),
            authoritative_trial(Trial),
            trial_evidence_allowed(viewer),
        )
        .subquery()
    )
    job = sa.orm.aliased(JobSubmission)
    return (
        sa.select(*_trial_summary_columns(job))
        .select_from(checked)
        .outerjoin(
            Trial,
            sa.and_(Trial.trial_id == checked.c.trial_id, checked.c.permitted),
        )
        .outerjoin(job, job.job_id == Trial.job_id)
    )


def _scoped_summaries_query(viewer: QueryViewer) -> sa.Select[Any]:
    """The bound trials' summaries every rule opens, lineage and organization included,
    each set built for the requested trials' jobs alone."""
    ids = bound_ids("trial_ids")
    candidate_jobs = (
        sa.select(Trial.job_id.label("job_id"))
        .where(Trial.trial_id == sa.any_(ids), Trial.job_id.is_not(None))
        .distinct()
        .cte("candidate_summary_jobs")
    )
    candidates = sa.select(candidate_jobs.c.job_id)
    job = sa.orm.aliased(JobSubmission)
    return (
        sa.select(*_trial_summary_columns(job))
        .join(job, job.job_id == Trial.job_id)
        .where(
            Trial.trial_id == sa.any_(ids),
            Trial.job_id.in_(
                sa.select(JobSubmission.job_id).where(
                    JobSubmission.job_id.in_(candidates),
                    JobSubmission.kind == HARBOR_RUN_KIND,
                    job_visible_to(viewer, candidate_job_ids=candidates),
                )
            ),
            authoritative_trial(Trial),
            trial_visible_to(viewer, candidate_job_ids=candidates),
        )
    )


async def read_trial_summaries(
    session: AsyncSession, trial_ids: Sequence[UUID], principal: Principal | None
) -> dict[UUID, RunTrialSummaryRead]:
    """Read visible authoritative trial evidence for one bounded requested batch."""
    # Review: co-location keeps cost and reasoning authority shared with aggregate
    # run evidence without private cross-module dependencies or a broader refactor.
    if not trial_ids:
        return {}
    viewer = None if principal is None else BoundViewer(is_admin=principal.is_admin)
    values: dict[str, Any] = {"trial_ids": list(trial_ids)}
    if principal is not None:
        # Review finding (an admin's statement binds no `viewer_id`) shown invalid: an
        # owner-only run opens to its submitter alone, so the admin statement binds it.
        values["viewer_id"] = principal.user_id

    async def read(build: Callable[..., sa.Select[Any]]) -> list[Any]:
        """Run one reused statement with this reader's id and trials."""
        return list(await session.execute(viewer_statement(build, viewer), values))

    if viewer is None or viewer.is_admin:
        rows = await read(_visible_summaries_query)
    else:
        rows = await read(_direct_summaries_query)
        if any(row.trial_id is None for row in rows):
            rows = await read(_scoped_summaries_query)
    return {row.trial_id: _trial_summary_read(row) for row in rows}


#: The `RunRead` fields `_trial_evidence_by_job` and `best_of_trials` derive per trial.
# Review note: Zero publishes no run_list_parts.body for any DERIVED_RUN_FIELDS
# (tables/run_list_rows.py:127, zero-display-sync.md:328); non-mixed runs store
# failure_trial_id in run_list_rows.row and REST overlays parts for mixed runs.
DERIVED_RUN_FIELDS = (
    "best_reward",
    "has_dimension_scores",
    "solved",
    "evaluation_configurations",
    "evaluation_configuration_unresolved_count",
    "evaluation_configuration_unrecorded",
    "reasoning_efforts",
    "retained_metrics",
    "cost_usd",
    "failure_trial_id",
)


# Review finding (extract TrialSubsetRow/trial_subset_evidence/subset_run_read to a new
# module) shown invalid: they call private helpers here (_measured_trial_cost,
# _trial_reasoning_efforts, run_public_read), no rule caps module length, and the spec
# scopes this lane to runs.py and run_list_rows.py.
@dataclass(frozen=True, slots=True)
class TrialSubsetRow:
    """One trial's pre-loaded evidence for projecting arbitrary viewer subsets."""

    trial_id: UUID
    summary: dict[str, Any]
    efforts: tuple[str, ...]
    is_authoritative: bool
    expected_count: int | None
    config_digest: str | None
    config: EvaluationConfigurationRead | None
    unrecorded_reason: str | None
    was_scored: bool
    measured_cost: float | None


async def trial_subset_evidence(
    session: AsyncSession, job_ids: Sequence[UUID]
) -> dict[UUID, tuple[TrialSubsetRow, ...]]:
    """Load per-trial evidence once for *job_ids* so subsets project in memory."""
    if not job_ids:
        return {}
    rows = await session.execute(
        sa.select(
            Trial.job_id,
            Trial.trial_id,
            Trial.harbor_payload[RETAINED_METRICS_KEY],
            Trial.harbor_payload["agent_info"]["name"].astext,
            Trial.harbor_payload[RETAINED_REASONING_EFFORTS_KEY],
            Trial.harbor_payload["config"]["agent"]["kwargs"],
            TEAM_SEATS,
            authoritative_trial(Trial),
            Job.n_total_trials,
            Trial.evaluation_config_digest,
            Trial.evaluation_config,
            Trial.evaluation_config_unrecorded,
            leaderboard_counted_trial(Trial),
            _measured_trial_cost(),
        )
        .outerjoin(Job, Job.job_id == Trial.job_id)
        .where(Trial.job_id.in_(list(job_ids)))
        .order_by(Trial.started_at.asc().nullslast(), Trial.trial_id.asc())
    )
    by_job: dict[UUID, list[TrialSubsetRow]] = {}
    for (
        job_id,
        trial_id,
        summary,
        harness,
        trajectory_efforts,
        kwargs,
        seats,
        is_authoritative,
        expected_count,
        digest,
        document,
        reason,
        was_scored,
        measured_cost,
    ) in rows.all():
        if job_id is None:
            continue
        by_job.setdefault(job_id, []).append(
            TrialSubsetRow(
                trial_id=trial_id,
                summary=(
                    summary
                    if isinstance(summary, dict)
                    else {"missing_trajectory_inventory": True}
                ),
                efforts=_trial_reasoning_efforts(
                    harness=harness,
                    retained=trajectory_efforts,
                    kwargs=kwargs,
                    seats=seats,
                ),
                is_authoritative=bool(is_authoritative),
                expected_count=expected_count,
                config_digest=digest,
                config=public_evaluation_configuration(digest, document),
                unrecorded_reason=reason,
                was_scored=bool(was_scored),
                measured_cost=(
                    float(measured_cost) if measured_cost is not None else None
                ),
            )
        )
    return {job_id: tuple(items) for job_id, items in by_job.items()}


def subset_run_read(
    row: RunRow,
    trial_ids: Sequence[UUID],
    grades: Mapping[UUID, TrialGradeSummary],
    trials: Sequence[TrialSubsetRow],
) -> dict[str, Any]:
    """Trial-derived `RunRead` fields of *row* computed in memory over *trial_ids*."""
    allowed = set(trial_ids)
    visible = [t for t in trials if t.trial_id in allowed]
    hidden_count = len(trials) - len(visible)
    auth_ids = [t for t in row.trial_ids if t in allowed]
    best, solved = (
        (row.best_reward, row.solved)
        if len(auth_ids) == len(row.trial_ids) or row.best_reward is None
        else best_of_trials(auth_ids, grades)
    )
    efforts: list[str] = []
    for t in visible:
        if t.is_authoritative:
            for effort in t.efforts:
                if effort not in efforts:
                    efforts.append(effort)
    configs: dict[str, EvaluationConfigurationRead] = {}
    unresolved = 0
    unrecorded: dict[str | None, int] = {}
    for t in sorted(
        (t for t in visible if t.is_authoritative),
        key=lambda t: (t.config_digest is None, t.config_digest or ""),
    ):
        if t.config is None:
            unresolved += 1
            if t.was_scored and t.config_digest is None:
                unrecorded[t.unrecorded_reason] = (
                    unrecorded.get(t.unrecorded_reason, 0) + 1
                )
        else:
            configs.setdefault(t.config.digest, t.config)
    expected = trials[0].expected_count if trials else None
    combined = (
        combine_trial_summaries(
            [t.summary for t in visible],
            expected - hidden_count if expected is not None else None,
        )
        if visible
        else None
    )
    retained = (
        row.stats.harbor_payload[RETAINED_METRICS_KEY]
        if visible
        and hidden_count == 0
        and row.stats is not None
        and isinstance(row.stats.harbor_payload, dict)
        and isinstance(row.stats.harbor_payload.get(RETAINED_METRICS_KEY), dict)
        else combined
    )
    cost = (
        sum(t.measured_cost for t in visible if t.measured_cost is not None)
        if expected is not None
        and len(trials) == expected
        and visible
        and all(t.measured_cost is not None for t in visible)
        else None
    )
    subset = replace(
        row,
        best_reward=best,
        has_dimension_scores=_has_dimension_scores(auth_ids, grades),
        solved=solved,
        evaluation_configurations=tuple(configs.values()),
        evaluation_configuration_unresolved_count=unresolved,
        evaluation_configuration_unrecorded=tuple(
            UnrecordedReasonCountRead.listed(unrecorded)
        ),
        retained_metrics=retained,
        retained_cost_usd=cost,
        failure_trial_id=(
            row.failure_trial_id if row.failure_trial_id in allowed else None
        ),
        reasoning_efforts=(
            tuple(efforts)
            if efforts
            else tuple(config_reasoning_efforts(row.job.harbor_job_config))
        ),
    )
    dumped = run_public_read(subset).model_dump(mode="json")
    return {name: dumped[name] for name in DERIVED_RUN_FIELDS}


def _visible_failure_trial_id(
    job: JobSubmission,
    evidence: _PageTrialProjections,
    *,
    all_trials: bool,
) -> UUID | None:
    """Correlate a failed job's error to its trial when visible to the viewer."""
    if not (job.last_error or job.failure_stage or job.failure_reason):
        return None
    matched = matching_failure_trial(
        evidence.failure_evidence.get(job.job_id, ()), job.last_error
    )
    if matched is None:
        return None
    if all_trials or matched in evidence.visible_trials.get(job.job_id, ()):
        return matched
    return None


async def _imported_by_job(
    session: AsyncSession, fetched: Sequence[RunRowSeed]
) -> dict[UUID, ImportedRunRead]:
    """Each import's facts, read with its trial even when a regrade superseded it; a
    page of hosted runs reads nothing."""
    jobs = {
        row.job.job_id: row.job
        for row in fetched
        if row.job.imported_history is not None
    }
    if not jobs:
        return {}
    rows = await session.execute(
        sa.select(
            Trial.job_id,
            Trial.trial_id,
            Trial.model_name,
            Trial.evaluation_config_digest,
        ).where(Trial.job_id == sa.any_(uuid_array(jobs)))
    )
    reads = {
        job_id: imported_run_read(jobs[job_id], trial_id, model_name, digest)
        for job_id, trial_id, model_name, digest in rows
        if job_id is not None
    }
    return {job_id: read for job_id, read in reads.items() if read is not None}


async def _hydrate_run_rows(
    session: AsyncSession,
    fetched: Sequence[RunRowSeed],
    principal: Principal | None,
    *,
    all_trials: bool = False,
) -> list[RunRow]:
    """Attach bounded trial/config/replacement projections to selected jobs."""
    job_ids = [row.job.job_id for row in fetched]
    # Review note: `is not None` is the #3117 gate, unchanged by the helper move.
    # An empty `last_error` still skips correlation in `_visible_failure_trial_id`.
    failed_job_ids = frozenset(
        row.job.job_id
        for row in fetched
        if row.job.last_error is not None
        or row.job.failure_stage is not None
        or row.job.failure_reason is not None
    )
    visible = None if all_trials else viewer_trial_clause(principal)
    evidence = await _trial_evidence_by_job(
        session, job_ids, visible, failed_job_ids=failed_job_ids
    )
    readable_trial_ids = (
        [t for ids in evidence.trials.values() for t in ids]
        if all_trials
        else (
            await session.scalars(
                sa.select(Trial.trial_id).where(
                    Trial.job_id.in_(job_ids),
                    authoritative_trial(Trial),
                    viewer_trial_clause(principal),
                )
            )
        ).all()
    )
    readable = set(readable_trial_ids)
    grades = await trial_grade_summaries(session, readable_trial_ids)
    replacements = await _replacements_by_job(session, job_ids)
    frozen_models = await _frozen_models_by_job(session, job_ids)
    preferences = await run_preferences(session, principal, job_ids)
    imports = await _imported_by_job(session, fetched)
    return [
        RunRow(
            job=row.job,
            stats=row.stats,
            task=row.task,
            dataset=row.dataset,
            # Review finding (reward sort uses JobOutcome/RunListRow.best_reward) shown
            # invalid: sort=reward orders the SQL page before per-viewer hydration (one
            # stored row per run, no per-viewer sort index; 0 prod runs affected).
            best_reward=best_reward,
            can_retry_agent=row.can_retry_agent,
            solved=solved,
            human_preference=preferences.get(row.job.job_id),
            failure_trial_id=_visible_failure_trial_id(
                row.job, evidence, all_trials=all_trials
            ),
            trial_ids=trial_ids,
            has_dimension_scores=_has_dimension_scores(trial_ids, grades),
            trial_rewards={
                trial_id: grades[trial_id].display_reward
                for trial_id in trial_ids
                if trial_id in grades
            },
            evaluation_configurations=evidence.evaluation_configs.get(
                row.job.job_id, ()
            ),
            evaluation_configuration_unresolved_count=evidence.unresolved_configs.get(
                row.job.job_id, 0
            ),
            evaluation_configuration_unrecorded=tuple(
                UnrecordedReasonCountRead.listed(
                    evidence.unrecorded_reasons.get(row.job.job_id, {})
                )
            ),
            retained_metrics=(
                row.stats.harbor_payload[RETAINED_METRICS_KEY]
                if row.job.job_id not in evidence.has_hidden
                and row.stats is not None
                and isinstance(row.stats.harbor_payload, dict)
                and isinstance(row.stats.harbor_payload.get(RETAINED_METRICS_KEY), dict)
                else evidence.retained_summaries.get(row.job.job_id)
            ),
            retained_cost_usd=evidence.retained_costs.get(row.job.job_id),
            reasoning_efforts=(
                evidence.observed_efforts[row.job.job_id]
                if row.job.job_id in evidence.observed_efforts
                else tuple(config_reasoning_efforts(row.job.harbor_job_config))
            ),
            replaced_by_job_id=(
                replacements[row.job.job_id][0]
                if row.job.job_id in replacements
                else None
            ),
            replaced_by_job_status=(
                replacements[row.job.job_id][1]
                if row.job.job_id in replacements
                else None
            ),
            model_quantization=frozen_models.get(row.job.job_id, _NO_ROUTE)[0],
            model_reasoning=frozen_models.get(row.job.job_id, _NO_ROUTE)[1],
            model_sampling=frozen_models.get(row.job.job_id, _NO_ROUTE)[2],
            model_load_settings=frozen_models.get(row.job.job_id, _NO_ROUTE)[3],
            model_parallel_slots=frozen_models.get(row.job.job_id, _NO_ROUTE)[4],
            imported=imports.get(row.job.job_id),
        )
        for row in fetched
        for trial_ids in (evidence.trials.get(row.job.job_id, ()),)
        for best_reward, solved in (
            (row.best_reward, row.solved)
            if all_trials
            or row.best_reward is None
            or all(t in readable for t in trial_ids)
            else best_of_trials(trial_ids, grades),
        )
    ]


#: A job whose route froze nothing for its model.
_NO_ROUTE: tuple[None, None, None, None, None] = (None, None, None, None, None)

type _FrozenModel = tuple[
    str | None,
    SelfHostedReasoningRead,
    SamplingValues | None,
    LoadSettingValues | None,
    int | None,
]

#: Route facts used by run reads and their asks.
RUN_GATEWAY_COLUMNS = (
    JobGatewayRoute.job_id,
    JobGatewayRoute.entry_model,
    JobGatewayRoute.model_quantization,
    JobGatewayRoute.model_supports_reasoning,
    JobGatewayRoute.model_default_reasoning_effort,
    JobGatewayRoute.model_parallel_slots,
    *load_setting_columns(JobGatewayRoute, "model_load_"),
    *sampling_columns(JobGatewayRoute, "model_sampling_"),
)


async def _frozen_models_by_job(
    session: AsyncSession, job_ids: Sequence[UUID]
) -> dict[UUID, _FrozenModel]:
    """The quant, reasoning, sampling, load settings and lanes each self-hosted job
    froze on its route, and the reasoning a catalog route froze."""
    if not job_ids:
        return {}
    rows = await session.execute(
        sa.select(*RUN_GATEWAY_COLUMNS).where(JobGatewayRoute.job_id.in_(job_ids))
    )
    frozen_models: dict[UUID, _FrozenModel] = {}
    for job_id, entry, quantization, supports, default, lanes, *frozen in rows:
        reasoning = SelfHostedReasoningRead(supports=supports, default_effort=default)
        if is_self_hosted_alias(entry):
            frozen_models[job_id] = (
                quantization,
                reasoning,
                sampling_from(frozen[len(LOAD_SETTINGS) :]),
                load_settings_from(frozen[: len(LOAD_SETTINGS)]),
                lanes,
            )
        elif supports is not None:
            # A catalog route freezes only its reasoning: the provider's default effort.
            frozen_models[job_id] = (None, reasoning, None, None, None)
    return frozen_models


async def retained_trial_cost_totals(
    session: AsyncSession,
    job_ids: Sequence[UUID],
    visible: sa.ColumnElement[bool] | None = None,
) -> dict[UUID, float]:
    """Measured spend from visible trials in a complete per-job execution inventory."""
    if not job_ids:
        return {}
    measured = _measured_trial_cost()
    shown = measured if visible is None else sa.case((visible, measured))
    visible_trials = (
        sa.func.count(Trial.trial_id)
        if visible is None
        else sa.func.count(Trial.trial_id).filter(visible)
    )
    rows = await session.execute(
        sa.select(Trial.job_id, sa.func.sum(shown))
        .join(Job, Job.job_id == Trial.job_id)
        .where(Trial.job_id == sa.any_(uuid_array(job_ids)))
        .group_by(Trial.job_id, Job.n_total_trials)
        .having(
            sa.func.count(Trial.trial_id) == Job.n_total_trials,
            visible_trials > 0,
            sa.func.count(shown) == visible_trials,
        )
    )
    return {job_id: float(cost) for job_id, cost in rows.all()}


def public_evaluation_configuration(
    digest: str | None, document: object
) -> EvaluationConfigurationRead | None:
    """A trial's configuration as every viewer of its run reads it, under its public
    digest; None when the trial recorded no valid configuration."""
    if digest is None or not isinstance(document, dict):
        return None
    try:
        configuration = EvaluationConfigurationRead.model_validate(
            {"digest": digest, **document}
        )
    except ValidationError:
        return None
    public_document = configuration.model_dump(mode="json", exclude={"digest"})
    # A run's configurations are read by everyone who may see the run.
    load_settings = published_load_settings(public_document["model_load_settings"])
    public_document["model_load_settings"] = load_settings or None
    for frozen_key in ("model_parameters", "model_load_settings"):
        # Only a self-hosted run froze any; absent keeps other digests as they were.
        if public_document[frozen_key] is None:
            del public_document[frozen_key]
    return configuration.model_copy(
        update={
            "digest": public_evaluation_configuration_digest(public_document),
            "model_load_settings": load_settings or None,
        }
    )


@dataclass(frozen=True, slots=True)
class _PageTrialProjections:
    """A page's per-job trial projections, read by name so a later field cannot be
    unpacked into another's place."""

    trials: dict[UUID, tuple[UUID, ...]] = dataclass_field(default_factory=dict)
    evaluation_configs: dict[UUID, tuple[EvaluationConfigurationRead, ...]] = (
        dataclass_field(default_factory=dict)
    )
    unresolved_configs: dict[UUID, int] = dataclass_field(default_factory=dict)
    unrecorded_reasons: dict[UUID, dict[str | None, int]] = dataclass_field(
        default_factory=dict
    )
    observed_efforts: dict[UUID, tuple[str, ...]] = dataclass_field(
        default_factory=dict
    )
    retained_costs: dict[UUID, float] = dataclass_field(default_factory=dict)
    retained_summaries: dict[UUID, dict[str, Any]] = dataclass_field(
        default_factory=dict
    )
    has_hidden: frozenset[UUID] = frozenset()
    failure_evidence: dict[UUID, tuple[FailureTrialEvidence, ...]] = dataclass_field(
        default_factory=dict
    )
    visible_trials: dict[UUID, frozenset[UUID]] = dataclass_field(default_factory=dict)


async def _trial_evidence_by_job(
    session: AsyncSession,
    job_ids: Sequence[UUID],
    visible: sa.ColumnElement[bool] | None = None,
    *,
    failed_job_ids: frozenset[UUID] = frozenset(),
) -> _PageTrialProjections:
    """Batch authoritative grade/config IDs apart from visible receipt usage, counting
    scored record-less trials by reason; a page does no per-row disk or network work."""
    if not job_ids:
        return _PageTrialProjections()
    is_visible = (sa.true() if visible is None else visible).label("is_visible")
    if failed_job_ids:
        failed_in = Trial.job_id.in_(sorted(failed_job_ids))
        attempt_col, exc_type_col, exc_msg_col = failure_evidence_columns()
        failure_cols: tuple[Any, Any, Any] = (
            sa.case((failed_in, attempt_col), else_=sa.null()).label(
                "attempt_failure_message"
            ),
            sa.case((failed_in, exc_type_col), else_=sa.null()).label("exception_type"),
            sa.case((failed_in, exc_msg_col), else_=sa.null()).label(
                "exception_message"
            ),
        )
    else:
        failure_cols = (
            sa.null().label("attempt_failure_message"),
            sa.null().label("exception_type"),
            sa.null().label("exception_message"),
        )
    trial_rows = await session.execute(
        sa.select(
            Trial.job_id,
            Trial.trial_id,
            Trial.harbor_payload[RETAINED_METRICS_KEY],
            Trial.harbor_payload["agent_info"]["name"].astext.label("observed_harness"),
            Trial.harbor_payload[RETAINED_REASONING_EFFORTS_KEY].label(
                "trajectory_efforts"
            ),
            Trial.harbor_payload["config"]["agent"]["kwargs"].label(
                "observed_agent_kwargs"
            ),
            TEAM_SEATS.label("team_seats"),
            authoritative_trial(Trial).label("is_authoritative"),
            Job.n_total_trials,
            is_visible,
            *failure_cols,
        )
        .outerjoin(Job, Job.job_id == Trial.job_id)
        .where(Trial.job_id.in_(list(job_ids)))
        .order_by(Trial.started_at.asc().nullslast(), Trial.trial_id.asc())
    )
    trials: dict[UUID, list[UUID]] = {}
    observed_efforts: dict[UUID, list[str]] = {}
    summaries: dict[UUID, list[dict[str, Any]]] = {}
    expected_counts: dict[UUID, int | None] = {}
    hidden_counts: dict[UUID, int] = {}
    failure_evidence: dict[UUID, list[FailureTrialEvidence]] = {}
    visible_trials: dict[UUID, set[UUID]] = {}
    for (
        job_id,
        trial_id,
        summary,
        observed_harness,
        trajectory_efforts,
        observed_agent_kwargs,
        team_seats,
        is_authoritative,
        expected_count,
        can_read,
        attempt_message,
        exception_type,
        exception_message,
    ) in trial_rows.all():
        if job_id is not None:
            expected_counts[job_id] = expected_count
            if job_id in failed_job_ids:
                failure_evidence.setdefault(job_id, []).append(
                    FailureTrialEvidence(
                        trial_id, attempt_message, exception_type, exception_message
                    )
                )
            if is_authoritative:
                trials.setdefault(job_id, []).append(trial_id)
            if not can_read:
                hidden_counts[job_id] = hidden_counts.get(job_id, 0) + 1
                continue
            visible_trials.setdefault(job_id, set()).add(trial_id)
            summaries.setdefault(job_id, []).append(
                summary
                if isinstance(summary, dict)
                else {"missing_trajectory_inventory": True}
            )
            if not is_authoritative:
                continue
            for effort in _trial_reasoning_efforts(
                harness=observed_harness,
                retained=trajectory_efforts,
                kwargs=observed_agent_kwargs,
                seats=team_seats,
            ):
                if effort not in observed_efforts.setdefault(job_id, []):
                    observed_efforts[job_id].append(effort)

    scored = leaderboard_counted_trial(Trial).label("scored")
    configuration_rows = await session.execute(
        sa.select(
            Trial.job_id,
            Trial.evaluation_config_digest,
            Trial.evaluation_config,
            Trial.evaluation_config_unrecorded,
            scored,
            sa.func.count(Trial.trial_id),
        )
        .where(
            Trial.job_id.in_(list(job_ids)),
            authoritative_trial(Trial),
            *(() if visible is None else (visible,)),
        )
        .group_by(
            Trial.job_id,
            Trial.evaluation_config_digest,
            Trial.evaluation_config,
            Trial.evaluation_config_unrecorded,
            scored,
        )
        .order_by(Trial.job_id.asc(), Trial.evaluation_config_digest.asc().nullslast())
    )
    configurations: dict[UUID, dict[str, EvaluationConfigurationRead]] = {}
    unresolved: dict[UUID, int] = {}
    unrecorded: dict[UUID, dict[str | None, int]] = {}
    for job_id, digest, document, reason, was_scored, count in configuration_rows:
        if job_id is None:
            continue
        public_configuration = public_evaluation_configuration(digest, document)
        if public_configuration is None:
            unresolved[job_id] = unresolved.get(job_id, 0) + count
            # The trial read and run group name a reason by this same rule.
            if was_scored and digest is None:
                by_reason = unrecorded.setdefault(job_id, {})
                by_reason[reason] = by_reason.get(reason, 0) + count
            continue
        configurations.setdefault(job_id, {}).setdefault(
            public_configuration.digest, public_configuration
        )
    return _PageTrialProjections(
        trials={job_id: tuple(ids) for job_id, ids in trials.items()},
        evaluation_configs={
            job_id: tuple(configs.values())
            for job_id, configs in configurations.items()
        },
        unresolved_configs=unresolved,
        unrecorded_reasons=unrecorded,
        observed_efforts={
            job_id: tuple(efforts)
            for job_id, efforts in observed_efforts.items()
            if efforts
        },
        retained_costs=await retained_trial_cost_totals(session, job_ids, visible),
        retained_summaries={
            job_id: combined
            for job_id, values in summaries.items()
            if (
                combined := combine_trial_summaries(
                    values,
                    expected - hidden_counts.get(job_id, 0)
                    if (expected := expected_counts[job_id]) is not None
                    else None,
                )
            )
            is not None
        },
        has_hidden=frozenset(hidden_counts),
        failure_evidence={
            job_id: tuple(items) for job_id, items in failure_evidence.items()
        },
        visible_trials={
            job_id: frozenset(ids) for job_id, ids in visible_trials.items()
        },
    )


async def _replacements_by_job(
    session: AsyncSession, job_ids: Sequence[UUID]
) -> dict[UUID, tuple[UUID, str]]:
    if not job_ids:
        return {}
    rows = await session.execute(
        sa.select(
            JobSubmission.retry_of_job_id,
            JobSubmission.job_id,
            JobSubmission.status,
        ).where(JobSubmission.retry_of_job_id.in_(list(job_ids)))
    )
    return {
        source: (replacement, str(status))
        for source, replacement, status in rows
        if source is not None
    }
