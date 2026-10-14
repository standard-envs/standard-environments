"""Complete benchmark rounds assembled from comparable community trials."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import (
    CLI_TASK_RUN,
    Analysis,
    CanonicalDatasetTask,
    CliJobImport,
    CompletedRound,
    JobSubmission,
    Task,
    Trial,
    TrialReward,
    User,
)
from ge_api.schemas import (
    DatasetLeaderboardConfigurationRead,
    DatasetLeaderboardContributorRead,
    DatasetLeaderboardMissingTaskRead,
    DatasetLeaderboardProgressConfigurationRead,
    DatasetLeaderboardProgressRead,
    DatasetLeaderboardRow,
)
from ge_api.services.evaluation_config import public_evaluation_configuration_digest
from ge_api.services.retained_metrics import (
    retained_metric_columns,
    retained_metrics_from_row,
)
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_api.services.run_visibility import HARBOR_RUN_KIND, pinned_version_of
from ge_api.services.trial_policy import (
    authoritative_trial,
    complete_grade,
    completed_graded_run,
)
from ge_api.services.visibility import (
    public_task_clause,
    public_task_trial_clause,
    visible_to,
)
from ge_core.harbor.attempt_outcome import TIMEOUT_ZERO_KEY
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.models.credential import CredentialProvider
from ge_core.models.load_settings import published_load_settings
from ge_core.models.market import CredentialSource
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus

_CONFIGURATION_KEYS = (
    "model_provider",
    "model_name",
    "model_quantization",
    "model_parameters",
    "model_load_settings",
    "harness",
    "harness_version",
    "reasoning_effort",
    "agent_options",
    "credential_source",
    "environment",
    "judge",
)
_JUDGE_KEYS = (
    "backend",
    "model",
    "effort",
    "model_quantization",
    "credential_source",
    "credential_provider",
)
_CREDENTIAL_SOURCES = tuple(source.value for source in CredentialSource)
_CREDENTIAL_PROVIDERS = tuple(provider.value for provider in CredentialProvider)


@dataclass(frozen=True, slots=True)
class DatasetLeaderboard:
    rows: list[DatasetLeaderboardRow]
    total: int
    task_count: int
    nearest_incomplete_round: DatasetLeaderboardProgressRead | None
    incomplete_round_total: int = 0
    incomplete_round_offset: int = 0


def _json_object_has_only(value: Any, keys: tuple[str, ...]) -> sa.ColumnElement[bool]:
    return sa.case(
        (
            sa.func.jsonb_typeof(value) == "object",
            value.op("-")(sa.cast(list(keys), ARRAY(sa.Text()))) == sa.cast({}, JSONB),
        ),
        else_=False,
    )


def _json_optional_string(value: Any) -> sa.ColumnElement[bool]:
    kind = sa.func.jsonb_typeof(value)
    return sa.or_(
        kind.is_(None),
        kind == "null",
        sa.and_(kind == "string", sa.func.btrim(value.astext) != ""),
    )


def _json_optional_object(value: Any) -> sa.ColumnElement[bool]:
    """Absent, or a JSON object: a self-hosted model's parameters by name."""
    kind = sa.func.jsonb_typeof(value)
    return sa.or_(kind.is_(None), kind == "object")


def _json_nonempty_string(value: Any) -> sa.ColumnElement[bool]:
    return sa.and_(
        sa.func.jsonb_typeof(value) == "string",
        sa.func.btrim(value.astext) != "",
    )


def _json_optional_credential_source(value: Any) -> sa.ColumnElement[bool]:
    kind = sa.func.jsonb_typeof(value)
    return sa.or_(
        kind.is_(None),
        kind == "null",
        sa.and_(kind == "string", value.astext.in_(_CREDENTIAL_SOURCES)),
    )


def _json_optional_credential_provider(value: Any) -> sa.ColumnElement[bool]:
    kind = sa.func.jsonb_typeof(value)
    return sa.or_(
        kind.is_(None),
        kind == "null",
        sa.and_(kind == "string", value.astext.in_(_CREDENTIAL_PROVIDERS)),
    )


def _valid_evaluation_configuration(value: Any) -> sa.ColumnElement[bool]:
    judge = value["judge"]
    return sa.and_(
        _json_object_has_only(value, _CONFIGURATION_KEYS),
        _json_nonempty_string(value["model_provider"]),
        _json_nonempty_string(value["model_name"]),
        _json_optional_string(value["model_quantization"]),
        _json_optional_object(value["model_parameters"]),
        _json_optional_object(value["model_load_settings"]),
        _json_nonempty_string(value["harness"]),
        _json_nonempty_string(value["harness_version"]),
        _json_nonempty_string(value["reasoning_effort"]),
        sa.func.jsonb_typeof(value["agent_options"]) == "object",
        sa.func.jsonb_typeof(value["environment"]) == "object",
        sa.and_(
            sa.func.jsonb_typeof(value["credential_source"]) == "string",
            value["credential_source"].astext.in_(_CREDENTIAL_SOURCES),
        ),
        _json_object_has_only(judge, _JUDGE_KEYS),
        _json_nonempty_string(judge["backend"]),
        _json_nonempty_string(judge["model"]),
        _json_nonempty_string(judge["effort"]),
        _json_optional_string(judge["model_quantization"]),
        _json_optional_credential_source(judge["credential_source"]),
        _json_optional_credential_provider(judge["credential_provider"]),
    )


@dataclass(frozen=True, slots=True)
class RoundScope:
    """Which trials may form rounds (`restrict_lineage` for regrade lineages,
    `restrict_rounds` on the root agent job) and the key pooling them into a round."""

    restrict_lineage: Callable[[sa.Select[Any]], sa.Select[Any]]
    restrict_rounds: Callable[[sa.Select[Any], Any], sa.Select[Any]]
    round_pool: sa.ColumnElement[str]
    #: The task a trial fills in its round, the version it ran, and whether that
    #: version is older than the one the scope's task pins.
    slot_task_id: sa.SQLColumnExpression[Any] = Trial.task_id
    task_version: sa.SQLColumnExpression[Any] = sa.literal(0, sa.Integer)
    is_outdated: sa.SQLColumnExpression[Any] = sa.literal(0, sa.Integer)


def community_scope(dataset_id: UUID) -> RoundScope:
    """The public scope: the dataset's public tasks, in one communal pool, each filled
    by a run of any indexed version of that task up to the pinned one."""
    ran = sa.orm.aliased(Task, name="ran_task")
    pinned = sa.orm.aliased(Task, name="pinned_task")

    def members(statement: sa.Select[Any]) -> sa.Select[Any]:
        """*statement* kept to trials of a version of a dataset task, never newer than
        the one the dataset pins."""
        return (
            statement.join(
                ran,
                # The run's own indexed version: a run attached by name carries bytes
                # no task row names, so its score is not comparable and stays off.
                sa.and_(ran.task_id == Trial.task_id, ran.digest == Trial.task_digest),
            )
            .join(pinned, pinned_version_of(ran, pinned))
            .join(
                CanonicalDatasetTask,
                sa.and_(
                    CanonicalDatasetTask.dataset_id == dataset_id,
                    CanonicalDatasetTask.task_id == pinned.task_id,
                    CanonicalDatasetTask.task_digest == pinned.digest,
                ),
            )
        )

    def rounds(statement: sa.Select[Any], root_agent_job: Any) -> sa.Select[Any]:
        """*statement*'s member trials that are public."""
        return members(statement).where(public_task_trial_clause())

    return RoundScope(
        restrict_lineage=members,
        restrict_rounds=rounds,
        # Rounds are communal: every comparable run joins one pool. A solo-round
        # option would change only this key, e.g. to the submitter for solo launches.
        round_pool=sa.literal_column("'community'", sa.Text),
        slot_task_id=CanonicalDatasetTask.task_id,
        task_version=ran.version,
        is_outdated=sa.cast(ran.version < pinned.version, sa.Integer),
    )


def eligible_round_trials(scope: RoundScope, *, ungraded: bool = False) -> sa.CTE:
    """Every trial counting toward a round of `scope`, numbered into its round, or with
    `ungraded` the scope's errored trials, which hold no position."""
    duration = sa.extract("epoch", Trial.finished_at - Trial.started_at)
    dataset_trials = scope.restrict_lineage(
        sa.select(
            Trial.trial_id,
            JobSubmission.retry_of_trial_id.label("parent_trial_id"),
        )
        .select_from(Trial)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .where(JobSubmission.kind == HARBOR_RUN_KIND)
    ).cte("dataset_trials")
    lineage = sa.select(
        dataset_trials.c.trial_id.label("leaf_trial_id"),
        dataset_trials.c.trial_id.label("lineage_trial_id"),
        dataset_trials.c.parent_trial_id,
    ).cte("regrade_lineage", recursive=True)
    parent = dataset_trials.alias("lineage_parent")
    # UNION (rather than UNION ALL) makes malformed historical cycles converge.
    lineage = lineage.union(
        sa.select(
            lineage.c.leaf_trial_id,
            parent.c.trial_id,
            parent.c.parent_trial_id,
        ).join(parent, parent.c.trial_id == lineage.c.parent_trial_id)
    )
    roots = (
        sa.select(
            lineage.c.leaf_trial_id,
            lineage.c.lineage_trial_id.label("root_trial_id"),
        )
        .where(lineage.c.parent_trial_id.is_(None))
        .cte("regrade_roots")
    )
    root_jobs = (
        sa.select(
            roots.c.root_trial_id,
            Trial.job_id.label("root_job_id"),
        )
        .select_from(roots)
        .join(Trial, Trial.trial_id == roots.c.root_trial_id)
        .distinct()
        .cte("leaderboard_root_jobs")
    )
    root_job = sa.orm.aliased(JobSubmission, name="leaderboard_root_job")
    agent_lineage = (
        sa.select(
            root_jobs.c.root_trial_id,
            root_job.job_id.label("lineage_job_id"),
            root_job.retry_of_job_id.label("parent_job_id"),
        )
        .select_from(root_jobs)
        .join(root_job, root_job.job_id == root_jobs.c.root_job_id)
        .cte("agent_retry_lineage", recursive=True)
    )
    parent_job = sa.orm.aliased(JobSubmission, name="agent_retry_parent")
    # UNION makes malformed historical cycles converge instead of recursing forever.
    agent_lineage = agent_lineage.union(
        sa.select(
            agent_lineage.c.root_trial_id,
            parent_job.job_id,
            parent_job.retry_of_job_id,
        ).join(parent_job, parent_job.job_id == agent_lineage.c.parent_job_id)
    )
    receipt_root = sa.orm.aliased(Trial, name="receipt_root")
    receipt = sa.orm.aliased(Trial, name="agent_receipt")
    receipt_jobs = (
        sa.select(agent_lineage.c.root_trial_id, agent_lineage.c.lineage_job_id)
        .distinct()
        .cte("distinct_agent_receipt_jobs")
    )
    task_trial_counts = (
        sa.select(Trial.job_id, Trial.task_id, sa.func.count().label("trial_count"))
        .where(Trial.job_id.in_(sa.select(receipt_jobs.c.lineage_job_id)))
        .group_by(Trial.job_id, Trial.task_id)
        .cte("receipt_task_trial_counts")
    )
    root_count = task_trial_counts.alias("root_task_trial_count")
    receipt_count = task_trial_counts.alias("receipt_task_trial_count")
    receipts = (
        sa.select(
            receipt_jobs.c.root_trial_id,
            receipt.cost_usd,
            receipt.harbor_payload[RETAINED_METRICS_KEY].label("retained_metrics"),
        )
        .join(receipt_root, receipt_root.trial_id == receipt_jobs.c.root_trial_id)
        .join(
            root_count,
            sa.and_(
                root_count.c.job_id == receipt_root.job_id,
                root_count.c.task_id == receipt_root.task_id,
            ),
        )
        .outerjoin(
            receipt_count,
            sa.and_(
                receipt_count.c.job_id == receipt_jobs.c.lineage_job_id,
                receipt_count.c.task_id == receipt_root.task_id,
            ),
        )
        .outerjoin(
            receipt,
            sa.and_(
                receipt.job_id == receipt_jobs.c.lineage_job_id,
                receipt.task_id == receipt_root.task_id,
                sa.or_(
                    receipt.trial_id == receipt_root.trial_id,
                    sa.and_(
                        receipt.job_id != receipt_root.job_id,
                        root_count.c.trial_count == 1,
                        receipt_count.c.trial_count == 1,
                    ),
                ),
            ),
        )
        .cte("task_agent_receipts")
    )
    retained_columns = retained_metric_columns(receipts)
    lineage_metrics = (
        sa.select(
            receipts.c.root_trial_id,
            sa.func.jsonb_build_object(
                *[
                    item
                    for column in retained_columns
                    for item in (column.name.removeprefix("retained_"), column)
                ],
                type_=JSONB,
            ).label("retained_metrics"),
        )
        .group_by(receipts.c.root_trial_id)
        .cte("agent_lineage_metrics")
    )
    agent_roots = (
        sa.select(
            agent_lineage.c.root_trial_id,
            agent_lineage.c.lineage_job_id.label("root_job_id"),
        )
        .where(agent_lineage.c.parent_job_id.is_(None))
        .cte("agent_retry_roots")
    )
    root_agent_trial = sa.orm.aliased(Trial, name="root_agent_trial")
    agent_root_order = (
        sa.select(
            agent_roots.c.root_trial_id,
            sa.func.min(root_agent_trial.finished_at).label("finished_at"),
        )
        .select_from(agent_roots)
        .outerjoin(
            root_agent_trial,
            root_agent_trial.job_id == agent_roots.c.root_job_id,
        )
        .group_by(agent_roots.c.root_trial_id)
        .cte("agent_retry_root_order")
        .prefix_with("MATERIALIZED")
    )
    agent_attempt_counts = (
        sa.select(
            agent_lineage.c.root_trial_id,
            sa.func.count(sa.distinct(agent_lineage.c.lineage_job_id)).label(
                "agent_attempt_count"
            ),
        )
        .group_by(agent_lineage.c.root_trial_id)
        .cte("agent_attempt_counts")
        .prefix_with("MATERIALIZED")
    )
    regrade_job = sa.orm.aliased(JobSubmission, name="regrade_job")
    attempt_counts = (
        sa.select(
            roots.c.root_trial_id,
            (
                agent_attempt_counts.c.agent_attempt_count
                + sa.func.count(sa.distinct(regrade_job.job_id))
            ).label("attempt_count"),
        )
        .select_from(roots)
        .join(
            agent_attempt_counts,
            agent_attempt_counts.c.root_trial_id == roots.c.root_trial_id,
        )
        .outerjoin(
            regrade_job,
            regrade_job.retry_of_trial_id == roots.c.leaf_trial_id,
        )
        .group_by(
            roots.c.root_trial_id,
            agent_attempt_counts.c.agent_attempt_count,
        )
        .cte("regrade_attempt_counts")
        .prefix_with("MATERIALIZED")
    )
    root_trial = sa.orm.aliased(Trial, name="root_trial")
    root_agent_job = sa.orm.aliased(JobSubmission, name="root_agent_job")
    round_pool = scope.round_pool
    successor_lineage = agent_lineage.alias("successful_retry_lineage")
    successor_roots = root_jobs.alias("successful_retry_roots")
    successor_job = sa.orm.aliased(JobSubmission, name="successful_retry_job")
    successful_retry_ancestors = (
        sa.select(successor_lineage.c.lineage_job_id)
        .select_from(successor_lineage)
        .join(
            successor_roots,
            successor_roots.c.root_trial_id == successor_lineage.c.root_trial_id,
        )
        .join(successor_job, successor_job.job_id == successor_roots.c.root_job_id)
        .where(
            successor_job.job_id != successor_lineage.c.lineage_job_id,
            successor_job.status == RunStatus.SUCCEEDED,
        )
        .distinct()
        .cte("successful_retry_ancestors")
        .prefix_with("MATERIALIZED")
    )
    superseded_by_successful_retry = (
        sa.select(1)
        .where(successful_retry_ancestors.c.lineage_job_id == root_trial.job_id)
        .correlate(root_trial)
        .exists()
    )
    # Review finding (a retry takes an earlier slot in others' rounds) stands as
    # designed: a retry keeps its root's position and rounds are recomputed from
    # currently eligible trials (okf run-outcome-classification, community
    # leaderboard), so pooling only widens who shares that recomputation.
    ordinal = sa.func.row_number().over(
        partition_by=(
            Trial.evaluation_config_digest,
            round_pool,
            scope.slot_task_id,
            scope.task_version,
        ),
        order_by=(
            sa.func.coalesce(agent_root_order.c.finished_at, root_trial.finished_at),
            root_agent_job.job_id,
            root_trial.finished_at,
            root_trial.trial_id,
        ),
    )
    outcome_filters: tuple[sa.ColumnElement[bool], ...]
    if ungraded:
        # A terminal job that failed or left this trial ungraded; running work is
        # not an error. Its config may be unresolved, so these rows can carry no digest.
        outcome_filters = (
            JobSubmission.status.in_((RunStatus.SUCCEEDED, RunStatus.FAILED)),
            sa.or_(
                JobSubmission.status == RunStatus.FAILED,
                Trial.exception_type.is_not(None),
                ~complete_grade(),
            ),
        )
    else:
        outcome_filters = (
            completed_graded_run(),
            Trial.evaluation_config.is_not(None),
            Trial.evaluation_config_digest.is_not(None),
            _valid_evaluation_configuration(Trial.evaluation_config),
        )
    numbered = scope.restrict_rounds(
        sa.select(
            Trial.trial_id,
            roots.c.root_trial_id,
            sa.func.coalesce(
                agent_root_order.c.finished_at, root_trial.finished_at
            ).label("sample_order"),
            root_agent_job.job_id.label("source_job_id"),
            root_trial.finished_at.label("root_finished_at"),
            Trial.evaluation_config_digest.label("config_digest"),
            # The model half is the same for every trial of a digest; the judge may
            # differ per task, so it travels beside it.
            Trial.evaluation_config.op("-")(sa.literal("judge", sa.Text)).label(
                "config"
            ),
            Trial.evaluation_config["judge"].label("judge"),
            round_pool.label("round_pool"),
            root_agent_job.submitted_by.label("contributor_user_id"),
            scope.slot_task_id.label("task_id"),
            scope.task_version.label("task_version"),
            scope.is_outdated.label("is_outdated"),
            ordinal.label("round_number"),
        )
        .select_from(Trial)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .join(roots, roots.c.leaf_trial_id == Trial.trial_id)
        .join(root_trial, root_trial.trial_id == roots.c.root_trial_id)
        .join(agent_roots, agent_roots.c.root_trial_id == roots.c.root_trial_id)
        .join(
            agent_root_order,
            agent_root_order.c.root_trial_id == roots.c.root_trial_id,
        )
        .join(root_agent_job, root_agent_job.job_id == agent_roots.c.root_job_id)
        .where(
            authoritative_trial(Trial),
            ~superseded_by_successful_retry,
            JobSubmission.purged_at.is_(None),
            JobSubmission.kind == HARBOR_RUN_KIND,
            *outcome_filters,
        ),
        root_agent_job,
    ).cte("numbered_community_trials")
    # A task run on several versions is one trial per round: the newest version's.
    represented = sa.select(
        numbered,
        sa.func.row_number()
        .over(
            partition_by=(
                numbered.c.config_digest,
                numbered.c.round_pool,
                numbered.c.task_id,
                numbered.c.round_number,
            ),
            order_by=numbered.c.task_version.desc(),
        )
        .label("version_rank"),
    ).cte("represented_trials")
    numbered = (
        sa.select(represented)
        .where(represented.c.version_rank == 1)
        .cte("numbered_round_representatives")
    )
    imported = sa.exists().where(
        CliJobImport.source_trial_id == numbered.c.root_trial_id,
        # The task the trial itself ran, which an import records, not the slot's id.
        CliJobImport.canonical_task_id == Trial.task_id,
        CliJobImport.projection_kind == CLI_TASK_RUN,
    )
    statement = (
        sa.select(
            numbered.c.trial_id,
            numbered.c.root_trial_id,
            numbered.c.sample_order,
            numbered.c.source_job_id,
            numbered.c.root_finished_at,
            numbered.c.config_digest,
            numbered.c.config,
            numbered.c.judge,
            numbered.c.round_pool,
            numbered.c.contributor_user_id,
            numbered.c.task_id,
            numbered.c.task_version,
            numbered.c.is_outdated,
            Trial.finished_at.label("finished_at"),
            Trial.cost_usd.label("cost_usd"),
            lineage_metrics.c.retained_metrics,
            Trial.n_input_tokens.label("n_input_tokens"),
            Trial.n_cache_tokens.label("n_cache_tokens"),
            Trial.n_output_tokens.label("n_output_tokens"),
            (Trial.harbor_payload[TIMEOUT_ZERO_KEY].astext == "true").label(
                "timeout_zero"
            ),
            duration.label("runtime_seconds"),
            (sa.null() if ungraded else TrialReward.value).label("reward"),
            attempt_counts.c.attempt_count,
            sa.cast(imported, sa.Integer).label("is_imported"),
            numbered.c.round_number,
        )
        .select_from(numbered)
        .join(Trial, Trial.trial_id == numbered.c.trial_id)
        .join(
            lineage_metrics, lineage_metrics.c.root_trial_id == numbered.c.root_trial_id
        )
        .join(
            attempt_counts,
            attempt_counts.c.root_trial_id == numbered.c.root_trial_id,
        )
    )
    if not ungraded:
        statement = statement.join(
            TrialReward,
            sa.and_(
                TrialReward.trial_id == Trial.trial_id,
                TrialReward.dimension == PREFERRED_REWARD_DIMENSION,
                TrialReward.status == RewardStatus.SCORED,
            ),
        )
    eligible = statement.cte(
        "ungraded_trials" if ungraded else "eligible_community_trials"
    )
    return eligible


def round_score_columns(eligible: sa.CTE) -> list[sa.ColumnElement[Any]]:
    """The aggregates every round row shares: mean score, completion time, covered
    tasks, and cost, runtime and attempts with how many trials reported each."""
    return [
        sa.func.avg(eligible.c.reward).label("score"),
        sa.func.max(eligible.c.finished_at).label("completed_at"),
        sa.func.count().label("covered_tasks"),
        *retained_metric_columns(eligible),
        sa.func.sum(eligible.c.cost_usd).label("cost_usd"),
        sa.func.count(eligible.c.cost_usd).label("cost_covered_tasks"),
        sa.func.sum(eligible.c.runtime_seconds).label("runtime_seconds"),
        sa.func.count(eligible.c.runtime_seconds).label("runtime_covered_tasks"),
        sa.func.sum(eligible.c.attempt_count).label("attempt_count"),
    ]


async def dataset_leaderboard(
    session: AsyncSession,
    principal: Principal | None,
    dataset_id: UUID,
    *,
    limit: int,
    offset: int,
    incomplete_offset: int,
    missing_limit: int,
    missing_offset: int,
) -> DatasetLeaderboard:
    """Rank complete rounds; unknown cost/runtime reduce coverage, not eligibility."""
    task_count = int(
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == dataset_id)
        )
        or 0
    )
    if task_count == 0:
        return DatasetLeaderboard([], 0, 0, None)

    eligible = eligible_round_trials(community_scope(dataset_id))
    round_scores = (
        sa.select(
            eligible.c.config_digest,
            eligible.c.config,
            eligible.c.round_pool,
            eligible.c.round_number,
            *round_score_columns(eligible),
            sa.func.sum(eligible.c.is_imported).label("imported_task_count"),
            sa.func.sum(eligible.c.is_outdated).label("older_version_task_count"),
        )
        .group_by(
            eligible.c.config_digest,
            eligible.c.config,
            eligible.c.round_pool,
            eligible.c.round_number,
        )
        .cte("community_round_scores")
    )
    contributor_shares = (
        sa.select(
            eligible.c.config_digest,
            eligible.c.round_pool,
            eligible.c.round_number,
            eligible.c.contributor_user_id,
            User.display_name,
            sa.func.count().label("task_count"),
        )
        .select_from(eligible)
        .outerjoin(User, User.user_id == eligible.c.contributor_user_id)
        .group_by(
            eligible.c.config_digest,
            eligible.c.round_pool,
            eligible.c.round_number,
            eligible.c.contributor_user_id,
            User.display_name,
        )
        .cte("round_contributor_shares")
    )
    round_contributors = (
        sa.select(
            contributor_shares.c.config_digest,
            contributor_shares.c.round_pool,
            contributor_shares.c.round_number,
            sa.func.jsonb_agg(
                aggregate_order_by(
                    sa.func.jsonb_build_object(
                        "display_name",
                        contributor_shares.c.display_name,
                        "attributed",
                        contributor_shares.c.contributor_user_id.is_not(None),
                        "task_count",
                        contributor_shares.c.task_count,
                    ),
                    contributor_shares.c.task_count.desc(),
                    contributor_shares.c.contributor_user_id.asc().nulls_last(),
                )
            ).label("contributors"),
        )
        .group_by(
            contributor_shares.c.config_digest,
            contributor_shares.c.round_pool,
            contributor_shares.c.round_number,
        )
        .cte("round_contributors")
    )
    judge_shares = (
        sa.select(
            eligible.c.config_digest,
            eligible.c.round_pool,
            eligible.c.round_number,
            eligible.c.judge,
            sa.func.count().label("trial_count"),
        )
        .group_by(
            eligible.c.config_digest,
            eligible.c.round_pool,
            eligible.c.round_number,
            eligible.c.judge,
        )
        .cte("round_judge_shares")
    )
    round_judges = (
        sa.select(
            judge_shares.c.config_digest,
            judge_shares.c.round_pool,
            judge_shares.c.round_number,
            sa.func.jsonb_agg(
                aggregate_order_by(
                    sa.func.jsonb_build_object(
                        "judge",
                        judge_shares.c.judge,
                        "trial_count",
                        judge_shares.c.trial_count,
                    ),
                    judge_shares.c.trial_count.desc(),
                    sa.cast(judge_shares.c.judge, sa.Text),
                )
            ).label("judges"),
        )
        .group_by(
            judge_shares.c.config_digest,
            judge_shares.c.round_pool,
            judge_shares.c.round_number,
        )
        .cte("round_judges")
    )
    rounds = (
        sa.select(
            *round_scores.c, round_contributors.c.contributors, round_judges.c.judges
        )
        .select_from(round_scores)
        .join(
            round_contributors,
            sa.and_(
                round_contributors.c.config_digest == round_scores.c.config_digest,
                round_contributors.c.round_pool == round_scores.c.round_pool,
                round_contributors.c.round_number == round_scores.c.round_number,
            ),
        )
        .join(
            round_judges,
            sa.and_(
                round_judges.c.config_digest == round_scores.c.config_digest,
                round_judges.c.round_pool == round_scores.c.round_pool,
                round_judges.c.round_number == round_scores.c.round_number,
            ),
        )
        .cte("community_rounds")
    )
    complete_rounds = (
        sa.select(rounds)
        .where(rounds.c.covered_tasks == task_count)
        .cte("complete_community_rounds")
    )
    round_total = (
        sa.select(sa.func.count().label("total"))
        .select_from(complete_rounds)
        .cte("community_round_total")
    )
    page = (
        sa.select(complete_rounds)
        .order_by(
            complete_rounds.c.score.desc(),
            complete_rounds.c.completed_at.desc(),
            complete_rounds.c.config_digest,
            complete_rounds.c.round_pool,
            complete_rounds.c.round_number,
        )
        .limit(limit)
        .offset(offset)
        .lateral("community_round_page")
    )
    candidate_eligible = eligible.alias("candidate_eligible_trial")
    # CanonicalDatasetTask.environment_type records bundle topology, not the
    # evaluation_config environment. The runner chooses environment.type and
    # source_build for the lane, so comparing the fields would hide rounds that
    # a fresh launch on the same lane can complete.
    blocking_missing_task = (
        sa.select(1)
        .select_from(CanonicalDatasetTask)
        .join(
            Task,
            sa.and_(
                Task.task_id == CanonicalDatasetTask.task_id,
                Task.digest == CanonicalDatasetTask.task_digest,
            ),
        )
        .outerjoin(
            candidate_eligible,
            sa.and_(
                candidate_eligible.c.config_digest == rounds.c.config_digest,
                candidate_eligible.c.round_pool == rounds.c.round_pool,
                candidate_eligible.c.round_number == rounds.c.round_number,
                candidate_eligible.c.task_id == CanonicalDatasetTask.task_id,
            ),
        )
        .where(
            CanonicalDatasetTask.dataset_id == dataset_id,
            candidate_eligible.c.task_id.is_(None),
            sa.or_(
                ~public_task_clause(),
                ~visible_to(principal),
            ),
        )
        .correlate(rounds)
        .exists()
    )
    # Every viewer, visitors included, sees communal progress; a round whose gap
    # holds a task this viewer cannot open is not offered to them.
    incomplete_rounds = (
        sa.select(rounds)
        .where(rounds.c.covered_tasks < task_count, ~blocking_missing_task)
        .cte("reachable_incomplete_community_rounds")
    )
    incomplete_round_total = (
        sa.select(sa.func.count()).select_from(incomplete_rounds).scalar_subquery()
    )
    nearest = (
        sa.select(incomplete_rounds)
        .order_by(
            incomplete_rounds.c.covered_tasks.desc(),
            incomplete_rounds.c.round_number,
            incomplete_rounds.c.completed_at.desc(),
            incomplete_rounds.c.config_digest,
            incomplete_rounds.c.round_pool,
        )
        .limit(1)
        .offset(incomplete_offset)
        .cte("nearest_incomplete_community_round")
    )
    missing_eligible = eligible.alias("missing_eligible_trial")
    missing_window = (
        sa.select(
            CanonicalDatasetTask.task_id.label("missing_task_id"),
            CanonicalDatasetTask.harbor_name.label("missing_task_name"),
            CanonicalDatasetTask.ordinal.label("missing_task_ordinal"),
            Task.version.label("missing_task_version"),
        )
        .select_from(CanonicalDatasetTask)
        .join(
            Task,
            sa.and_(
                Task.task_id == CanonicalDatasetTask.task_id,
                Task.digest == CanonicalDatasetTask.task_digest,
            ),
        )
        .join(
            nearest,
            sa.true(),
        )
        .outerjoin(
            missing_eligible,
            sa.and_(
                missing_eligible.c.config_digest == nearest.c.config_digest,
                missing_eligible.c.round_pool == nearest.c.round_pool,
                missing_eligible.c.round_number == nearest.c.round_number,
                missing_eligible.c.task_id == CanonicalDatasetTask.task_id,
            ),
        )
        .where(
            CanonicalDatasetTask.dataset_id == dataset_id,
            missing_eligible.c.task_id.is_(None),
            public_task_clause(),
            visible_to(principal),
        )
        .order_by(CanonicalDatasetTask.ordinal)
        .limit(missing_limit)
        .offset(missing_offset)
        .subquery("missing_task_window")
    )
    missing_tasks = (
        sa.select(
            sa.func.jsonb_agg(
                aggregate_order_by(
                    sa.func.jsonb_build_object(
                        "task_id",
                        missing_window.c.missing_task_id,
                        "name",
                        missing_window.c.missing_task_name,
                        "task_version",
                        missing_window.c.missing_task_version,
                    ),
                    missing_window.c.missing_task_ordinal,
                )
            )
        )
        .select_from(missing_window)
        .scalar_subquery()
    )
    # Review (Codex, PR 783), shown edge-case: after a complete round's members change,
    # this still links the old analysis until the next round-registry sweep (five
    # minutes) bumps the revision. Closing that gap would hash every round's members
    # on each leaderboard read.
    latest_analysis = (
        sa.select(Analysis.analysis_id)
        .where(
            Analysis.round_id == CompletedRound.round_id,
            Analysis.status == AnalysisStatus.READY,
        )
        .order_by(
            Analysis.round_revision.desc(),
            Analysis.created_at.desc(),
            Analysis.analysis_id.desc(),
        )
        .limit(1)
        .correlate(CompletedRound)
        .scalar_subquery()
    )
    result = await session.execute(
        sa.select(
            round_total.c.total,
            *page.c,
            CompletedRound.round_id,
            latest_analysis.label("latest_analysis_id"),
            nearest.c.config_digest.label("progress_config_digest"),
            nearest.c.config.label("progress_config"),
            nearest.c.judges.label("progress_judges"),
            nearest.c.round_number.label("progress_round_number"),
            nearest.c.covered_tasks.label("progress_covered_tasks"),
            nearest.c.older_version_task_count.label("progress_older_version_tasks"),
            nearest.c.completed_at.label("progress_completed_at"),
            nearest.c.contributors.label("progress_contributors"),
            missing_tasks.label("progress_missing_tasks"),
            incomplete_round_total.label("progress_total"),
        )
        .select_from(round_total)
        .outerjoin(page, sa.true())
        .outerjoin(
            CompletedRound,
            sa.and_(
                CompletedRound.dataset_id == dataset_id,
                CompletedRound.config_digest == page.c.config_digest,
                CompletedRound.round_pool == page.c.round_pool,
                CompletedRound.round_number == page.c.round_number,
            ),
        )
        .outerjoin(nearest, sa.true())
        .order_by(
            page.c.score.desc(),
            page.c.completed_at.desc(),
            page.c.config_digest,
            page.c.round_pool,
            page.c.round_number,
        )
    )
    result_rows = result.mappings().all()
    total = int(result_rows[0]["total"]) if result_rows else 0
    rows = []
    for row in result_rows:
        # The total row survives an offset past the last page through the outer
        # join; no leaderboard item does.
        if row["config_digest"] is None:
            continue
        configuration = _public_configuration(row["config"], row["judges"])
        rows.append(
            DatasetLeaderboardRow(
                configuration=configuration,
                contributors=_contributors(row["contributors"]),
                round_number=row["round_number"],
                score=float(row["score"]),
                completed_at=row["completed_at"],
                task_count=task_count,
                retained_metrics=retained_metrics_from_row(row),
                cost_usd=(
                    float(row["cost_usd"]) if row["cost_covered_tasks"] else None
                ),
                cost_covered_tasks=row["cost_covered_tasks"],
                runtime_seconds=(
                    float(row["runtime_seconds"])
                    if row["runtime_covered_tasks"]
                    else None
                ),
                runtime_covered_tasks=row["runtime_covered_tasks"],
                attempt_count=row["attempt_count"],
                imported_task_count=row["imported_task_count"],
                older_version_task_count=row["older_version_task_count"],
                round_id=row["round_id"],
                latest_analysis_id=row["latest_analysis_id"],
            )
        )
    nearest_incomplete_round = None
    if result_rows and result_rows[0]["progress_config"] is not None:
        candidate = result_rows[0]
        nearest_incomplete_round = DatasetLeaderboardProgressRead(
            configuration=_progress_configuration(
                candidate["progress_config"],
                candidate["progress_config_digest"],
                candidate["progress_judges"],
            ),
            contributors=_contributors(candidate["progress_contributors"]),
            round_number=candidate["progress_round_number"],
            covered_task_count=candidate["progress_covered_tasks"],
            older_version_task_count=candidate["progress_older_version_tasks"],
            task_count=task_count,
            latest_completed_at=candidate["progress_completed_at"],
            missing_task_total=task_count - candidate["progress_covered_tasks"],
            missing_task_limit=missing_limit,
            missing_task_offset=missing_offset,
            missing_tasks=[
                DatasetLeaderboardMissingTaskRead.model_validate(task)
                for task in candidate["progress_missing_tasks"] or []
            ],
        )
    incomplete_total = int(result_rows[0]["progress_total"]) if result_rows else 0
    return DatasetLeaderboard(
        rows,
        total,
        task_count,
        nearest_incomplete_round,
        incomplete_total,
        incomplete_offset,
    )


def contributor_label(display_name: str | None, *, attributed: bool) -> str:
    """Public credit name: a set display name, else "Contributor"; never an email."""
    if not attributed:
        return "Imported"
    return (display_name or "").strip() or "Contributor"


def _contributors(
    shares: list[dict[str, Any]],
) -> list[DatasetLeaderboardContributorRead]:
    """Name each share of a round with `contributor_label`, largest share first."""
    return [
        DatasetLeaderboardContributorRead(
            name=contributor_label(
                share["display_name"], attributed=share["attributed"]
            ),
            task_count=share["task_count"],
        )
        for share in shares
    ]


def _progress_configuration(
    document: dict[str, Any], digest: str, judges: list[dict[str, Any]]
) -> DatasetLeaderboardProgressConfigurationRead:
    """Project the route identity a contributor needs to add runs to this round."""
    configuration = DatasetLeaderboardProgressConfigurationRead.model_validate(
        {
            "digest": digest,
            "model_provider": document["model_provider"],
            "model_name": document["model_name"],
            "model_quantization": document.get("model_quantization"),
            "model_parameters": document.get("model_parameters"),
            "model_load_settings": (
                published_load_settings(document.get("model_load_settings")) or None
            ),
            "harness": document["harness"],
            "harness_version": document["harness_version"],
            "reasoning_effort": document["reasoning_effort"],
            "agent_options": document["agent_options"],
            "credential_source": document["credential_source"],
            "judges": [
                {
                    **_public_judge(share["judge"]),
                    **_judge_route(share["judge"]),
                    "trial_count": share["trial_count"],
                }
                for share in judges
            ],
        }
    )
    configuration._stored_digest = digest
    if document.get("model_load_settings"):
        # The stored digest is over the argument text, so a guessed list could be
        # checked against it; publish one over the fields shown instead, plus the
        # environment, a lane identity that keeps rounds on two lanes apart.
        configuration.digest = public_evaluation_configuration_digest(
            {
                **configuration.model_dump(mode="json", exclude={"digest", "judges"}),
                "environment": document["environment"],
            }
        )
    return configuration


def _public_judge(judge: dict[str, Any]) -> dict[str, Any]:
    """The judge fields anyone may see."""
    return {
        "backend": judge["backend"],
        "model": judge["model"],
        "effort": judge["effort"],
        "model_quantization": judge.get("model_quantization"),
    }


def _public_judges(judges: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The round's judges as anyone may see them: shares that differ only in their
    hidden route are one judge, counts summed, most trials first."""
    counts: dict[tuple[Any, ...], int] = {}
    seen: dict[tuple[Any, ...], dict[str, Any]] = {}
    for share in judges:
        judge = _public_judge(share["judge"])
        key = tuple(judge.values())
        seen.setdefault(key, judge)
        counts[key] = counts.get(key, 0) + share["trial_count"]
    return sorted(
        ({**seen[key], "trial_count": count} for key, count in counts.items()),
        key=lambda judge: -judge["trial_count"],
    )


def _judge_route(judge: dict[str, Any]) -> dict[str, Any]:
    """The judge's funding route, which a contributor needs to replay it."""
    return {
        "credential_source": judge.get("credential_source"),
        "credential_provider": judge.get("credential_provider"),
    }


def _public_configuration(
    document: dict[str, Any], judges: list[dict[str, Any]]
) -> DatasetLeaderboardConfigurationRead:
    """The round's model identity, its digest over those fields, and its judges."""
    public_document: dict[str, Any] = {
        "model_provider": document["model_provider"],
        "model_name": document["model_name"],
        "model_quantization": document.get("model_quantization"),
        "harness": document["harness"],
        "harness_version": document["harness_version"],
        "reasoning_effort": document["reasoning_effort"],
        "agent_options": document["agent_options"],
    }
    if document.get("model_parameters"):
        # Only when present, so a hosted configuration's public digest does not move.
        public_document["model_parameters"] = document["model_parameters"]
    if document.get("model_load_settings"):
        # The same rule: a run that set neither keeps its public digest. Arguments
        # are published as a fingerprint, never as their text.
        public_document["model_load_settings"] = published_load_settings(
            document["model_load_settings"]
        )
    return DatasetLeaderboardConfigurationRead.model_validate(
        {
            "digest": public_evaluation_configuration_digest(public_document),
            **public_document,
            "judges": _public_judges(judges),
        }
    )
