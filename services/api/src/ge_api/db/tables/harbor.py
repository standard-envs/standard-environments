"""Category A -- records Harbor authors and we only receive (SPEC 7.1).

The storage rule here is the opposite of the one next door in the category B
modules, and both directions are load-bearing.

Harbor's `TrialResult` is validated upstream, immutable once written, and grows
fields with every release. Shredding it into forty columns would mean
renegotiating this schema against each of those releases, and silently dropping
whatever we did not think to model. So the whole validated document lands in
`harbor_payload` and only the fields we *filter, sort, or join on* become
columns. Adding a promoted column is cheap and reversible; recovering a field we
never stored is not.

Every promoted column is named for the Harbor field it carries, verbatim --
`n_cache_tokens`, not `cached_tokens`; `task_checksum`, not `bundle_digest`.
Renaming on the way in is how a codebase ends up with a translation layer nobody
can hold in their head (D11).

`agents` and `models` are dimension tables rather than repeated strings because
"every trial run by claude-code at any version" is a question the catalog asks
constantly. They are still category A: their content is Harbor's `AgentInfo` and
`ModelInfo`, we merely intern it.

    trials          TrialResult
    trial_rewards   VerifierResult.rewards, flattened to rows
    jobs            JobResult + JobStats
    datasets        DatasetManifest
    agents          AgentInfo
    models          ModelInfo
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, created_at, digest_check, pg_enum
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.models.market import CredentialSource
from ge_core.models.trial import CostMeasurementSource

#: Harbor's own fallback when `-m gpt-5.4` is passed with no `<provider>/`
#: prefix. Reusing their sentinel rather than NULL keeps the unique constraint
#: on (name, provider) working -- NULLs do not conflict with each other in
#: Postgres, so a nullable provider would let the same model be interned twice.
UNKNOWN_PROVIDER = "unknown"


class Agent(Base):
    """One `AgentInfo`: a harness at a version.

    There is no platform agent library (D7), so every row here names one of
    Harbor's built-ins or a task-scoped custom harness. That is the point --
    the table stays small because the agent set is not ours to grow.
    """

    __tablename__ = "agents"
    __table_args__ = (sa.UniqueConstraint("name", "version"),)

    agent_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = created_at()


class Model(Base):
    """One `ModelInfo`: a model name and the provider that served it."""

    __tablename__ = "models"
    __table_args__ = (sa.UniqueConstraint("name", "provider"),)

    model_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    provider: Mapped[str] = mapped_column(
        sa.Text, nullable=False, server_default=UNKNOWN_PROVIDER
    )
    created_at: Mapped[datetime] = created_at()


class Job(Base):
    """Harbor results or pre-ingest spend keyed by the platform's `job_id`.
    Harbor's own ID is retained, and `pass_at_k` stays in its payload."""

    __tablename__ = "jobs"

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    harbor_job_id: Mapped[UUID | None] = mapped_column(sa.Uuid)

    n_total_trials: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    n_completed_trials: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0
    )
    n_errored_trials: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    n_running_trials: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    n_pending_trials: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    n_cancelled_trials: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0
    )
    n_retries: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)

    n_input_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    n_cache_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    n_output_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    cost_usd: Mapped[float | None] = mapped_column(sa.Float)
    #: Where `cost_usd` came from (STA-177); NULL on a row written before the column.
    cost_measurement_source: Mapped[CostMeasurementSource | None] = mapped_column(
        pg_enum(CostMeasurementSource, "cost_measurement_source")
    )
    #: What the gateway metered on the job's judge key (STA-101); never in `cost_usd`.
    judge_cost_usd: Mapped[float | None] = mapped_column(sa.Float)

    started_at: Mapped[datetime | None] = mapped_column(Timestamp)
    updated_at: Mapped[datetime | None] = mapped_column(Timestamp)
    finished_at: Mapped[datetime | None] = mapped_column(Timestamp)

    #: The whole `JobResult`, minus `trial_results` -- those become `trials`
    #: rows, and duplicating a 5,000-trial array here would make the row
    #: unreadable and the table enormous for no query anyone runs.
    harbor_payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    ingested_at: Mapped[datetime] = created_at()

    @staticmethod
    def spend_only_payload() -> dict[str, bool]:
        """Mark a Job row written by metering before any result was ingested."""
        return {"_ge_terminal_spend_only": True}

    @hybrid_property
    def has_ingested_result(self) -> bool:
        """Rows that hold only metered spend still need a result."""
        return self.harbor_payload != self.spend_only_payload()

    @has_ingested_result.inplace.expression
    @classmethod
    def _has_ingested_result_expression(cls) -> sa.ColumnElement[bool]:
        """Distinguish spend-only rows from ingested results in queries."""
        return cls.harbor_payload != cls.spend_only_payload()


class Trial(Base):
    """One rollout, as we index it (`TrialResult`).

    `trial_id` is Harbor's `TrialResult.id`, reused rather than reassigned: a
    trial that means two different things in two systems is a debugging problem
    we can decline to create. It also makes ingest idempotent on primary key --
    re-reading a `result.json` cannot double-count.
    """

    __tablename__ = "trials"
    __table_args__ = (
        # No format check on `task_checksum`: Harbor emits bare hex there (the
        # deprecated `Task.checksum` dirhash), not the `sha256:<hex>` form. It
        # is stored verbatim because it is Harbor's field, in Harbor's shape.
        digest_check("task_digest"),
        digest_check("artifacts_digest"),
        digest_check("grader_task_digest"),
        sa.CheckConstraint(
            "grade_status IS NULL OR grade_status IN "
            "('complete', 'incomplete', 'withheld', 'errored')",
            name="grade_status_known",
        ),
        sa.Index("ix_trials_task_id_started_at", "task_id", "started_at"),
        sa.Index("ix_trials_agent_model", "agent_name", "model_name"),
        sa.Index(
            "ix_trials_evaluation_config_task",
            "evaluation_config_digest",
            "task_id",
            "finished_at",
        ),
        sa.UniqueConstraint("trial_id", "job_id", name="uq_trials_trial_id_job_id"),
        sa.CheckConstraint(
            "(cost_usd IS NULL) = (cost_measurement_source IS NULL)",
            name="cost_measurement_source_shape",
        ),
        sa.CheckConstraint(
            "reported_agent_version IS NULL "
            "OR length(reported_agent_version) BETWEEN 1 AND 64",
            name="reported_agent_version_bounded",
        ),
        sa.CheckConstraint(
            "agent_version_check IS NULL "
            "OR agent_version_check IN ('match', 'mismatch', 'unverified')",
            name="agent_version_check",
        ),
        sa.CheckConstraint(
            "(evaluation_config IS NULL) = (evaluation_config_digest IS NULL)",
            name="evaluation_config_complete",
        ),
        sa.CheckConstraint(
            "evaluation_config_digest IS NULL OR "
            "evaluation_config_digest ~ '^sha256:[0-9a-f]{64}$'",
            name="evaluation_config_digest",
        ),
        sa.CheckConstraint(
            "evaluation_config IS NULL OR evaluation_config_unrecorded IS NULL",
            name="evaluation_config_or_unrecorded",
        ),
        # Partial index: "which trials blew up" is a page in the workbench, and
        # the successful trials are the overwhelming majority of the table.
        sa.Index(
            "ix_trials_exception_type",
            "exception_type",
            postgresql_where=sa.text("exception_type IS NOT NULL"),
        ),
    )

    trial_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    job_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("jobs.job_id", ondelete="SET NULL"), index=True
    )

    owner_only: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    trial_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    trial_uri: Mapped[str | None] = mapped_column(sa.Text)

    # --- what was run -----------------------------------------------------
    #: Resolved from `task_digest` against `tasks.digest`. Nullable because a
    #: trial can legitimately run a bundle we have never indexed (a local task
    #: during development), and refusing to record that trial would lose the
    #: run rather than the ambiguity.
    task_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id", ondelete="SET NULL")
    )
    task_name: Mapped[str] = mapped_column(sa.Text, nullable=False, index=True)
    #: `TrialResult.task_checksum` verbatim -- Harbor's deprecated
    #: `Task.checksum`, a bare-hex dirhash over the task directory. Kept because
    #: it is what the result document says, and deliberately *not* used as a
    #: join key: it is a different value from the durable digest below.
    task_checksum: Mapped[str | None] = mapped_column(sa.Text, index=True)
    #: `task.digest` from the trial's `lock.json` -- Harbor's durable content
    #: hash, in `sha256:<hex>` form, and the value their own deprecation notice
    #: points at. This is what joins to `tasks.digest`.
    task_digest: Mapped[str | None] = mapped_column(sa.Text, index=True)
    #: Grader rubric task digest when distinct from the executed `task_digest`.
    grader_task_digest: Mapped[str | None] = mapped_column(sa.Text)
    #: Explicit rubric revision identifier captured at grading ingest.
    rubric_revision: Mapped[str | None] = mapped_column(sa.Text)
    #: Verifier completeness at ingest; distinct from trial_grades.status.
    grade_status: Mapped[str | None] = mapped_column(sa.Text)
    #: `TrialResult.source` -- the dataset a trial came from, and the key
    #: `JobStats` aggregates on. Promoted so "this suite's results" is a filter.
    dataset_source: Mapped[str | None] = mapped_column(sa.Text, index=True)

    agent_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("agents.agent_id", ondelete="RESTRICT")
    )
    agent_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    agent_version: Mapped[str | None] = mapped_column(sa.Text)
    model_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("models.model_id", ondelete="RESTRICT")
    )
    model_name: Mapped[str | None] = mapped_column(sa.Text)
    model_provider: Mapped[str | None] = mapped_column(sa.Text)
    #: The CLI's own `agent.model_name` from `trajectory.json` -- the model it
    #: actually ran, distinct from `model_name`'s requested alias (191).
    resolved_model_name: Mapped[str | None] = mapped_column(sa.Text)
    #: The CLI's own version from `trajectory.json`; null where it only echoes a pin.
    reported_agent_version: Mapped[str | None] = mapped_column(sa.Text)
    #: `VersionCheck` of a pinned release against that report; null when unpinned.
    agent_version_check: Mapped[str | None] = mapped_column(sa.Text)
    #: Public-safe evaluated settings used to decide whether community trials
    #: are comparable. Null means the retained evidence could not prove them.
    evaluation_config: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    evaluation_config_digest: Mapped[str | None] = mapped_column(sa.Text)
    #: `UnrecordedReason` label of the check that left `evaluation_config` null; null
    #: on a recorded trial and on one ingested before the label was kept.
    evaluation_config_unrecorded: Mapped[str | None] = mapped_column(sa.Text)

    #: "shared" | "separate" (D9). Promoted because the two-container topology
    #: is a claim we make about a task, and checking it is a query.
    verifier_environment_mode: Mapped[str | None] = mapped_column(sa.Text)
    #: NULL means the trial completed. The message and traceback stay in the
    #: payload -- we filter on the type, we read the rest.
    exception_type: Mapped[str | None] = mapped_column(sa.Text)

    started_at: Mapped[datetime | None] = mapped_column(Timestamp)
    finished_at: Mapped[datetime | None] = mapped_column(Timestamp)

    # --- token and cost totals; names are Harbor's (SPEC 5.5) -------------
    #: `n_input_tokens` carries Harbor's semantics: total input *including*
    #: cache, not input minus cache. Renaming it to something clearer here
    #: would make it disagree with every Harbor number a user compares against.
    n_input_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    n_cache_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    n_output_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    cost_usd: Mapped[float | None] = mapped_column(sa.Float)
    cost_measurement_source: Mapped[CostMeasurementSource | None] = mapped_column(
        pg_enum(CostMeasurementSource, "cost_measurement_source")
    )

    # --- ours -------------------------------------------------------------
    submitted_by: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="SET NULL"), index=True
    )
    #: Content-addressed trial artifact snapshot. Historical one-trial jobs
    #: store the canonical output root (trial directory plus Harbor log).
    artifacts_digest: Mapped[str | None] = mapped_column(sa.Text)
    credential_source: Mapped[CredentialSource] = mapped_column(
        pg_enum(CredentialSource, "credential_source"), nullable=False
    )

    harbor_payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    ingested_at: Mapped[datetime] = created_at()

    @property
    def retained_metrics(self) -> dict[str, Any] | None:
        """Retained usage coverage, absent when no projection was ingested."""
        return self.harbor_payload.get(RETAINED_METRICS_KEY)


class TrialKey(Base):
    """One key a trial carries: operators, every account, its submitter, a share of its
    run or a graded run's owner; an account reads it when its stored list holds one."""

    __tablename__ = "trial_keys"
    __table_args__ = (sa.Index("ix_trial_keys_key", "key", "trial_id"),)

    trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
        primary_key=True,
    )
    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)


class TrialSeatScorePart(Base):
    """One audience's part of a team trial's per-agent scores: root activity, the
    counted grade's overlay, or a regrade's link to its root. No raw report is here."""

    __tablename__ = "trial_seat_score_parts"
    __table_args__ = (
        sa.CheckConstraint(
            "payload IS NULL OR COALESCE(jsonb_typeof(payload) = 'object' "
            "AND jsonb_typeof(payload->'version') = 'number', false)",
            name="payload",
        ),
        sa.CheckConstraint(
            """(part = 'activity' AND subject_trial_id = root_trial_id
            AND subject_job_id IS NULL AND subject_purged IS NULL
            AND grade_trial_id IS NULL AND grade_job_id IS NULL
            AND grade_purged IS NULL AND payload IS NOT NULL)
            OR (part = 'counted' AND subject_trial_id = root_trial_id
            AND subject_job_id IS NULL AND subject_purged IS NULL
            AND grade_trial_id IS NOT NULL AND grade_job_id IS NOT NULL
            AND grade_purged IS NOT NULL AND payload IS NOT NULL)
            OR (part = 'root_link' AND subject_trial_id <> root_trial_id
            AND subject_job_id IS NOT NULL AND subject_purged IS NOT NULL
            AND grade_trial_id IS NULL AND grade_job_id IS NULL
            AND grade_purged IS NULL AND payload IS NULL)""",
            name="shape",
        ),
    )

    subject_trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
        primary_key=True,
    )
    part: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    subject_job_id: Mapped[UUID | None] = mapped_column(sa.Uuid, index=True)
    subject_purged: Mapped[bool | None] = mapped_column(sa.Boolean)
    root_trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    root_job_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)
    root_purged: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    grade_trial_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("trials.trial_id", ondelete="CASCADE"), index=True
    )
    grade_job_id: Mapped[UUID | None] = mapped_column(sa.Uuid, index=True)
    grade_purged: Mapped[bool | None] = mapped_column(sa.Boolean)
    #: A link carries SQL NULL: a JSON null would fail the table's checks.
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))


class TrialSeatScorePending(Base):
    """One write a job's score parts have not answered yet, by the scope it changed:
    Zero hides those parts until the run-list pass deletes the row."""

    __tablename__ = "trial_seat_score_pending"
    __table_args__ = (
        sa.CheckConstraint("scope IN ('activity', 'counted')", name="scope"),
    )

    job_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    scope: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: The ask of the writing commit; an older worker can answer it and leave this row.
    ask_id: Mapped[int] = mapped_column(
        sa.BigInteger, primary_key=True, autoincrement=False
    )


class TrialAnalysis(Base):
    """One durable Harbor trajectory analysis of one retained trial."""

    __tablename__ = "trial_analyses"
    __table_args__ = (digest_check("report_digest"), digest_check("bundle_digest"))

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    source_trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    analysis_trial_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("trials.trial_id", ondelete="SET NULL")
    )
    agent: Mapped[str] = mapped_column(sa.Text, nullable=False)
    model: Mapped[str] = mapped_column(sa.Text, nullable=False)
    wrapper_digest: Mapped[str | None] = mapped_column(sa.Text)
    bundle_digest: Mapped[str | None] = mapped_column(sa.Text)
    report_digest: Mapped[str | None] = mapped_column(sa.Text)
    report: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = created_at()
    result_recorded_at: Mapped[datetime | None] = mapped_column(Timestamp)


class TrialTranscriptProjection(Base):
    """A finished trial's transcript re-fold (181), computed once and kept, so a
    page view reads this row and never re-parses the transcript (SN-U7b)."""

    __tablename__ = "trial_transcript_projections"

    trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: The scrubbed `ProjectedTranscriptRead`; None when the trial is not eligible.
    document: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    version: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default=sa.text("1"), default=1
    )
    projected_at: Mapped[datetime] = created_at()


class TrialMetricProjection(Base):
    """Chart metrics bound to retained evidence and extractor version."""

    __tablename__ = "trial_metric_projections"
    trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("trials.trial_id", ondelete="CASCADE"), primary_key=True
    )
    source_revision: Mapped[str] = mapped_column(sa.Text, nullable=False)
    extractor_version: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    document: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class TrialActorMetricProjection(Base):
    """One seat's, step's or step seat's metrics within a trial, as the trial's own
    projection keeps them; an absent phase or actor is the empty string."""

    __tablename__ = "trial_actor_metric_projections"
    __table_args__ = (
        sa.CheckConstraint(
            "CASE kind WHEN 'seat' THEN phase = '' AND actor <> '' "
            "WHEN 'phase' THEN phase <> '' AND actor = '' "
            "WHEN 'step_seat' THEN phase <> '' AND actor <> '' ELSE false END",
            name="kind_names_its_key",
        ),
        sa.CheckConstraint(
            "status IN ('available', 'unavailable')", name="status_known"
        ),
    )

    trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("trials.trial_id", ondelete="CASCADE"), primary_key=True
    )
    phase: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    actor: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_revision: Mapped[str] = mapped_column(sa.Text, nullable=False)
    extractor_version: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    #: The masking rules and secrets `document` was scrubbed with.
    scrub_fingerprint: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: `unavailable` with no kept `document`: its trace was not read, or was too large
    #: to keep and gives only its tokens and cost.
    status: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: A total only when every call had a recorded amount; else `estimated_cost_usd`,
    #: which needs a price for every call. Neither is a subtotal.
    cost_usd: Mapped[float | None] = mapped_column(sa.Float)
    estimated_cost_usd: Mapped[float | None] = mapped_column(sa.Float)
    cost_source: Mapped[str | None] = mapped_column(sa.Text)
    priced_calls: Mapped[int | None] = mapped_column(sa.Integer)
    total_calls: Mapped[int | None] = mapped_column(sa.Integer)
    n_input_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    n_cache_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    n_cache_write_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    n_output_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    n_reasoning_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    wall_seconds: Mapped[float | None] = mapped_column(sa.Float)
    agent_seconds: Mapped[float | None] = mapped_column(sa.Float)
    #: The pair of the saved sessions, pooled over a seat's steps. The score drain shows
    #: a seat the gateway's while its calls are kept (ADR-0035).
    ttft_p50_ms: Mapped[float | None] = mapped_column(sa.Float)
    ttft_p90_ms: Mapped[float | None] = mapped_column(sa.Float)
    ttft_source: Mapped[str | None] = mapped_column(sa.Text)
    turns: Mapped[int | None] = mapped_column(sa.Integer)
    llm_calls: Mapped[int | None] = mapped_column(sa.Integer)
    truncated_turns: Mapped[int | None] = mapped_column(sa.Integer)
    tool_calls: Mapped[int | None] = mapped_column(sa.Integer)
    tool_errors: Mapped[int | None] = mapped_column(sa.Integer)
    skill_calls: Mapped[int | None] = mapped_column(sa.Integer)
    mcp_calls: Mapped[int | None] = mapped_column(sa.Integer)
    #: A step's own reward.
    score: Mapped[float | None] = mapped_column(sa.Float)
    document: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class HarnessRegistrySnapshot(Base):
    """The harness registry one image's Harbor and proof ledger produce (SN-U13),
    shared by every API replica of that image and overwritten by each refresh."""

    __tablename__ = "harness_registry_snapshots"

    #: `harness_registry_source_key`: what the snapshot is current for.
    source_key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: The snapshot document; None while no build for this key has succeeded.
    snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    #: Why the last build failed when no snapshot was there to keep.
    error: Mapped[str | None] = mapped_column(sa.Text)
    #: When a build last succeeded or was last attempted.
    attempted_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)


class TrialReward(Base):
    """One entry of `VerifierResult.rewards`, flattened into a row.

    A map inside jsonb is not queryable across trials. Flattening is what makes
    "every trial that scored below 0.5 on accuracy" a query rather than a scan
    of every payload in the table.

    `dimension` is rewardkit's reward name -- the subdirectory under `tests/`,
    or `"reward"` for a single-dimension task. It is *not* a criterion id:
    per-criterion detail lives in `reward-details.json` and joins to GT grades
    through `gt_grades.criterion_id` (SPEC 3.3).
    """

    __tablename__ = "trial_rewards"
    __table_args__ = (
        sa.Index("ix_trial_rewards_dimension_value", "dimension", "value"),
        sa.CheckConstraint("status IN ('scored', 'errored')", name="status"),
        sa.CheckConstraint(
            "(status = 'scored' AND value IS NOT NULL AND error IS NULL "
            "AND kind IS NULL) OR "
            "(status = 'errored' AND value IS NULL AND error IS NOT NULL "
            "AND btrim(error) <> '' "
            "AND kind IS NOT NULL AND btrim(kind) <> '')",
            name="outcome_shape",
        ),
        sa.CheckConstraint(
            "attempts IS NULL OR attempts >= 0", name="attempts_nonnegative"
        ),
    )

    trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
        primary_key=True,
    )
    dimension: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    value: Mapped[float | None] = mapped_column(sa.Float)
    status: Mapped[str] = mapped_column(
        sa.Text, nullable=False, server_default="scored"
    )
    error: Mapped[str | None] = mapped_column(sa.Text)
    attempts: Mapped[int | None] = mapped_column(sa.Integer)
    kind: Mapped[str | None] = mapped_column(sa.Text)


class TrialSeatGradeReport(Base):
    """The status of one grading trial's seat-score declaration."""

    __tablename__ = "trial_seat_grade_reports"
    __table_args__ = (
        sa.CheckConstraint(
            "status IN ('ok', 'unavailable', 'malformed', 'conflict')", name="status"
        ),
    )

    grade_trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
        primary_key=True,
    )
    contract_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    status: Mapped[str] = mapped_column(sa.Text, nullable=False)
    detail: Mapped[str | None] = mapped_column(sa.Text)
    updated_at: Mapped[datetime] = mapped_column(
        Timestamp, nullable=False, server_default=sa.func.now()
    )


class TrialSeatGrade(Base):
    """One seat's score or not-used marker from one grading trial."""

    __tablename__ = "trial_seat_grades"
    __table_args__ = (
        sa.CheckConstraint("length(btrim(seat_name)) > 0", name="seat_name_nonempty"),
        sa.CheckConstraint(
            "score IS NULL OR (score > '-Infinity'::float8 "
            "AND score < 'Infinity'::float8)",
            name="score_finite",
        ),
        sa.CheckConstraint(
            "NOT (score IS NOT NULL AND grader_not_used) "
            "AND (score IS NOT NULL OR grader_not_used)",
            name="score_or_not_used",
        ),
    )

    grade_trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trial_seat_grade_reports.grade_trial_id", ondelete="CASCADE"),
        primary_key=True,
    )
    seat_name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    score: Mapped[float | None] = mapped_column(sa.Float)
    grader_not_used: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )


class TrialTeamMember(Base):
    """Per-seat lifecycle, assignment evidence, usage, and trace ref for a trial."""

    __tablename__ = "trial_team_members"
    __table_args__ = (
        digest_check("trace_digest"),
        sa.CheckConstraint("length(btrim(seat_name)) > 0", name="seat_name_nonempty"),
        sa.CheckConstraint(
            "lifecycle_status IN ('completed', 'unassigned', 'startup_failed', "
            "'errored', 'timed_out', 'unknown')",
            name="lifecycle_status_known",
        ),
        sa.CheckConstraint(
            "assignment_count IS NULL OR assignment_count >= 0",
            name="assignment_count_nonnegative",
        ),
        sa.CheckConstraint(
            "n_steps IS NULL OR n_steps >= 0", name="n_steps_nonnegative"
        ),
        sa.CheckConstraint(
            "n_input_tokens IS NULL OR n_input_tokens >= 0",
            name="n_input_tokens_nonnegative",
        ),
        sa.CheckConstraint(
            "n_cache_tokens IS NULL OR n_cache_tokens >= 0",
            name="n_cache_tokens_nonnegative",
        ),
        sa.CheckConstraint(
            "n_output_tokens IS NULL OR n_output_tokens >= 0",
            name="n_output_tokens_nonnegative",
        ),
        sa.CheckConstraint(
            "cost_usd IS NULL OR cost_usd >= 0", name="cost_usd_nonnegative"
        ),
        sa.CheckConstraint(
            "unpriced_requests IS NULL OR unpriced_requests >= 0",
            name="unpriced_requests_nonnegative",
        ),
        sa.CheckConstraint("jsonb_typeof(labels) = 'object'", name="labels_is_object"),
        sa.CheckConstraint(
            "activity_state IS NULL OR activity_state IN "
            "('used', 'not_used', 'unknown')",
            name="activity_state_known",
        ),
    )

    trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
        primary_key=True,
    )
    seat_name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    role: Mapped[str | None] = mapped_column(sa.Text)
    labels: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb")
    )
    planned_cli: Mapped[str | None] = mapped_column(sa.Text)
    planned_model: Mapped[str | None] = mapped_column(sa.Text)
    planned_reasoning: Mapped[str | None] = mapped_column(sa.Text)
    observed_cli: Mapped[str | None] = mapped_column(sa.Text)
    observed_model: Mapped[str | None] = mapped_column(sa.Text)
    observed_version: Mapped[str | None] = mapped_column(sa.Text)
    observed_reasoning: Mapped[str | None] = mapped_column(sa.Text)
    lifecycle_status: Mapped[str] = mapped_column(sa.Text, nullable=False)
    assigned: Mapped[bool | None] = mapped_column(sa.Boolean)
    assignment_count: Mapped[int | None] = mapped_column(sa.Integer)
    startup_error: Mapped[str | None] = mapped_column(sa.Text)
    trajectory_path: Mapped[str | None] = mapped_column(sa.Text)
    n_steps: Mapped[int | None] = mapped_column(sa.Integer)
    n_input_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    n_cache_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    n_output_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    cost_usd: Mapped[float | None] = mapped_column(sa.Float)
    unpriced_requests: Mapped[int | None] = mapped_column(sa.Integer)
    trace_digest: Mapped[str | None] = mapped_column(sa.Text)
    activity_state: Mapped[str | None] = mapped_column(sa.Text)
    activity_provenance: Mapped[str | None] = mapped_column(sa.Text)


#: A dataset's name, organization and description in the pinned Python 3.13 lowercase
#: of its migration's `search_lower_v1`, spaced so no term spans two fields.
DATASET_SEARCH_TEXT = (
    "search_lower_v1(name || ' ' || org || ' ' || coalesce(description, ''))"
)


class Dataset(Base):
    """A `DatasetManifest`: a pinned collection of task versions.

    Benchmark suites are these (SPEC 8.3) -- a suite is a manifest, so composing
    one is writing a row here rather than inventing a parallel "suite" entity.

    `content_hash` is Harbor's `compute_content_hash()` over the sorted task and
    file digests, which is what makes a suite reproducible: same hash, same
    tasks, same everything.
    """

    __tablename__ = "datasets"
    __table_args__ = (
        # `NULLS NOT DISTINCT`: `version` is nullable, and two legacy imports
        # of the same unversioned corpus with the same content must collide
        # here exactly as two versioned ones would -- Postgres's default
        # treatment of NULL as "distinct from every other NULL" would let an
        # unversioned re-import through unnoticed.
        sa.UniqueConstraint(
            "name",
            "version",
            "content_hash",
            name="uq_datasets_name_version_content_hash",
            postgresql_nulls_not_distinct=True,
        ),
        # Referenced by `CanonicalDatasetPublication`'s exact FK back to the
        # legacy row it projects -- a publication cannot point at "some
        # dataset row with this id" independent of what that row currently
        # says its own name/version are.
        sa.UniqueConstraint(
            "dataset_id", "name", "version", name="uq_datasets_id_name_version"
        ),
    )

    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    #: Harbor's `org/name` form, kept whole. `org` is split out beside it
    #: because "everything published by this org" is a filter.
    name: Mapped[str] = mapped_column(sa.Text, nullable=False, index=True)
    org: Mapped[str] = mapped_column(sa.Text, nullable=False, index=True)
    version: Mapped[str | None] = mapped_column(sa.Text)
    schema_version: Mapped[str] = mapped_column(
        sa.Text, nullable=False, server_default="1.0"
    )
    description: Mapped[str | None] = mapped_column(sa.Text)
    content_hash: Mapped[str] = mapped_column(sa.Text, nullable=False)
    task_count: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)

    harbor_payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = created_at()
    #: What `GET /datasets` matches keywords in; deferred, and Zero does not publish it.
    search_text: Mapped[str] = mapped_column(
        sa.Text, sa.Computed(DATASET_SEARCH_TEXT, persisted=True), deferred=True
    )
