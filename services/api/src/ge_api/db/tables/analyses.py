"""Published analyses of finished runs: a round, a run group, or a set of jobs."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget, PluginLaunch
from ge_api.db.base import Base, created_at, current_deployment, digest_check

_TARGET_KINDS = ", ".join(repr(kind.value) for kind in AnalysisTarget)
_STATUSES = ", ".join(repr(status.value) for status in AnalysisStatus)
_LAUNCHES = ", ".join(repr(launch.value) for launch in PluginLaunch)


class Analysis(Base):
    """One report a plugin wrote about a target, stored as a layer manifest in CAS;
    a target keeps every analysis, and a round analysis records the revision it read."""

    __tablename__ = "analyses"
    __table_args__ = (
        sa.Index(
            "ix_analyses_look_at",
            "look_at",
            postgresql_where=sa.text("look_at IS NOT NULL"),
        ),
        sa.CheckConstraint(
            f"target_kind IN ({_TARGET_KINDS})",
            name="target_kind_known",
        ),
        sa.CheckConstraint(
            "(target_kind = 'round') = (round_id IS NOT NULL)", name="round_target"
        ),
        sa.CheckConstraint(
            "(target_kind = 'run_group') = (group_id IS NOT NULL)",
            name="run_group_target",
        ),
        sa.CheckConstraint(
            "(round_id IS NULL) = (round_revision IS NULL)",
            name="round_revision_with_round",
        ),
        sa.CheckConstraint("round_revision > 0", name="round_revision_positive"),
        sa.CheckConstraint("file_count > 0", name="file_count_positive"),
        sa.CheckConstraint("unpacked_bytes >= 0", name="unpacked_bytes_nonnegative"),
        sa.CheckConstraint(
            "char_length(producer) BETWEEN 1 AND 200", name="producer_length"
        ),
        sa.CheckConstraint(
            "model IS NULL OR char_length(model) BETWEEN 1 AND 200",
            name="model_length",
        ),
        # Not `digest_check`: that marks a CAS root, and this digest names no object.
        sa.CheckConstraint(
            "membership_digest ~ '^sha256:[a-f0-9]{64}$'",
            name="membership_digest_shape",
        ),
        digest_check("manifest_digest"),
        sa.CheckConstraint(f"status IN ({_STATUSES})", name="status_known"),
        # A launched analysis has its tree once its run files the report.
        sa.CheckConstraint(
            "(status = 'ready') = (manifest_digest IS NOT NULL)", name="ready_has_tree"
        ),
        sa.CheckConstraint(
            "(manifest_digest IS NULL) = (file_count IS NULL) "
            "AND (file_count IS NULL) = (unpacked_bytes IS NULL)",
            name="tree_columns_together",
        ),
        sa.Index("ix_analyses_round_created", "round_id", "created_at"),
        sa.Index("ix_analyses_group_created", "group_id", "created_at"),
    )

    analysis_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    target_kind: Mapped[AnalysisTarget] = mapped_column(sa.Text, nullable=False)
    round_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("completed_rounds.round_id", ondelete="CASCADE")
    )
    round_revision: Mapped[int | None] = mapped_column(sa.Integer)
    #: The round's membership digest when the analysis read its current revision;
    #: NULL for an earlier revision, whose digest the round no longer holds.
    membership_digest: Mapped[str | None] = mapped_column(sa.Text)
    group_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("run_groups.group_id", ondelete="CASCADE")
    )
    baseline_analysis_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("analyses.analysis_id", ondelete="RESTRICT")
    )
    previous_analysis_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey(
            "analyses.analysis_id",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
    )
    manifest_digest: Mapped[str | None] = mapped_column(sa.Text)
    file_count: Mapped[int | None] = mapped_column(sa.Integer)
    unpacked_bytes: Mapped[int | None] = mapped_column(sa.BigInteger)
    status: Mapped[AnalysisStatus] = mapped_column(
        sa.Text, nullable=False, server_default=sa.text("'ready'")
    )
    agent: Mapped[str | None] = mapped_column(sa.Text)
    #: A launch's pick, copied from the plugin's settings at the click, so a later
    #: settings change never alters a queued run; NULL for an upload.
    picked_model: Mapped[str | None] = mapped_column(sa.Text)
    effort: Mapped[str | None] = mapped_column(sa.Text)
    credential_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("user_credentials.credential_id", ondelete="SET NULL")
    )
    owner_only: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    skill_overlay_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("skill_overlays.overlay_id")
    )
    error: Mapped[str | None] = mapped_column(sa.Text)
    #: False once a launch read a run no visitor may see: the report then goes only to
    #: admins and its launcher (`analysis_facts`).
    public_inputs: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.true()
    )
    #: The stack that launched this analysis; only its worker runs the plugin. NULL on
    #: a row an older API wrote, until the first worker to see it claims it.
    deployment: Mapped[str | None] = mapped_column(sa.Text, default=current_deployment)
    #: The Cloud Run execution running this plugin run; NULL for an upload.
    execution: Mapped[str | None] = mapped_column(sa.Text)
    #: When this run's workflow must next look at it; NULL when nothing is due.
    look_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: When its report's findings became rows (`analysis_findings`); NULL until then.
    findings_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: Token counts the CLI reported for the run; NULL when it reported none.
    input_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    cached_input_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    producer: Mapped[str] = mapped_column(sa.Text, nullable=False)
    model: Mapped[str | None] = mapped_column(sa.Text)
    submitted_by: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="SET NULL"), index=True
    )
    #: Billing organization; filled on insert by `trg_analyses_fill_organization`.
    organization_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("organizations.organization_id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    created_at: Mapped[datetime] = created_at()


class AnalysisJob(Base):
    """One job a `jobs` analysis read; the set is the target."""

    __tablename__ = "analysis_jobs"
    __table_args__ = (sa.Index("ix_analysis_jobs_job", "job_id"),)

    analysis_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("analyses.analysis_id", ondelete="CASCADE"),
        primary_key=True,
    )
    # Review (Codex, PR 814), shown invalid: job rows are never deleted; run deletion
    # (`delete_owned_runs`) keeps a tombstone and sets `purged_at`, so this never fires.
    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )


class AnalysisTrial(Base):
    """One trial a row-scoped `jobs` analysis read; when present, its jobs are read
    only for these trials, so one model of a multi-model run is analyzed alone."""

    __tablename__ = "analysis_trials"
    __table_args__ = (sa.Index("ix_analysis_trials_trial", "trial_id"),)

    analysis_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("analyses.analysis_id", ondelete="CASCADE"),
        primary_key=True,
    )
    trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
        primary_key=True,
    )


class AnalysisFile(Base):
    """One file of a ready analysis's report, so readers page rows by path instead of
    decoding its manifest; `narrative` marks what every reader of the analysis sees."""

    __tablename__ = "analysis_files"
    __table_args__ = (
        sa.CheckConstraint("char_length(path) > 0", name="path_present"),
        sa.CheckConstraint("size_bytes >= 0", name="size_nonnegative"),
    )

    analysis_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("analyses.analysis_id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: Byte order ("C"), so SQL pages and their `after` cursor follow one fixed order.
    path: Mapped[str] = mapped_column(sa.Text(collation="C"), primary_key=True)
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    #: The file mode its manifest recorded, returned with the file.
    mode: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    narrative: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)


class PluginCard(Base):
    """One shipped plugin's card as Zero reads it, written at API start; a trigger
    keeps `launch` on the switch `plugin_settings` saves."""

    __tablename__ = "plugin_cards"
    __table_args__ = (
        sa.CheckConstraint(f"launch IN ({_LAUNCHES})", name="launch_known"),
    )

    plugin: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    launch: Mapped[PluginLaunch] = mapped_column(sa.Text, nullable=False)
    #: The manifest's facts as the REST card names them; no pick.
    card: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: The manifest version's numbers, so an older release's start keeps a newer card.
    version_order: Mapped[list[int]] = mapped_column(
        sa.ARRAY(sa.Integer), nullable=False
    )


class PluginSourceDisplay(Base):
    """One plugin's safe saved-source view, advanced by each committed observation."""

    __tablename__ = "plugin_source_displays"
    __table_args__ = (sa.CheckConstraint("revision > 0", name="revision_positive"),)

    plugin: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    view: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    revision: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)


class PluginSettings(Base):
    """An admin's settings for one in-app plugin, keyed by its manifest name: who may
    launch it, and the run form's one-target pick its Admins-only runs use."""

    __tablename__ = "plugin_settings"
    __table_args__ = (
        sa.CheckConstraint(f"launch IN ({_LAUNCHES})", name="launch_known"),
    )

    plugin: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    launch: Mapped[PluginLaunch] = mapped_column(
        sa.Text, nullable=False, server_default=sa.text("'everyone'")
    )
    #: The CLI (a pinned row with run instructions) and the model id it is run with.
    agent: Mapped[str | None] = mapped_column(sa.Text)
    model: Mapped[str | None] = mapped_column(sa.Text)
    #: The picker's own model id (`model` may be the catalog's Harbor name instead),
    #: so the settings page reopens on the pick.
    picked_model: Mapped[str | None] = mapped_column(sa.Text)
    #: The picker's launch options; `reasoning_effort` becomes the CLI's effort.
    agent_options: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
    )
    #: An admin's own saved sign-in or API key, the credential Admins-only runs use.
    credential_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("user_credentials.credential_id", ondelete="SET NULL")
    )
    #: Whether the pick is a gateway route (`picks_through_gateway`), kept for Zero.
    via_gateway: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    updated_by: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="SET NULL")
    )
    updated_at: Mapped[datetime] = created_at()


class PluginRoleSettings(Base):
    """An admin's pick for one declared role of an Admins-only plugin (`[[roles]]` in
    its manifest), with the columns `plugin_settings` keeps for its implicit role."""

    __tablename__ = "plugin_role_settings"

    plugin: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("plugin_settings.plugin", ondelete="CASCADE"),
        primary_key=True,
    )
    role: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    agent: Mapped[str | None] = mapped_column(sa.Text)
    model: Mapped[str | None] = mapped_column(sa.Text)
    picked_model: Mapped[str | None] = mapped_column(sa.Text)
    agent_options: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
    )
    credential_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("user_credentials.credential_id", ondelete="SET NULL")
    )
    #: Whether the pick is a gateway route (`picks_through_gateway`), kept for Zero.
    via_gateway: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    updated_at: Mapped[datetime] = created_at()


class UserPluginPick(Base):
    """One person's own pick for one role of a plugin open to everyone: what their
    launches run on, with the columns `plugin_role_settings` keeps."""

    __tablename__ = "user_plugin_picks"

    user_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True
    )
    plugin: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    role: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    agent: Mapped[str | None] = mapped_column(sa.Text)
    model: Mapped[str | None] = mapped_column(sa.Text)
    picked_model: Mapped[str | None] = mapped_column(sa.Text)
    agent_options: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
    )
    credential_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("user_credentials.credential_id", ondelete="SET NULL")
    )
    #: Whether the pick is a gateway route (`picks_through_gateway`), kept for Zero.
    via_gateway: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    updated_at: Mapped[datetime] = created_at()


class UserPluginCredential(Base):
    """An owner's service credential choice. A null reference marks a deleted key."""

    __tablename__ = "user_plugin_credentials"
    __table_args__ = (
        sa.Index("ix_user_plugin_credentials_credential_id", "credential_id"),
    )

    user_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True
    )
    plugin: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    slot: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    credential_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("user_credentials.credential_id", ondelete="SET NULL")
    )


class AnalysisRolePick(Base):
    """A launch's pick for a role after the first, copied from the plugin's settings at
    the click; the first role's pick is the analysis row's own columns."""

    __tablename__ = "analysis_role_picks"
    __table_args__ = (sa.Index("ix_analysis_role_picks_credential", "credential_id"),)

    analysis_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("analyses.analysis_id", ondelete="CASCADE"),
        primary_key=True,
    )
    role: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    agent: Mapped[str] = mapped_column(sa.Text, nullable=False)
    model: Mapped[str] = mapped_column(sa.Text, nullable=False)
    picked_model: Mapped[str | None] = mapped_column(sa.Text)
    effort: Mapped[str | None] = mapped_column(sa.Text)
    credential_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("user_credentials.credential_id", ondelete="SET NULL")
    )


class AnalysisEvent(Base):
    """The event an `event` analysis ran for: its plugin, its key and the intake's
    verdict, which is the run's input. The key is unique per plugin, so a message
    delivered twice starts one run."""

    __tablename__ = "analysis_events"
    __table_args__ = (
        sa.UniqueConstraint("plugin", "event_key"),
        sa.Index("ix_analysis_events_plugin_issue", "plugin", "issue"),
    )

    # Review (PR 1643), by design: deleting a report takes its event row, as a delete
    # takes its children. That key can then run again only if its mail is read a second
    # time (a retried batch or an expired cursor) after the admin deleted the report.
    analysis_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("analyses.analysis_id", ondelete="CASCADE"),
        primary_key=True,
    )
    plugin: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The source's own id for the event (a Gmail message id).
    event_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    verdict: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: What several events about one problem share; None when the source names none.
    issue: Mapped[str | None] = mapped_column(sa.Text)
    #: What the plugin's `after` step reported for this run.
    outcome: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = created_at()


class PluginTriggerState(Base):
    """A value a triggered plugin keeps between calls (its intake cursor, the API's
    sign-in states); rows under `<plugin>/consumer` belong to the trigger consumer."""

    __tablename__ = "plugin_trigger_state"

    plugin: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    value: Mapped[str] = mapped_column(sa.Text, nullable=False)
    updated_at: Mapped[datetime] = created_at()


class AnalysisSource(Base):
    """An immutable source report selected for a comparison synthesis."""

    __tablename__ = "analysis_sources"
    analysis_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("analyses.analysis_id", ondelete="CASCADE"),
        primary_key=True,
    )
    source_analysis_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("analyses.analysis_id", ondelete="RESTRICT"),
        primary_key=True,
    )


class DeletedAnalysisTree(Base):
    """A deleted analysis's report root, kept until the content-store sweep reclaims
    the files no live row still reaches."""

    __tablename__ = "deleted_analysis_trees"
    __table_args__ = (
        # Not `digest_check`: that marks a live CAS root, and this one is being freed.
        sa.CheckConstraint(
            "manifest_digest ~ '^sha256:[a-f0-9]{64}$'", name="manifest_digest_shape"
        ),
    )
    manifest_digest: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    deleted_at: Mapped[datetime] = created_at()


class DeletedAnalysisRun(Base):
    """Retained deletion attribution and shutdown recovery, independent of live rows."""

    __tablename__ = "deleted_analysis_runs"

    analysis_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    deleted_by: Mapped[str] = mapped_column(sa.Text, nullable=False)
    submitted_by: Mapped[str | None] = mapped_column(sa.Text)
    credential_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    status: Mapped[str] = mapped_column(sa.Text, nullable=False)
    agent: Mapped[str | None] = mapped_column(sa.Text)
    input_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    cached_input_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    deployment: Mapped[str | None] = mapped_column(sa.Text)
    execution: Mapped[str | None] = mapped_column(sa.Text)
    deleted_at: Mapped[datetime] = created_at()


class AnalysisUsageFinalization(Base):
    """First observed final usage, independent of live analysis and deletion rows."""

    __tablename__ = "analysis_usage_finalizations"

    analysis_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    input_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    cached_input_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    recorded_at: Mapped[datetime] = created_at()
