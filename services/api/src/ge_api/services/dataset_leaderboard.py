"""Complete benchmark rounds assembled from comparable community trials."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, JSONPATH, aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    CLI_TASK_RUN,
    Analysis,
    CanonicalDatasetTask,
    CliJobImport,
    CompletedRound,
    JobSubmission,
    RunGroup,
    StoredDatasetRounds,
    Task,
    Trial,
    TrialOutcome,
    TrialReward,
    User,
)
from ge_api.leaderboard_serialization import public_configuration, public_judge
from ge_api.schemas import (
    DatasetLeaderboardContributorRead,
    DatasetLeaderboardMissingTaskRead,
    DatasetLeaderboardProgressConfigurationRead,
    DatasetLeaderboardProgressRead,
    DatasetLeaderboardRow,
    DatasetRoundKey,
    LeaderboardWorkflowsRead,
)
from ge_api.services.agent_receipts import (
    agent_receipt_lineage,
    counted_receipt_sql,
    replaces_its_ancestors,
)
from ge_api.services.effective_effort import (
    effective_effort,
    logged_levels,
    observed_efforts,
)
from ge_api.services.evaluation_config import (
    ROUND_EXCLUDED_PATHS,
    ROUND_OPTIONAL_KEYS,
    public_evaluation_configuration_digest,
    round_model_parameters,
)
from ge_api.services.evaluation_config_lineage import team_job
from ge_api.services.leaderboard_workflows import (
    WorkflowInput,
    batch_metadata,
    enriched_metadata,
    initial_metadata,
)
from ge_api.services.retained_metrics import (
    RETAINED_METRIC_FIELDS,
    RETAINED_METRIC_LABELS,
    retained_metric_columns,
    retained_metrics_from_row,
)
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.run_visibility import (
    HARBOR_RUN_KIND,
    pinned_version_of,
    run_family,
)
from ge_api.services.score_state import scores_state
from ge_api.services.trial_policy import (
    authoritative_trial,
    complete_grade,
    completed_graded_run,
    counted_trial,
    trial_runtime_seconds,
)
from ge_api.services.visibility import (
    public_task_clause,
    public_task_trial_clause,
    visible_to,
)
from ge_cli_core.team import TEAM_HARNESS
from ge_core.harbor.attempt_outcome import (
    EXCEPTION_MESSAGE_WHITESPACE,
    TIMEOUT_ZERO_KEY,
)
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
    "team_public",
)
_CREDENTIAL_SOURCES = tuple(source.value for source in CredentialSource)
_CREDENTIAL_PROVIDERS = tuple(provider.value for provider in CredentialProvider)


@dataclass(frozen=True, slots=True)
class DatasetLeaderboard:
    """A dataset's Standard leaderboard slice, live or read from stored round rows."""

    rows: list[DatasetLeaderboardRow]
    total: int
    task_count: int
    nearest_incomplete_round: DatasetLeaderboardProgressRead | None
    incomplete_round_total: int = 0
    incomplete_round_offset: int = 0
    scores_updating: bool = False
    scores_stale: bool = False
    building: bool = False
    stored_at: datetime | None = None
    workflows: LeaderboardWorkflowsRead | None = None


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


def round_identity_sql(document: Any) -> sa.ColumnElement[Any]:
    """`round_identity_document` in SQL for a jsonb `document`: one `#-` per registry
    path, so the two cannot name different keys."""
    for path in ROUND_EXCLUDED_PATHS:
        document = document.op("#-")(sa.cast(list(path), ARRAY(sa.Text())))
    for key in ROUND_OPTIONAL_KEYS:
        stripped = sa.type_coerce(document, JSONB)
        document = sa.case(
            (stripped[key] == sa.cast({}, JSONB), stripped.op("-")(key)),
            else_=stripped,
        )
    return document


def _round_document() -> sa.ColumnElement[Any]:
    """A trial's stored document without what is outside a round's identity, the same
    for every trial of a digest, so a round can group on it."""
    return round_identity_sql(Trial.evaluation_config).label("config")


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


def _member_trials(
    statement: sa.Select[Any], ran: Any, pinned: Any, *only: sa.ColumnElement[bool]
) -> sa.Select[Any]:
    """*statement* kept to trials of a version of a dataset task, never newer than the
    one that dataset pins; *only* narrows which datasets."""
    return (
        statement.join(
            ran,
            # The run's own indexed version: a run attached by name carries bytes
            # no task row names, so its score is not comparable and stays off.
            sa.and_(ran.c.task_id == Trial.task_id, ran.c.digest == Trial.task_digest),
        )
        .join(pinned, pinned_version_of(ran.c, pinned))
        .join(
            CanonicalDatasetTask,
            sa.and_(
                *only,
                CanonicalDatasetTask.task_id == pinned.task_id,
                CanonicalDatasetTask.task_digest == pinned.digest,
            ),
        )
    )


def has_seats(config: Any) -> sa.ColumnElement[bool]:
    """Team identity comes from the recorded seats, including under other harnesses."""
    return sa.type_coerce(config, JSONB)["agent_options"]["seats"].is_not(None)


def _result_roster(record: Any) -> sa.ColumnElement[bool]:
    """Match result_team_seats: a nonblank seat name mapped to an object."""
    seats = record["agent_result"]["metadata"]["team"]["seats"]
    entries = sa.func.jsonb_each(
        sa.case((sa.func.jsonb_typeof(seats) == "object", seats))
    ).table_valued(
        sa.column("key", sa.Text), sa.column("value", JSONB), name="team_entry"
    )
    return sa.exists(
        sa.select(1)
        .select_from(entries)
        .where(
            sa.func.btrim(entries.c.key, EXCEPTION_MESSAGE_WHITESPACE) != "",
            sa.func.jsonb_typeof(entries.c.value) == "object",
        )
        .correlate_except(entries)
    )


def _step_roster(payload: Any) -> sa.ColumnElement[bool]:
    """Match step_records: keep the last record for each valid step name."""
    steps = payload["step_results"]
    items = sa.func.jsonb_array_elements(
        sa.case((sa.func.jsonb_typeof(steps) == "array", steps))
    ).table_valued(
        sa.column("value", JSONB), with_ordinality="ordinality", name="team_step"
    )
    item = items.c.value
    name = item["step_name"].astext
    # ge_cli_core.task_layout.is_step_name accepts one path component up to 255 bytes.
    latest = (
        sa.select(item)
        .where(
            sa.func.jsonb_typeof(item["step_name"]) == "string",
            name.not_in(("", ".", "..")),
            ~name.contains("/"),
            sa.func.octet_length(name) <= 255,
        )
        .distinct(name)
        .order_by(name, items.c.ordinality.desc())
        .correlate(Trial)
        .subquery("latest_team_step")
    )
    return sa.exists(
        sa.select(1).select_from(latest).where(_result_roster(latest.c.value))
    )


def team_evidence() -> tuple[sa.ColumnElement[bool], ...]:
    """SQL counterpart of reward_agent_name, including older solo-shaped setups."""
    payload = Trial.harbor_payload
    possible = sa.func.jsonb_path_exists(
        payload,
        sa.cast(
            "$ ? (exists(@.agent_result.metadata.team.seats)"
            " || exists(@.step_results[*].agent_result.metadata.team.seats))",
            JSONPATH,
        ),
    )
    # JSON text would turn false and zero into nonempty strings.
    empty = [
        sa.cast(sa.literal(value), JSONB)
        for value in ("null", "false", "0", '""', "[]", "{}")
    ]
    return (
        has_seats(Trial.evaluation_config),
        Trial.agent_name == TEAM_HARNESS,
        (payload["agent_info"]["name"].astext == TEAM_HARNESS).is_(True),
        payload["lineup_digest"].not_in(empty).is_(True),
        sa.case(
            (possible, sa.or_(_result_roster(payload), _step_roster(payload))),
            else_=False,
        ),
    )


def public_team_score() -> sa.ColumnElement[bool]:
    """Keep solo trials and teams with affirmative proof on this grade."""
    return sa.or_(
        sa.and_(~team_job(Trial.job_id), *(~fact for fact in team_evidence())),
        (
            Trial.evaluation_config["judge"]["team_public"]
            == sa.func.to_jsonb(sa.true())
        ).is_(True),
    )


def _round_judge() -> sa.ColumnElement[Any]:
    """Group grades by their judge independently of team admission."""
    return Trial.evaluation_config["judge"].op("-")(sa.literal("team_public", sa.Text))


def community_scope(dataset_id: UUID) -> RoundScope:
    """The public scope: the dataset's public tasks, in one communal pool, each filled
    by a run of any indexed version of that task, or of its returned forks, up to the
    pinned one."""
    ran = run_family("ran_task")
    pinned = sa.orm.aliased(Task, name="pinned_task")

    def members(statement: sa.Select[Any]) -> sa.Select[Any]:
        """*statement* kept to this dataset's member trials."""
        return _member_trials(
            statement, ran, pinned, CanonicalDatasetTask.dataset_id == dataset_id
        )

    def rounds(statement: sa.Select[Any], root_agent_job: Any) -> sa.Select[Any]:
        """*statement*'s member trials that are public."""
        return members(statement).where(public_task_trial_clause(), public_team_score())

    return RoundScope(
        restrict_lineage=members,
        restrict_rounds=rounds,
        # Rounds are communal: every comparable run joins one pool. A solo-round
        # option would change only this key, e.g. to the submitter for solo launches.
        round_pool=sa.literal_column("'community'", sa.Text),
        slot_task_id=CanonicalDatasetTask.task_id,
        task_version=ran.c.version,
        is_outdated=sa.cast(ran.c.version < pinned.version, sa.Integer),
    )


def _datasets_counting(*only: sa.ColumnElement[bool]) -> sa.Select[tuple[UUID]]:
    """The dataset of each eligible trial its live leaderboard counts, a returned fork's
    and an older version's too, of the trials and datasets *only* keeps."""
    ran = run_family("ran_task")
    pinned = sa.orm.aliased(Task, name="pinned_task")
    trials = (
        sa.select(CanonicalDatasetTask.dataset_id)
        .select_from(TrialOutcome)
        .join(Trial, Trial.trial_id == TrialOutcome.trial_id)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
    )
    return _member_trials(trials, ran, pinned).where(
        TrialOutcome.eligible,
        JobSubmission.kind == HARBOR_RUN_KIND,
        JobSubmission.purged_at.is_(None),
        public_task_trial_clause(),
        public_team_score(),
        *only,
    )


def attempted_datasets(dataset_ids: Collection[UUID]) -> sa.Select[tuple[UUID]]:
    """Those of *dataset_ids* whose community pool holds an attempt, in one read."""
    return _datasets_counting(
        CanonicalDatasetTask.dataset_id == sa.any_(uuid_array(dataset_ids))
    ).distinct()


def unbuilt_boards_showing(
    users: Collection[str], configs: Collection[str]
) -> sa.Select[tuple[UUID]]:
    """Datasets with no built rounds header whose live leaderboard counts a trial of one
    of these contributors or configurations; no stored row can name them."""
    named: list[sa.ColumnElement[bool]] = []
    if users:
        # Review finding (unindexed contributor read in a profile write) shown invalid:
        # timed on production, the read is quick for an account that matches nothing and
        # slower for a heavy contributor, and runs only when a name is saved or filled.
        # No recorded incident calls for an index or a deferred wake.
        named.append(TrialOutcome.contributor_user_id == sa.any_(text_array(users)))
    if configs:
        named.append(Trial.evaluation_config_digest == sa.any_(text_array(configs)))
    built = sa.exists().where(
        StoredDatasetRounds.dataset_id == CanonicalDatasetTask.dataset_id,
        StoredDatasetRounds.stored_at.is_not(None),
    )
    return _datasets_counting(sa.or_(*named), ~built)


def creator_scope(dataset_id: UUID, creator_id: str) -> RoundScope:
    """The community pool plus the creator's own runs on this dataset, in one pool, so a
    trial both admit counts once; another user's private run is in neither."""
    community = community_scope(dataset_id)
    launched = group_job_membership(
        group_ids=sa.select(RunGroup.group_id).where(
            RunGroup.dataset_id == dataset_id, RunGroup.submitted_by == creator_id
        )
    )

    def rounds(statement: sa.Select[Any], root_agent_job: Any) -> sa.Select[Any]:
        """*statement*'s member trials that are public or the creator's own run's."""
        own = sa.exists().where(launched.c.job_id == root_agent_job.job_id)
        return community.restrict_lineage(statement).where(
            sa.or_(public_task_trial_clause(), own), public_team_score()
        )

    return replace(community, restrict_rounds=rounds)


def creator_private_families(
    creators: Collection[tuple[UUID, str]], families: Collection[tuple[str, str]] | None
) -> sa.Select[tuple[UUID, str, str, str]]:
    """Each (dataset, creator) of *creators* with the slot families, of *families* or
    all, holding an eligible member trial of their own run that is not public."""
    # Only these trials put a creator pool (`creator_scope`) apart from the community's;
    # the totals store a creator's rows for these families alone (STA-254).
    ran = run_family("ran_task")
    pinned = sa.orm.aliased(Task, name="pinned_task")
    launched = group_job_membership(
        group_ids=sa.select(RunGroup.group_id).where(
            in_arrays(
                (RunGroup.dataset_id, RunGroup.submitted_by),
                uuid_array(dataset_id for dataset_id, _ in sorted(creators)),
                text_array(creator for _, creator in sorted(creators)),
            )
        )
    )
    trials = (
        sa.select(RunGroup.dataset_id, RunGroup.submitted_by, pinned.org, pinned.name)
        .select_from(TrialOutcome)
        .join(Trial, Trial.trial_id == TrialOutcome.trial_id)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .join(launched, launched.c.job_id == TrialOutcome.root_agent_job_id)
        .join(RunGroup, RunGroup.group_id == launched.c.group_id)
    )
    statement = _member_trials(
        trials, ran, pinned, CanonicalDatasetTask.dataset_id == RunGroup.dataset_id
    ).where(
        TrialOutcome.eligible,
        JobSubmission.purged_at.is_(None),
        JobSubmission.kind == HARBOR_RUN_KIND,
        ~public_task_trial_clause(),
        public_team_score(),
    )
    if families is not None:
        statement = statement.where(
            in_arrays(
                (pinned.org, pinned.name),
                text_array(org for org, _ in sorted(families)),
                text_array(name for _, name in sorted(families)),
            )
        )
    return statement.distinct()


def _branched(base: str, suffix: str) -> str:
    """`base`, or `base_suffix` when both round sets share one statement."""
    return base if suffix == "" else f"{base}_{suffix}"


@dataclass(frozen=True)
class _SharedRound:
    """The lineage CTEs the eligible and ungraded round reads both use."""

    roots: Any
    agent_roots: Any
    agent_root_order: Any
    lineage_metrics: Any
    attempt_counts: Any
    ancestors: Any


def _shared_round(scope: RoundScope) -> _SharedRound:
    """Build one regrade and agent lineage for both outcome filters."""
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
    receipts, agent_lineage = agent_receipt_lineage(root_jobs)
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
        .where(counted_receipt_sql(receipts))
        .group_by(receipts.c.root_trial_id)
        .cte("agent_lineage_metrics")
        .prefix_with("MATERIALIZED")
    )
    agent_roots = (
        sa.select(
            agent_lineage.c.root_trial_id,
            agent_lineage.c.lineage_job_id.label("root_job_id"),
        )
        .where(agent_lineage.c.parent_job_id.is_(None))
        .cte("agent_retry_roots")
    )
    # Each root job's first finish is taken once. Joining each root to every trial of
    # its job grew as trials squared (4,000,000 rows for a 2,000-trial job).
    root_agent_trial = sa.orm.aliased(Trial, name="root_agent_trial")
    root_job_finish = (
        sa.select(
            root_agent_trial.job_id,
            sa.func.min(root_agent_trial.finished_at).label("finished_at"),
        )
        .where(root_agent_trial.job_id.in_(sa.select(agent_roots.c.root_job_id)))
        .group_by(root_agent_trial.job_id)
        .cte("agent_root_job_finish")
        .prefix_with("MATERIALIZED")
    )
    agent_root_order = (
        sa.select(
            agent_roots.c.root_trial_id,
            sa.func.min(root_job_finish.c.finished_at).label("finished_at"),
        )
        .select_from(agent_roots)
        .outerjoin(
            root_job_finish,
            root_job_finish.c.job_id == agent_roots.c.root_job_id,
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
            sa.and_(
                regrade_job.retry_of_trial_id == roots.c.leaf_trial_id,
                # Another judge's grading is not an attempt at this run.
                regrade_job.replaces_grade,
            ),
        )
        .group_by(
            roots.c.root_trial_id,
            agent_attempt_counts.c.agent_attempt_count,
        )
        .cte("regrade_attempt_counts")
        .prefix_with("MATERIALIZED")
    )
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
            replaces_its_ancestors(successor_job),
        )
        .distinct()
        .cte("successful_retry_ancestors")
        .prefix_with("MATERIALIZED")
    )
    return _SharedRound(
        roots=roots,
        agent_roots=agent_roots,
        agent_root_order=agent_root_order,
        lineage_metrics=lineage_metrics,
        attempt_counts=attempt_counts,
        ancestors=successful_retry_ancestors,
    )


def _round_statement(
    shared: _SharedRound,
    scope: RoundScope,
    *,
    ungraded: bool,
    suffix: str,
) -> sa.Select:
    """One outcome filter over a shared lineage, not yet named as a CTE.
    The drain always asks for sample order and run metrics."""
    duration = trial_runtime_seconds()
    roots = shared.roots
    agent_roots = shared.agent_roots
    agent_root_order = shared.agent_root_order
    lineage_metrics = shared.lineage_metrics
    attempt_counts = shared.attempt_counts
    root_trial = sa.orm.aliased(Trial, name=_branched("root_trial", suffix))
    root_agent_job = sa.orm.aliased(
        JobSubmission, name=_branched("root_agent_job", suffix)
    )
    round_pool = scope.round_pool
    superseded_by_successful_retry = (
        sa.select(1)
        .where(shared.ancestors.c.lineage_job_id == root_trial.job_id)
        .correlate(root_trial)
        .exists()
    )
    # Review finding (a retry takes an earlier slot in others' rounds) stands as
    # designed: a retry keeps its root's position and rounds are recomputed from
    # currently eligible trials (okf run-outcome-classification, community
    # leaderboard), so pooling only widens who shares that recomputation.
    sample_order = (
        sa.func.coalesce(agent_root_order.c.finished_at, root_trial.finished_at),
        root_agent_job.job_id,
        root_trial.finished_at,
        root_trial.trial_id,
    )
    ordinal = sa.func.row_number().over(
        partition_by=(
            Trial.evaluation_config_digest,
            round_pool,
            scope.slot_task_id,
            scope.task_version,
        ),
        order_by=sample_order,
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
            # The job counts once one trial does; each trial still counts only itself.
            counted_trial(Trial),
            Trial.evaluation_config.is_not(None),
            Trial.evaluation_config_digest.is_not(None),
            _valid_evaluation_configuration(Trial.evaluation_config),
        )
    numbered = (
        scope.restrict_rounds(
            sa.select(
                Trial.trial_id,
                roots.c.root_trial_id,
                sample_order[0].label("order_started_at"),
                root_agent_job.job_id.label("root_agent_job_id"),
                root_trial.finished_at.label("root_finished_at"),
                Trial.evaluation_config_digest.label("config_digest"),
                # The model half is the same for every trial of a digest; the judge may
                # differ per task, so it travels beside it.
                _round_document(),
                _round_judge().label("judge"),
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
        )
        .cte(_branched("numbered_community_trials", suffix))
        .prefix_with("MATERIALIZED")
    )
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
    ).cte(_branched("represented_trials", suffix))
    numbered = (
        sa.select(represented)
        .where(represented.c.version_rank == 1)
        .cte(_branched("numbered_round_representatives", suffix))
        .prefix_with("MATERIALIZED")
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
            numbered.c.order_started_at,
            numbered.c.root_agent_job_id,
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
            Trial.n_input_tokens.label("n_input_tokens"),
            Trial.n_cache_tokens.label("n_cache_tokens"),
            Trial.n_output_tokens.label("n_output_tokens"),
            (Trial.harbor_payload[TIMEOUT_ZERO_KEY].astext == "true").label(
                "timeout_zero"
            ),
            duration.label("runtime_seconds"),
            sa.cast(imported, sa.Integer).label("is_imported"),
            (
                sa.cast(sa.null(), TrialReward.value.type)
                if ungraded
                else TrialReward.value
            ).label("reward"),
            numbered.c.round_number,
        )
        .select_from(numbered)
        .join(Trial, Trial.trial_id == numbered.c.trial_id)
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
    measured = statement.cte(_branched("measured_round_trials", suffix)).prefix_with(
        "MATERIALIZED"
    )
    return (
        sa.select(
            measured,
            lineage_metrics.c.retained_metrics,
            attempt_counts.c.attempt_count,
        )
        .join(
            lineage_metrics,
            lineage_metrics.c.root_trial_id == measured.c.root_trial_id,
        )
        .join(
            attempt_counts,
            attempt_counts.c.root_trial_id == measured.c.root_trial_id,
        )
    )


def family_round_rows(scope: RoundScope) -> sa.Subquery:
    """Eligible and ungraded rows of one lineage, `from_ungraded` marking errors.
    A drain joins this once instead of rebuilding the lineage for each set."""
    shared = _shared_round(scope)
    eligible = _round_statement(shared, scope, ungraded=False, suffix="eligible").cte(
        "eligible_family_trials"
    )
    ungraded = _round_statement(shared, scope, ungraded=True, suffix="ungraded").cte(
        "ungraded_family_trials"
    )
    combined = sa.union_all(
        sa.select(*eligible.c, sa.false().label("from_ungraded")),
        sa.select(*ungraded.c, sa.true().label("from_ungraded")),
    ).subquery("family_round_rows")
    # Eligible wins when a trial matches both filters. `false` sorts first.
    return (
        sa.select(combined)
        .distinct(combined.c.trial_id)
        .order_by(combined.c.trial_id, combined.c.from_ungraded)
        .subquery("family_round_once")
    )


def _scoped_stored_trials(
    scope: RoundScope,
    *columns: Any,
    ungraded: bool | None = False,
    cte_name: str = "scoped_trials",
    root_alias_name: str = "root_agent_job",
    candidate_ids: Collection[UUID] | sa.BindParameter[list[UUID]] | None = None,
) -> sa.Select[Any]:
    """Select unpurged trials whose lineage stays in scope. Use ungraded=None with
    candidate_ids to check graded and ungraded outcomes in one statement."""
    # A trial and its lineage root must both fall in scope, as the rebuilt lineage
    # requires: a root outside it leaves the trial with no root there.
    in_scope = scope.restrict_lineage(
        sa.select(Trial.trial_id)
        .select_from(Trial)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .where(JobSubmission.kind == HARBOR_RUN_KIND)
    )
    if candidate_ids is not None:
        ids = (
            candidate_ids
            if isinstance(candidate_ids, sa.BindParameter)
            else uuid_array(candidate_ids)
        )
        roots = sa.select(TrialOutcome.root_trial_id).where(
            TrialOutcome.trial_id == sa.any_(ids)
        )
        in_scope = in_scope.where(
            sa.or_(Trial.trial_id == sa.any_(ids), Trial.trial_id.in_(roots))
        )
    lineage = in_scope.cte(cte_name)
    root_agent_job = sa.orm.aliased(JobSubmission, name=root_alias_name)
    outcome = TrialOutcome.ungraded if ungraded else TrialOutcome.eligible
    scoped = scope.restrict_rounds(
        sa.select(*columns)
        .select_from(TrialOutcome)
        .join(Trial, Trial.trial_id == TrialOutcome.trial_id)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .join(root_agent_job, root_agent_job.job_id == TrialOutcome.root_agent_job_id)
        .where(
            sa.or_(TrialOutcome.eligible, TrialOutcome.ungraded)
            if ungraded is None
            else outcome,
            # A purge hides the run when it commits, not at its next projection.
            JobSubmission.purged_at.is_(None),
            TrialOutcome.trial_id.in_(sa.select(lineage.c.trial_id)),
            # Review (2026-11-18, use EXISTS or a join): either is pulled up into a
            # semi join that rescans `scoped_trials` per trial. Only a regrade has
            # another root, and the IN inside this OR stays a subplan hashed once.
            sa.or_(
                TrialOutcome.root_trial_id == TrialOutcome.trial_id,
                TrialOutcome.root_trial_id.in_(sa.select(lineage.c.trial_id)),
            ),
        ),
        root_agent_job,
    )
    if candidate_ids is not None:
        scoped = scoped.where(TrialOutcome.trial_id == sa.any_(ids))
    return scoped


def stored_sample_order() -> tuple[sa.orm.InstrumentedAttribute[Any], ...]:
    """The stored key that orders a task's repeats, null on a trial never ranked: a
    regrade and a retry keep the place of the run they stand for."""
    return (
        TrialOutcome.order_started_at,
        TrialOutcome.root_agent_job_id,
        TrialOutcome.root_finished_at,
        TrialOutcome.root_trial_id,
    )


def numbered_stored_trials(
    scope: RoundScope, *, ungraded: bool = False, rank_samples: bool = False
) -> sa.CTE:
    """The stored eligible trials in *scope* numbered into rounds, before a task's
    versions narrow to one: every trial a round's score depends on."""
    round_pool = scope.round_pool
    sample_order = stored_sample_order()
    ordinal = sa.func.row_number().over(
        partition_by=(
            Trial.evaluation_config_digest,
            round_pool,
            scope.slot_task_id,
            scope.task_version,
        ),
        order_by=sample_order,
    )
    return (
        _scoped_stored_trials(
            scope,
            Trial.trial_id,
            TrialOutcome.root_trial_id,
            *(
                [sa.func.row_number().over(order_by=sample_order).label("sample_rank")]
                if rank_samples
                else []
            ),
            Trial.evaluation_config_digest.label("config_digest"),
            _round_document(),
            _round_judge().label("judge"),
            Trial.evaluation_config["credential_source"].astext.label(
                "credential_source"
            ),
            round_pool.label("round_pool"),
            TrialOutcome.contributor_user_id,
            scope.slot_task_id.label("task_id"),
            scope.task_version.label("task_version"),
            scope.is_outdated.label("is_outdated"),
            ordinal.label("round_number"),
            ungraded=ungraded,
        )
        .cte("numbered_stored_trials")
        .prefix_with("MATERIALIZED")
    )


def eligible_round_trials(
    scope: RoundScope,
    *,
    ungraded: bool = False,
    rank_samples: bool = False,
    include_run_metrics: bool = True,
    numbered: sa.CTE | None = None,
) -> sa.CTE:
    """Number the stored eligible trials in *scope* into rounds, with the live round
    columns; `ungraded` selects stored unpositioned errors."""
    if numbered is None:
        numbered = numbered_stored_trials(
            scope, ungraded=ungraded, rank_samples=rank_samples
        )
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
    ).cte("represented_stored_trials")
    numbered = (
        sa.select(represented)
        .where(represented.c.version_rank == 1)
        .cte("stored_round_representatives")
        .prefix_with("MATERIALIZED")
    )
    retained = sa.func.jsonb_build_object(
        *[
            item
            for field in (*RETAINED_METRIC_FIELDS, *RETAINED_METRIC_LABELS)
            for item in (field, getattr(TrialOutcome, f"retained_{field}"))
        ],
        type_=JSONB,
    )
    statement = (
        sa.select(
            numbered.c.trial_id,
            numbered.c.root_trial_id,
            *([numbered.c.sample_rank] if rank_samples else []),
            numbered.c.config_digest,
            numbered.c.config,
            numbered.c.judge,
            numbered.c.credential_source,
            numbered.c.round_pool,
            numbered.c.contributor_user_id,
            numbered.c.task_id,
            numbered.c.task_version,
            numbered.c.is_outdated,
            Trial.finished_at.label("finished_at"),
            *(
                [
                    Trial.cost_usd.label("cost_usd"),
                    Trial.n_input_tokens.label("n_input_tokens"),
                    Trial.n_cache_tokens.label("n_cache_tokens"),
                    Trial.n_output_tokens.label("n_output_tokens"),
                    (Trial.harbor_payload[TIMEOUT_ZERO_KEY].astext == "true").label(
                        "timeout_zero"
                    ),
                    TrialOutcome.runtime_seconds.label("runtime_seconds"),
                    sa.cast(TrialOutcome.is_imported, sa.Integer).label("is_imported"),
                ]
                if include_run_metrics
                else []
            ),
            (sa.null() if ungraded else TrialOutcome.score_reward).label("reward"),
            (sa.null() if ungraded else TrialOutcome.solved).label("solved"),
            numbered.c.round_number,
            *(
                [retained.label("retained_metrics"), TrialOutcome.attempt_count]
                if include_run_metrics
                else []
            ),
        )
        .select_from(numbered)
        .join(Trial, Trial.trial_id == numbered.c.trial_id)
        .join(TrialOutcome, TrialOutcome.trial_id == numbered.c.trial_id)
    )
    return statement.cte("ungraded_trials" if ungraded else "eligible_community_trials")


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


ROUND_KEYS = ("config_digest", "round_pool", "round_number")


def round_matches(left: Any, right: Any) -> sa.ColumnElement[bool]:
    """Join one round to another by its full identity."""
    return sa.and_(*(left.c[key] == right.c[key] for key in ROUND_KEYS))


def pinned_task() -> sa.ColumnElement[bool]:
    """A dataset member's task row, at the digest the dataset pinned."""
    return sa.and_(
        Task.task_id == CanonicalDatasetTask.task_id,
        Task.digest == CanonicalDatasetTask.task_digest,
    )


@dataclass(frozen=True, slots=True)
class DatasetRounds:
    """One dataset's rounds before any page is cut: their trials, the complete rounds
    and the incomplete ones offered, and the complete count beside the member count."""

    eligible: sa.CTE
    complete: sa.CTE
    incomplete: sa.CTE
    total: sa.CTE


def dataset_rounds(
    dataset_id: UUID,
    readable: sa.ColumnElement[bool],
    *,
    include_run_metrics: bool = True,
    include_counted: bool = False,
    numbered: sa.CTE | None = None,
) -> DatasetRounds:
    """Every round of a dataset, unpaged: complete when it covers every pinned member,
    hidden ones too, else offered unless a gap task is not public or not *readable*."""
    eligible = eligible_round_trials(
        community_scope(dataset_id),
        include_run_metrics=include_run_metrics,
        numbered=numbered,
    )
    member_count = (
        sa.select(sa.func.count())
        .select_from(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == dataset_id)
        .scalar_subquery()
    )
    counted = []
    if include_counted:
        counted.append(
            sa.func.jsonb_object_agg(
                eligible.c.trial_id, eligible.c.root_trial_id, type_=JSONB
            ).label("counted")
        )
    rounds = (
        sa.select(
            *counted,
            eligible.c.config_digest,
            eligible.c.config,
            eligible.c.round_pool,
            eligible.c.round_number,
            *(
                round_score_columns(eligible)
                if include_run_metrics
                else [
                    sa.func.avg(eligible.c.reward).label("score"),
                    sa.func.max(eligible.c.finished_at).label("completed_at"),
                    sa.func.count().label("covered_tasks"),
                ]
            ),
            *(
                (sa.func.sum(eligible.c.is_imported).label("imported_task_count"),)
                if include_run_metrics
                else ()
            ),
            sa.func.sum(eligible.c.is_outdated).label("older_version_task_count"),
            sa.func.array_agg(sa.distinct(eligible.c.credential_source)).label(
                "credential_sources"
            ),
            member_count.label("member_count"),
        )
        .group_by(
            eligible.c.config_digest,
            eligible.c.config,
            eligible.c.round_pool,
            eligible.c.round_number,
        )
        .cte("community_round_scores")
    )
    complete_rounds = (
        sa.select(rounds)
        .where(rounds.c.covered_tasks == rounds.c.member_count)
        .cte("complete_community_rounds")
    )
    round_total = (
        sa.select(sa.func.count().label("total"), member_count.label("member_count"))
        .select_from(complete_rounds)
        .cte("community_round_total")
    )
    candidate_eligible = eligible.alias("candidate_eligible_trial")
    # Bundle topology differs from the runner's environment.type/source_build;
    # comparing them would hide rounds a fresh launch on that lane can complete.
    blocking_missing_task = (
        sa.select(1)
        .select_from(CanonicalDatasetTask)
        .join(Task, pinned_task())
        .outerjoin(
            candidate_eligible,
            sa.and_(
                round_matches(candidate_eligible, rounds),
                candidate_eligible.c.task_id == CanonicalDatasetTask.task_id,
            ),
        )
        .where(
            CanonicalDatasetTask.dataset_id == dataset_id,
            candidate_eligible.c.task_id.is_(None),
            sa.or_(~public_task_clause(), ~readable),
        )
        .correlate(rounds)
        .exists()
    )
    # Every viewer, visitors included, sees communal progress; a round whose gap
    # holds a task this viewer cannot open is not offered to them.
    incomplete_rounds = (
        sa.select(rounds)
        .where(rounds.c.covered_tasks < rounds.c.member_count, ~blocking_missing_task)
        .cte("reachable_incomplete_community_rounds")
    )
    return DatasetRounds(eligible, complete_rounds, incomplete_rounds, round_total)


def round_shares(eligible: sa.CTE, selected: sa.CTE) -> tuple[sa.CTE, sa.CTE]:
    """The contributor and judge shares of each *selected* round, largest first."""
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
        .join(selected, round_matches(eligible, selected))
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
                        "user_id",
                        contributor_shares.c.contributor_user_id,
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
        .select_from(eligible)
        .join(selected, round_matches(eligible, selected))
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
    return round_contributors, round_judges


type RoundIdentity = tuple[str, str, int]


def round_identity(row: Mapping[Any, Any], prefix: str = "") -> RoundIdentity:
    """Keep rounds and pools of the same configuration distinct."""
    return (
        row[prefix + "config_digest"],
        row[prefix + "round_pool"],
        row[prefix + "round_number"],
    )


def round_input(row: Mapping[Any, Any], prefix: str = "") -> WorkflowInput:
    """Use the version representatives that contributed to this round's score."""
    counted = row[prefix + "counted"]
    return WorkflowInput(
        row[prefix + "config"],
        {UUID(grade): UUID(root) for grade, root in counted.items()},
    )


async def read_round_page(
    session: AsyncSession, query: sa.Select[Any], offered: sa.Subquery
) -> tuple[list[Mapping[Any, Any]], dict[RoundIdentity, dict[str, Any]]]:
    """Label live rounds with their peers. Only legacy stored rows need peer labels."""

    page = query.cte("round_window")
    stored = "workflows" in page.c
    peers = sa.select(offered).where(has_seats(offered.c.config))
    if stored:
        peers = peers.where(
            sa.exists().where(
                page.c.workflows.is_(None),
                page.c.published,
                ~page.c.dependencies_revoked,
            )
        )
    else:
        team = has_seats(page.c.config) | has_seats(page.c.progress_config)
        peers = peers.where(sa.exists().where(team))
    # DISTINCT would resolve the padding NULLs to text before UNION can type them.
    combined = sa.union_all(
        sa.select(page, *(sa.null().label("peer_" + col.key) for col in offered.c)),
        sa.select(*(sa.null() for _ in page.c), peers.distinct().subquery()),
    ).subquery()
    result = await session.execute(
        sa.select(combined).order_by(*complete_round_order(combined))
    )
    rows: list[Mapping[Any, Any]] = []
    inputs: dict[RoundIdentity, WorkflowInput] = {}
    for row in result.mappings().all():
        # Peers can sort first. Separate them before either reader takes rows[0].
        if row.get("peer_config_digest"):
            inputs[round_identity(row, "peer_")] = (
                WorkflowInput(row["peer_config"], {})
                if stored
                else round_input(row, "peer_")
            )
        else:
            rows.append(row)
            if not stored:
                for prefix in ("", "progress_"):
                    if row[prefix + "config_digest"]:
                        inputs[round_identity(row, prefix)] = round_input(row, prefix)
    metadata = (
        batch_metadata(item.config for item in inputs.values())
        if stored
        else await enriched_metadata(session, list(inputs.values()))
    )
    return rows, {
        key: meta.model_dump() for key, meta in zip(inputs, metadata, strict=True)
    }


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
    section: Literal["all", "completed", "progress"] = "all",
    held_round: DatasetRoundKey | None = None,
) -> DatasetLeaderboard:
    """Rank complete rounds; unknown cost/runtime reduce coverage, not eligibility."""
    found = await session.execute(
        sa.select(CanonicalDatasetTask.task_id, public_task_clause())
        .join(Task, Task.task_id == CanonicalDatasetTask.task_id)
        .where(CanonicalDatasetTask.dataset_id == dataset_id)
    )
    members = found.tuples().all()
    if not members:
        return DatasetLeaderboard([], 0, 0, None)
    # Only public members, as the community rounds use, so a hidden task's projection
    # never shows through the public page's status.
    updating, stale = await scores_state(
        session, [task_id for task_id, public in members if public]
    )

    relation = dataset_rounds(
        dataset_id,
        visible_to(principal),
        include_run_metrics=section != "progress",
        include_counted=True,
    )
    eligible, complete_rounds = relation.eligible, relation.complete
    incomplete_rounds, round_total = relation.incomplete, relation.total
    held_digests = (
        await _held_round_digests(session, dataset_id, held_round)
        if held_round is not None and section != "completed"
        else []
    )
    page = (
        sa.select(complete_rounds)
        .order_by(*complete_round_order(complete_rounds))
        .limit(limit)
        .offset(offset)
        .where(sa.true() if section != "progress" else sa.false())
        .cte("community_round_page")
    )
    incomplete_round_total = (
        sa.select(sa.func.count()).select_from(incomplete_rounds).scalar_subquery()
    )
    nearest = (
        _nearest_incomplete(
            incomplete_rounds, incomplete_offset, held_round, held_digests
        )
        .where(sa.true() if section != "completed" else sa.false())
        .cte("nearest_incomplete_community_round")
    )
    selected = sa.union(
        sa.select(*(page.c[key] for key in ROUND_KEYS)),
        sa.select(*(nearest.c[key] for key in ROUND_KEYS)),
    ).cte("selected_community_rounds")
    round_contributors, round_judges = round_shares(eligible, selected)
    progress_judges = round_judges.alias("progress_judges")
    progress_contributors = round_contributors.alias("progress_contributors")
    missing_eligible = eligible.alias("missing_eligible_trial")
    missing_round = nearest.alias("missing_round")
    missing_window = (
        sa.select(
            CanonicalDatasetTask.task_id.label("missing_task_id"),
            CanonicalDatasetTask.harbor_name.label("missing_task_name"),
            CanonicalDatasetTask.ordinal.label("missing_task_ordinal"),
            Task.version.label("missing_task_version"),
        )
        .select_from(CanonicalDatasetTask)
        .join(Task, pinned_task())
        .join(
            nearest,
            sa.true(),
        )
        .where(
            CanonicalDatasetTask.dataset_id == dataset_id,
            # Uncorrelated NOT IN, hashed once; an anti join or NOT EXISTS would rescan
            # the round's trials once per dataset task.
            # Review findings shown invalid: NOT IN meets no NULL, as the scope's
            # task_id is canonical_dataset_tasks.task_id, NOT NULL and inner-joined; the
            # planner hashes on the CTE's 1-row estimate, so even at the 64kB work_mem
            # floor the round's trials are scanned once.
            CanonicalDatasetTask.task_id.not_in(
                sa.select(missing_eligible.c.task_id).join(
                    missing_round, round_matches(missing_eligible, missing_round)
                )
            ),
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
            # One build serves every viewer, so a writer-only report is skipped.
            ~Analysis.owner_only,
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
    offered = sa.union_all(
        *(
            sa.select(*(rounds.c[key] for key in (*ROUND_KEYS, "config", "counted")))
            for rounds in (complete_rounds, incomplete_rounds)
        )
    ).subquery()
    result_rows, metadata = await read_round_page(
        session,
        sa.select(
            round_total.c.total,
            round_total.c.member_count.label("members"),
            *page.c,
            round_judges.c.judges,
            round_contributors.c.contributors,
            CompletedRound.round_id,
            latest_analysis.label("latest_analysis_id"),
            nearest.c.config_digest.label("progress_config_digest"),
            nearest.c.config.label("progress_config"),
            nearest.c.counted.label("progress_counted"),
            nearest.c.credential_sources.label("progress_credential_sources"),
            progress_judges.c.judges.label("progress_judges"),
            nearest.c.round_number.label("progress_round_number"),
            nearest.c.round_pool.label("progress_round_pool"),
            nearest.c.covered_tasks.label("progress_covered_tasks"),
            nearest.c.older_version_task_count.label(
                "progress_older_version_task_count"
            ),
            nearest.c.completed_at.label("progress_completed_at"),
            nearest.c.score.label("progress_score"),
            nearest.c.position.label("nearest_position"),
            progress_contributors.c.contributors.label("progress_contributors"),
            missing_tasks.label("progress_missing_tasks"),
            (incomplete_round_total if section != "completed" else sa.literal(0)).label(
                "progress_total"
            ),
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
        .outerjoin(round_judges, round_matches(page, round_judges))
        .outerjoin(round_contributors, round_matches(page, round_contributors))
        .outerjoin(progress_judges, round_matches(nearest, progress_judges))
        .outerjoin(
            progress_contributors, round_matches(nearest, progress_contributors)
        ),
        offered,
    )
    task_count = int(result_rows[0]["members"])
    if task_count == 0:
        return DatasetLeaderboard([], 0, 0, None)
    total = int(result_rows[0]["total"])
    observed = await observed_efforts(
        session,
        {
            digest
            for row in result_rows
            for digest in (row["config_digest"], row["progress_config_digest"])
            if digest
        },
    )
    # The total row survives an offset past the last page through the outer join; no
    # leaderboard item does.
    rows = [
        round_row(
            {**row, **metadata[round_identity(row)]},
            task_count=task_count,
            observed=observed,
        )
        for row in result_rows
        if row["config_digest"] is not None
    ]
    nearest_incomplete_round = None
    if result_rows[0]["nearest_position"] is not None:
        incomplete_offset = int(result_rows[0]["nearest_position"])
    if result_rows[0]["progress_config"] is not None:
        nearest_incomplete_round = progress_read(
            {
                key.removeprefix("progress_"): value
                for key, value in result_rows[0].items()
                if key.startswith("progress_")
            }
            | metadata[round_identity(result_rows[0], "progress_")],
            task_count=task_count,
            observed=observed,
            missing_limit=missing_limit,
            missing_offset=missing_offset,
        )
    return DatasetLeaderboard(
        rows,
        total,
        task_count,
        nearest_incomplete_round,
        int(result_rows[0]["progress_total"]),
        incomplete_offset,
        updating,
        stale,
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


def _levels(row: Mapping[Any, Any], observed: Mapping[str, Iterable[str]]) -> set[str]:
    """The efforts a round's configuration ran at, read live by the caller."""
    config = row["config"]
    return logged_levels(
        config["harness"], config["model_name"], observed.get(row["config_digest"], ())
    )


def _round_metadata(row: Mapping[str, Any]) -> dict[str, Any]:
    """Keep batch labels and resolve unlabelled configurations without a peer scan."""
    if row.get("competitor_kind"):
        return {
            key: row[key]
            for key in ("competitor_kind", "team", "step_scores")
            if key in row
        }
    return initial_metadata(row["config"]).model_dump()


def round_row(
    row: Mapping[Any, Any],
    *,
    task_count: int,
    observed: Mapping[str, Iterable[str]],
) -> DatasetLeaderboardRow:
    """One ranked round from its relation row, as a read or a stored row gives it."""
    return DatasetLeaderboardRow(
        configuration=public_configuration(
            row["config"], row["judges"], levels=_levels(row, observed)
        ),
        **_round_metadata(row),
        contributors=_contributors(row["contributors"]),
        round_number=row["round_number"],
        score=float(row["score"]),
        completed_at=row["completed_at"],
        task_count=task_count,
        retained_metrics=retained_metrics_from_row(row),
        cost_usd=float(row["cost_usd"]) if row["cost_covered_tasks"] else None,
        cost_covered_tasks=row["cost_covered_tasks"],
        runtime_seconds=(
            float(row["runtime_seconds"]) if row["runtime_covered_tasks"] else None
        ),
        runtime_covered_tasks=row["runtime_covered_tasks"],
        attempt_count=row["attempt_count"],
        imported_task_count=row["imported_task_count"],
        older_version_task_count=row["older_version_task_count"],
        round_id=row.get("round_id"),
        latest_analysis_id=row.get("latest_analysis_id"),
    )


def complete_round_order(rounds: Any) -> tuple[Any, ...]:
    """The board's order of complete rounds: best score first, then latest."""
    cols = getattr(rounds, "c", rounds)
    return (
        cols.score.desc(),
        cols.completed_at.desc(),
        cols.config_digest,
        cols.round_pool,
        cols.round_number,
    )


def incomplete_round_order(rounds: Any) -> tuple[Any, ...]:
    """The panel's order of incomplete rounds: most covered first, then earliest."""
    cols = getattr(rounds, "c", rounds)
    return (
        cols.covered_tasks.desc(),
        cols.round_number,
        cols.completed_at.desc(),
        cols.config_digest,
        cols.round_pool,
    )


async def _held_round_digests(
    session: AsyncSession, dataset_id: UUID, held: DatasetRoundKey
) -> list[str]:
    """The stored digests `progress_configuration` publishes as the held key's digest;
    matches `eligible` under `community_scope` without repeating `row_number()`."""
    if held.round_pool != "community":
        return []
    scope = community_scope(dataset_id)
    eligible_rows = _scoped_stored_trials(
        scope,
        _round_document(),
        Trial.evaluation_config_digest.label("config_digest"),
        scope.slot_task_id.label("slot_task_id"),
        scope.task_version.label("task_version"),
        cte_name="held_scoped_trials",
        root_alias_name="held_root_agent_job",
    ).subquery("held_eligible_trials")
    found = await session.execute(
        sa.select(eligible_rows.c.config, eligible_rows.c.config_digest)
        .distinct()
        .group_by(
            eligible_rows.c.config_digest,
            eligible_rows.c.config,
            eligible_rows.c.slot_task_id,
            eligible_rows.c.task_version,
        )
        .having(sa.func.count() >= held.round_number)
    )
    return [
        digest
        for config, digest in found.tuples()
        if progress_configuration(config, digest, [], [], levels=()).digest
        == held.config_digest
    ]


def _nearest_incomplete(
    rounds: Any, offset: int, held: DatasetRoundKey | None, digests: list[str]
) -> sa.Select[Any]:
    """The incomplete round the card shows and its place: the held round wherever it now
    sits, else the round at *offset*, ranked in the page statement's one snapshot."""
    if held is None or not digests:
        return (
            sa.select(rounds, sa.literal(offset).label("position"))
            .order_by(*incomplete_round_order(rounds))
            .limit(1)
            .offset(offset)
        )
    ranked = sa.select(
        rounds,
        (sa.func.row_number().over(order_by=incomplete_round_order(rounds)) - 1).label(
            "position"
        ),
    ).subquery("ranked_incomplete_round")
    is_held = sa.and_(
        ranked.c.config_digest.in_(digests),
        ranked.c.round_pool == held.round_pool,
        ranked.c.round_number == held.round_number,
    )
    return (
        sa.select(ranked)
        .where(sa.or_(is_held, ranked.c.position == offset))
        .order_by(sa.case((is_held, 0), else_=1), ranked.c.position)
        .limit(1)
    )


def progress_read(
    row: Mapping[str, Any],
    *,
    task_count: int,
    observed: Mapping[str, Iterable[str]],
    missing_limit: int,
    missing_offset: int,
) -> DatasetLeaderboardProgressRead:
    """The nearest incomplete round from its relation row, as a read or a stored row
    gives it; `missing_tasks` is already the window the caller asked for."""
    configuration = progress_configuration(
        row["config"],
        row["config_digest"],
        row["judges"],
        row["credential_sources"],
        levels=_levels(row, observed),
    )
    return DatasetLeaderboardProgressRead(
        **_round_metadata(row),
        configuration=configuration,
        contributors=_contributors(row["contributors"]),
        round_number=row["round_number"],
        round_key=DatasetRoundKey(
            config_digest=configuration.digest,
            round_pool=row["round_pool"],
            round_number=row["round_number"],
        ),
        covered_task_count=row["covered_tasks"],
        older_version_task_count=row["older_version_task_count"],
        task_count=task_count,
        latest_completed_at=row["completed_at"],
        score_so_far=float(row["score"]),
        missing_task_total=task_count - row["covered_tasks"],
        missing_task_limit=missing_limit,
        missing_task_offset=missing_offset,
        missing_tasks=[
            DatasetLeaderboardMissingTaskRead.model_validate(task)
            for task in row["missing_tasks"] or []
        ],
    )


def progress_configuration(
    document: dict[str, Any],
    digest: str,
    judges: list[dict[str, Any]],
    credential_sources: list[str],
    *,
    levels: Iterable[str],
) -> DatasetLeaderboardProgressConfigurationRead:
    """Project the route identity a contributor needs to add runs to this round; its
    credential route only when every trial so far ran on the same one."""
    configuration = DatasetLeaderboardProgressConfigurationRead.model_validate(
        {
            "digest": digest,
            "model_provider": document["model_provider"],
            "model_name": document["model_name"],
            "model_quantization": document.get("model_quantization"),
            "model_parameters": round_model_parameters(document),
            "model_load_settings": (
                published_load_settings(document.get("model_load_settings")) or None
            ),
            "harness": document["harness"],
            "harness_version": document["harness_version"],
            "reasoning_effort": document["reasoning_effort"],
            # Display only: `public_evaluation_configuration_digest` drops it.
            "effective_reasoning_effort": effective_effort(
                document["reasoning_effort"], levels
            ),
            "agent_options": document["agent_options"],
            "credential_source": (
                credential_sources[0] if len(credential_sources) == 1 else None
            ),
            "judges": [
                {**shown_judge(share["judge"]), "trial_count": share["trial_count"]}
                for share in judges
            ],
        }
    )
    configuration._stored_digest = digest
    if document.get("model_load_settings"):
        # The stored digest is over the argument text, so a guessed list could be
        # checked against it; publish one over the identity fields shown instead, plus
        # the environment, a lane identity that keeps rounds on two lanes apart.
        configuration.digest = public_evaluation_configuration_digest(
            {
                **configuration.model_dump(
                    mode="json",
                    exclude={"digest", "judges", "credential_source"},
                ),
                "environment": document["environment"],
            }
        )
    return configuration


def shown_judge(judge: dict[str, Any]) -> dict[str, Any]:
    """A judge as a round's progress shows it, before its trial count."""
    return {**public_judge(judge), **_judge_route(judge)}


def _judge_route(judge: dict[str, Any]) -> dict[str, Any]:
    """The judge's funding route, which a contributor needs to replay it."""
    return {
        "credential_source": judge.get("credential_source"),
        "credential_provider": judge.get("credential_provider"),
    }
