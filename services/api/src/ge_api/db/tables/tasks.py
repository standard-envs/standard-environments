"""Category C -- the task index (SPEC 7.1, SPEC 2).

The bundle is never in Postgres. It is a content-addressed blob in object
storage and `tasks` is the row that points at it: **one row per version,
identified by digest.** Editing a task writes a new digest and a new row;
nothing mutates in place. That single decision is where rl-studio's SCD-2
versioning across ~65 tables went, along with the 100KB `custom_fields` cap and
its S3-spill workaround.

Everything here besides the digest is *promoted* metadata. The rule for adding a
column: it must appear in a WHERE or an ORDER BY. Anything a human merely reads
comes from the bundle, because a column that only feeds a detail page is a
column that will eventually disagree with the bundle -- and the bundle is the
truth.

Task state is `ReviewState` rather than a second enum: a task's lifecycle *is*
the review pipeline, and two enums over one lifecycle drift (SPEC 7).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Final
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, created_at, digest_check, pg_enum
from ge_core.models.review import ReviewState
from ge_core.models.task import (
    GateError,
    GateOutcome,
    GateRung,
    TaskProvenance,
    TaskVisibility,
    default_visibility_for_new_tasks,
    gate_outcome,
)

GENERATED_ORIGIN_APPROVED: Final = "approved"
GENERATED_ORIGIN_UNAPPROVED: Final = "unapproved"


class Task(Base):
    """One immutable version of one task.

    `org` and `name` are Harbor's `PackageTaskId` shape and `digest` is Harbor's
    `DatasetTaskRef.digest`, so a row here converts to a Harbor task reference
    without translation -- which is the whole point of D11.

    Two unique constraints, doing different jobs:

    * `(org, name, version)` keeps the human-facing version counter honest.
    * `digest` alone makes ingest idempotent. Re-uploading identical bytes
      finds the existing row instead of creating a second one, which is the
      property that lets a contributor retry a failed submit without polluting
      the index. It is safe globally because `task.toml` -- and therefore the
      org and name -- is *inside* the hashed bundle: identical bytes cannot
      mean two different tasks.
    """

    __tablename__ = "tasks"
    __table_args__ = (
        sa.CheckConstraint(
            "runtime_image_policy IS NULL OR runtime_image_policy = 'on_demand'",
            name="runtime_image_policy",
        ),
        sa.UniqueConstraint("org", "name", "version"),
        sa.UniqueConstraint("digest"),
        sa.UniqueConstraint("task_id", "digest", name="uq_tasks_task_id_digest"),
        sa.UniqueConstraint(
            "task_id",
            "source_draft_revision_id",
            "digest",
            name="uq_tasks_task_source_draft_digest",
        ),
        sa.UniqueConstraint("source_draft_revision_id"),
        sa.CheckConstraint(
            "source_draft_revision_id IS NULL OR archive_digest IS NOT NULL",
            name="source_draft_requires_archive",
        ),
        sa.CheckConstraint(
            "runtime_verifier_environment_mode IS NULL OR "
            "runtime_verifier_environment_mode IN ('separate', 'shared')",
            name="runtime_verifier_environment_mode",
        ),
        # A version saved from a draft holds that revision's Harbor content; a fork
        # update may write the origin's entries (modes) onto its stored manifest.
        sa.ForeignKeyConstraint(
            ("source_draft_revision_id", "digest"),
            ("draft_revisions.revision_id", "draft_revisions.harbor_digest"),
            name="fk_tasks_source_draft_revision_digest",
            ondelete="RESTRICT",
        ),
        digest_check("digest"),
        digest_check("archive_digest"),
        sa.CheckConstraint("version >= 1", name="version_positive"),
        digest_check("forked_from_digest"),
        sa.CheckConstraint(
            "follow_origin IS NULL OR follow_origin IN ('manual', 'auto')",
            name="follow_origin_closed",
        ),
        sa.CheckConstraint(
            "follow_origin IS NULL OR forked_from_digest IS NOT NULL",
            name="follow_origin_fork_only",
        ),
        sa.CheckConstraint(
            "generated_origin IS NULL OR "
            f"generated_origin IN ('{GENERATED_ORIGIN_APPROVED}', "
            f"'{GENERATED_ORIGIN_UNAPPROVED}')",
            name="generated_origin_kind",
        ),
        sa.Index("ix_tasks_domain_state", "domain", "state"),
        sa.Index("ix_tasks_category_state", "category", "state"),
        # Every read path filters on visibility, and most of them filter on it
        # together with the owner -- "mine, or public, or shared with me". A
        # composite in that order serves both halves of the predicate from one
        # index.
        sa.Index("ix_tasks_visibility_contributor_id", "visibility", "contributor_id"),
        # Partial: lineage is queried as "show me the forks of X", and forks
        # will be a small minority of rows for a long time. Indexing 480
        # mostly-NULL values is paying for rows the query can never match.
        sa.Index(
            "ix_tasks_forked_from_digest",
            "forked_from_digest",
            postgresql_where=sa.text("forked_from_digest IS NOT NULL"),
        ),
        # GIN indexes: tag and app filters are the catalog's main query shape,
        # and array containment without one degrades to a sequential scan.
        sa.Index("ix_tasks_tags", "tags", postgresql_using="gin"),
        sa.Index("ix_tasks_app_slugs", "app_slugs", postgresql_using="gin"),
        sa.Index(
            "ix_tasks_current_recent",
            sa.desc("created_at"),
            sa.desc("task_id"),
            postgresql_where=sa.text("superseded_by_task_id IS NULL"),
        ),
        sa.Index(
            "ix_tasks_owner_current_recent",
            "contributor_id",
            sa.desc("created_at"),
            sa.desc("task_id"),
            postgresql_where=sa.text("superseded_by_task_id IS NULL"),
        ),
    )

    # A client-made sentinel key lets a publish's tasks go in as one INSERT returning
    # their rows, not one INSERT per task (14,042 for one publish on 2026-11-26).
    task_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        default=uuid4,
        server_default=sa.func.gen_random_uuid(),
        insert_sentinel=True,
    )
    org: Mapped[str] = mapped_column(sa.Text, nullable=False, index=True)
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Monotonic per (org, name). The digest is the identity; this is the label
    #: humans use, and deriving it at insert time is why it is not part of the
    #: content hash.
    version: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=1)
    #: **Harbor's** content hash (`harbor/publisher/packager.py`), which is what
    #: Harbor writes into every trial's `lock.json` as `task.digest`. This is
    #: the identity and the join key -- a row here converts to a
    #: `DatasetTaskRef` with no translation, which is what D11 actually buys.
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Where the bytes are: sha256 of the deterministic tar.gz in object
    #: storage. An address, not an identity. Nullable because a task can be
    #: indexed from a manifest before its archive is uploaded.
    archive_digest: Mapped[str | None] = mapped_column(sa.Text, index=True)
    #: Set only when review seals an immutable authored revision into this task.
    source_draft_revision_id: Mapped[UUID | None] = mapped_column(sa.Uuid)

    state: Mapped[ReviewState] = mapped_column(
        pg_enum(ReviewState, "review_state"),
        nullable=False,
        default=ReviewState.DRAFT,
        index=True,
    )
    #: Commercial eligibility (SPEC 8.6), deliberately *not* folded into
    #: `state`. The converted apex-agents corpus is accepted, runnable, and
    #: benchmark-grade while being unsellable -- a distinction `ReviewState`
    #: cannot carry, since every value it has is a point in one review
    #: lifecycle. Defaulted at the server so every pre-existing row and every
    #: ordinary submission stays `contributed`, and so an INSERT that forgets
    #: the column cannot accidentally create sellable inventory out of an
    #: import.
    provenance: Mapped[TaskProvenance] = mapped_column(
        pg_enum(TaskProvenance, "task_provenance"),
        nullable=False,
        default=TaskProvenance.CONTRIBUTED,
        server_default=TaskProvenance.CONTRIBUTED.value,
        index=True,
    )
    #: Who may read this version (D17, R1) -- a third axis, orthogonal to both
    #: `state` and `provenance`.
    #:
    #: Server-defaulted to `private`, which is the whole ruling in one word: an
    #: INSERT that forgets the column produces a task nobody but its author can
    #: see. The rule it replaces derived visibility from `state`, so publishing
    #: was a side effect of being reviewed and a contributor never chose it.
    #:
    #: Reads are filtered by `ge_api.services.visibility.visible_to`, in the
    #: query rather than in a route, so a new read path that forgets the filter
    #: returns nothing rather than everything. Writes into the three
    #: curation-only values are refused by `TASK_VISIBILITY_TRIGGER`.
    #:
    #: **Two defaults, doing two different jobs.** The Python-side `default` is
    #: `default_visibility_for_new_tasks` -- the single switch that decides what
    #: a newly created task gets, public today and `private` the moment real
    #: user identity exists. Wiring it here rather than at each call site is
    #: what makes the P4 flip one function instead of an audit of every write
    #: path. The `server_default` stays `private` and is deliberately *not* the
    #: switch: it is the floor for writes that never touch the ORM -- a
    #: migration, a fixture, a `psql` insert -- where the safe answer is the
    #: narrowest one. A raw INSERT can only ever under-share.
    visibility: Mapped[TaskVisibility] = mapped_column(
        pg_enum(TaskVisibility, "task_visibility"),
        nullable=False,
        default=default_visibility_for_new_tasks,
        server_default=TaskVisibility.PRIVATE.value,
        index=True,
    )
    #: NULL is never generated. Approved and unapproved both keep today's refusals.
    generated_origin: Mapped[str | None] = mapped_column(
        sa.Text,
        comment=(
            "NULL is never generated; approved and unapproved both keep "
            "today's refusals."
        ),
    )
    contributor_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    #: The `digest` of the version this one was forked from (SPEC 8.4g).
    #:
    #: A digest and not a `task_id` FK, for two reasons the spec is explicit
    #: about. Diagnostics join parent to fork by digest, so storing the id
    #: would mean a join through this table to get back to the value every
    #: consumer actually wants. And a fork must never be confusable with the
    #: parent version it came from -- an FK invites `ON DELETE` semantics that
    #: would either cascade a fork away with its parent or make the parent
    #: undeletable, and neither is a rule anyone asked for.
    #:
    #: Nullable, and null is the overwhelming majority: only forks carry it.
    #: The invariant that a fork *starts* `private` regardless of what its
    #: parent was is enforced at INSERT by `TASK_VISIBILITY_TRIGGER` rather
    #: than by a CHECK, because a CHECK would constrain the row forever and a
    #: fork must remain shareable later.
    forked_from_digest: Mapped[str | None] = mapped_column(sa.Text)
    #: Per-fork origin update setting (`manual` or `auto`); null inherits down chain.
    follow_origin: Mapped[str | None] = mapped_column(sa.Text)

    # --- promoted search metadata (queried, not merely displayed) ---------
    title: Mapped[str] = mapped_column(sa.Text, nullable=False)
    summary: Mapped[str | None] = mapped_column(sa.Text)
    #: Free-form by design: the catalog's domains are product data, and an enum
    #: here would mean a migration every time a new vertical appears.
    domain: Mapped[str | None] = mapped_column(sa.Text, index=True)
    #: Work type, independent of the subject-area `domain`.
    category: Mapped[str | None] = mapped_column(sa.Text)
    #: Matches Harbor's `Difficulty` vocabulary (easy/medium/hard/unknown) but
    #: is not constrained to it -- Harbor may add members, and a task we cannot
    #: index because their enum grew is a worse failure than a loose string.
    difficulty: Mapped[str | None] = mapped_column(sa.Text)
    #: `[metadata] case`: tasks naming one case are the same item under different
    #: graders (a review case's answer-key task and its LLM-judge copy).
    case_key: Mapped[str | None] = mapped_column(sa.Text)
    #: Validated task-owned review metadata; null marks versions indexed before support.
    review_metadata: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(sa.Text), nullable=False, server_default="{}"
    )
    #: `[ge] profile_version` from task.toml. NULL means plain Harbor, which is
    #: legal: our profile is additive and stock bundles must stay runnable
    #: (SPEC 3.1).
    profile_version: Mapped[str | None] = mapped_column(sa.Text)
    #: The `version` declared *inside* task.toml -- a format schema version, not
    #: a release. Tracked separately because a format bump is a migration event
    #: for this index.
    task_format_version: Mapped[str | None] = mapped_column(sa.Text)
    has_structured_prompt: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    has_golden_trajectory: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    #: Catalog apps the bundle declares. An array rather than a join table
    #: because it is only ever read back whole or matched with `&&`; see the
    #: note in `catalog.py` on where that line falls.
    app_slugs: Mapped[list[str]] = mapped_column(
        ARRAY(sa.Text), nullable=False, server_default="{}"
    )
    runtime_verifier_environment_mode: Mapped[str | None] = mapped_column(sa.Text)
    runtime_has_explicit_steps: Mapped[bool | None] = mapped_column(sa.Boolean)
    runtime_image_policy: Mapped[str | None] = mapped_column(sa.Text)
    runtime_image_references: Mapped[list[str] | None] = mapped_column(ARRAY(sa.Text))
    #: `RUNTIME_INDEX_REVISION` the runtime columns above were inspected under.
    runtime_index_revision: Mapped[int | None] = mapped_column(sa.Integer)
    #: What the bundle asks of a run (`DeclaredLimits`). NULL until indexed, on a limit
    #: it leaves out, and on all but names and size when Harbor would refuse the task.
    declared_agent_timeout_sec: Mapped[float | None] = mapped_column(sa.Float)
    declared_cpus: Mapped[int | None] = mapped_column(sa.Integer)
    declared_memory_mb: Mapped[int | None] = mapped_column(sa.Integer)
    declared_gpus: Mapped[int | None] = mapped_column(sa.Integer)
    declared_mcp_servers: Mapped[int | None] = mapped_column(sa.Integer)
    declared_env_names: Mapped[list[str] | None] = mapped_column(ARRAY(sa.Text))
    declared_instruction_bytes: Mapped[int | None] = mapped_column(sa.BigInteger)

    created_at: Mapped[datetime] = created_at()
    superseded_by_task_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id", ondelete="SET NULL")
    )

    @hybrid_property
    def qualified_name(self) -> str:
        """Harbor's `org/name` form.

        A hybrid rather than a plain property so it also works in a query
        (`where(Task.qualified_name == "acme/widget")`). Mirrors the computed
        field on `ge_core.models.task.TaskRecord` -- the same concept spelled
        two ways in two layers is how the layers start disagreeing.
        """
        return f"{self.org}/{self.name}"

    @qualified_name.inplace.expression
    @classmethod
    def _qualified_name_expression(cls) -> sa.ColumnElement[str]:
        return cls.org + "/" + cls.name


#: Name of the trigger that keeps unsellable tasks out of the marketplace.
#:
#: SPEC 8.6 says the converted corpus must not reach catalog listings or paid
#: delivery "without explicit promotion". A filter in the listing route would
#: satisfy that on the day it was written and stop satisfying it the first time
#: a second write path appears -- a CLI, a bulk importer, a fixture, an admin
#: backfill. The rule is about what may exist in the table, so it belongs to the
#: table, which is the same argument that made `ledger_entries` append-only in
#: the database rather than in a service.
#:
#: Promotion is therefore a real, visible act: set `tasks.provenance` to
#: `contributed` first, and the listing becomes possible. Nothing else opens it.
#:
#: DDL lives in the migration, not here, for the reason given on
#: `LEDGER_APPEND_ONLY_TRIGGER`: a migration is a historical record, and tests
#: assert the behaviour (an INSERT raises) rather than the text.
LISTING_PROVENANCE_TRIGGER = "trg_listings_sellable_provenance"

#: Name of the trigger that makes D17's ladder a guarantee rather than a habit.
#:
#: It does two jobs, both of them about what may *exist* in the table rather
#: than what a route may do -- the same argument that put
#: `LISTING_PROVENANCE_TRIGGER` and the ledger's append-only rule in the
#: database.
#:
#: On INSERT it derives the initial value, so no write path has to remember it:
#: a `benchmark_reference` row lands `benchmark` (R25 -- the imported corpus is
#: public and clonable, which is what makes it a teaching surface), and a row
#: carrying `forked_from_digest` lands `private` whatever its parent was
#: (SPEC 8.4g). The fork clause runs second and therefore wins, which is the
#: right precedence: forking a public benchmark task must not publish the fork.
#:
#: On UPDATE it refuses to *move* a task into `benchmark`, `listed`, or
#: `rfq_submitted` unless the thing those values record actually happened --
#: curation, an accepted review, or a real `rfq_submissions` row. That is the
#: half a route-level check cannot deliver: the moment a second write path
#: appears -- a CLI, a fixture, a bulk importer, an admin backfill -- a
#: route-level check is enforcing the rule for one caller out of five.
#:
#: DDL lives in the migration, for the reason given on
#: `LEDGER_APPEND_ONLY_TRIGGER`: a migration is a historical record, and the
#: tests assert the behaviour (an UPDATE raises) rather than the text.
TASK_VISIBILITY_TRIGGER = "trg_tasks_visibility"


class TaskShare(Base):
    """One user's access to one task version (D17, category B).

    Normalized with real foreign keys, because it is exactly the kind of table
    that a `shared_with` jsonb array on `tasks` would have replaced -- and then
    the first "which tasks am I shared on" query would have been a sequential
    scan with a containment operator, and the first revoked user would have
    been a read-modify-write race.

    **Editability is `can_edit` on this row, not a second enum value.**
    `TaskVisibility.COLLABORATIVE` says the task has collaborators; this column
    says which of them may write. Modelling "may edit" twice -- once as a
    visibility value, once per share -- guarantees the two disagree the first
    time someone is downgraded from editor to reader.

    **Shares key on `task_id`, and `task_id` is a version.** `tasks` is one row
    per version and editing writes a new row, so a share granted on version 3
    does not carry to version 4: the new version is a different `task_id` and
    inherits no rows here. That is a real consequence and it is asserted
    explicitly by `test_share_does_not_survive_a_new_version` rather than left
    to be discovered by the first contributor whose collaborator silently lost
    access on save. The alternative -- keying on `(org, name)` -- buys share
    durability at the price of having no foreign key at all, and an
    unreferential share row pointing at a task that no longer exists is a
    worse failure than a share that has to be re-granted. If the durability is
    judged more important later, it is a change to the share *service*
    (follow `superseded_by_task_id` forward on grant), not to this schema.
    """

    __tablename__ = "task_shares"

    task_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("tasks.task_id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: `true` is the `collaborative` rung of the ladder, `false` the `shared`
    #: one. Defaulted false at the server: a grant that forgets the column
    #: hands out read access, never write.
    can_edit: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    #: RESTRICT rather than CASCADE: deleting the granting user must not
    #: silently revoke access their collaborators are still relying on. Who
    #: granted what is also the only audit trail this table has.
    granted_by: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
    )
    granted_at: Mapped[datetime] = created_at()


class TaskOwnerTrust(Base):
    """An author's trust in one private version, admitting its on-demand builds.

    Exact-digest, like Skill2Env receipts; the rewards are the local gate it rests on.
    """

    __tablename__ = "task_owner_trusts"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("task_id", "digest"),
            ("tasks.task_id", "tasks.digest"),
            ondelete="CASCADE",
        ),
        digest_check("digest"),
    )

    task_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    trusted_by: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
    )
    nop_reward: Mapped[float] = mapped_column(sa.Float, nullable=False)
    oracle_reward: Mapped[float] = mapped_column(sa.Float, nullable=False)
    gate_checked_at: Mapped[datetime | None] = mapped_column(Timestamp)
    trusted_at: Mapped[datetime] = created_at()


class ValidityGateResult(Base):
    """The SPEC 3.4 gate, recorded per task version.

    Stored rather than recomputed for two reasons: it is the evidence behind the
    `validated` state, and re-running it costs a metered trial (SPEC 5.5).

    `passed` is a generated column, not application logic. All five checks must
    hold, and a partial pass is a failure rather than a warning -- putting that
    definition in the database means it cannot drift from
    `ge_core.models.task.ValidityGateResult.passed`, and no ingest path can
    write a row that claims to have passed a gate it did not.

    The nop/oracle pair is the load-bearing half: a task where a do-nothing
    agent scores above zero measures nothing, and one where the oracle scores
    below one cannot be solved. rl-studio had no equivalent check at all.

    A reward alone cannot express the third thing that pair can do, which is
    fail to produce an answer. An exception means no reward file was written, so
    the trial is **void, not failed** (SPEC 5.3a, R9) -- and once a number lands
    in `nop_reward`, "scored 0.0" and "voided" are the same row forever. The
    exception counts and `gate_error` are what keep them apart; `outcome` names
    the result for callers so the API, the CLI, and the web client do not each
    re-derive it.
    """

    __tablename__ = "validity_gate_results"
    __table_args__ = (
        digest_check("digest"),
        sa.ForeignKeyConstraint(
            ["evidence_history_id", "task_id"],
            ["gate_history.history_id", "gate_history.task_id"],
            name="fk_validity_gate_results_evidence_history_task",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("nop_exceptions >= 0", name="nop_exceptions_non_negative"),
        sa.CheckConstraint(
            "oracle_exceptions >= 0", name="oracle_exceptions_non_negative"
        ),
        # Detail without a code would be free text wearing a taxonomy's clothes:
        # unqueryable, and invisible to anything counting voids by cause.
        sa.CheckConstraint(
            "gate_error IS NOT NULL OR gate_error_detail IS NULL",
            name="gate_error_detail_requires_code",
        ),
    )

    task_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("tasks.task_id", ondelete="CASCADE"),
        primary_key=True,
    )
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)

    nop_reward: Mapped[float | None] = mapped_column(sa.Float)
    oracle_reward: Mapped[float | None] = mapped_column(sa.Float)
    canary_present: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    schema_valid: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    quality_check_passed: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    quality_check_notes: Mapped[str | None] = mapped_column(sa.Text)

    #: Exceptions Harbor reported on each rung. The spike measured "Exceptions
    #: 0" beside oracle 1.000 and nop 0.000 (SPEC 5.3a), and that third number
    #: is the one without which a void is indistinguishable from a zero: a
    #: trial that threw wrote no reward file at all, so it is void, not failed
    #: (R9). NULL means the runner has not said; 0 means it ran and threw
    #: nothing. `_write_gate` writes NULL deliberately.
    nop_exceptions: Mapped[int | None] = mapped_column(sa.Integer)
    oracle_exceptions: Mapped[int | None] = mapped_column(sa.Integer)
    #: A harness-level failure that produced no trial at all, as a code rather
    #: than a message. An enum because "how many tasks voided, and on what" has
    #: to be a query -- a `LIKE '%image%'` over free text stops being true the
    #: first time someone rewords an exception, and SPEC 8.4d requires voids to
    #: be excluded from metrics, which means counted. NULL means the harness did
    #: not fail; it must never come to mean "we do not know".
    gate_error: Mapped[GateError | None] = mapped_column(
        pg_enum(GateError, "gate_error")
    )
    #: The message behind the code, for a human reading one row.
    gate_error_detail: Mapped[str | None] = mapped_column(sa.Text)

    #: NULL until the gate has actually been run against the bundle. A gate that
    #: has never run and a gate that failed are different things, and the review
    #: queue needs to tell them apart.
    checked_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: The exact immutable history behind the current passing projection.
    #: NULL for partial/nonpassing gates and legacy rows.
    evidence_history_id: Mapped[UUID | None] = mapped_column(sa.Uuid)

    #: COALESCE, not a bare comparison: `nop_reward` is NULL before the gate has
    #: run, and `NULL = 0.0` is NULL rather than false, so the unwrapped
    #: expression would make `passed` NULL for a gate that has not run. Python's
    #: `None == 0.0` is False, and the two must agree -- a task the database
    #: calls "unknown" and `ge_core` calls "failed" is a task that gets reviewed
    #: by whichever one the caller happened to ask.
    #:
    #: The same reasoning extends to the two exception counts, which is why they
    #: are `COALESCE(..., 0) = 0` and not a bare `= 0`: NULL there means "the
    #: runner has not said", and a gate that has not run already fails on
    #: `nop_reward`. The COALESCE is a safety net, not the mechanism -- the
    #: runner writes `0` explicitly when a rung ran and threw nothing.
    #:
    #: `gate_error IS NULL` is the third addition and it is redundant in every
    #: row a correct runner can produce, because a harness failure leaves both
    #: rewards NULL. It is stated anyway so that "void implies not passed" is an
    #: invariant of the table rather than a property of the writer: a row can
    #: never simultaneously claim it passed and that the gate could not answer.
    passed: Mapped[bool] = mapped_column(
        sa.Boolean,
        sa.Computed(
            "gate_error IS NULL "
            "AND COALESCE(nop_exceptions, 0) = 0 "
            "AND COALESCE(oracle_exceptions, 0) = 0 "
            "AND COALESCE(nop_reward = 0.0, false) "
            "AND COALESCE(oracle_reward = 1.0, false) "
            "AND schema_valid AND quality_check_passed",
            persisted=True,
        ),
        nullable=False,
    )

    @property
    def outcome(self) -> GateOutcome:
        """This row's SPEC 8.4b meaning, from the shared vocabulary.

        A thin delegation to `ge_core.models.task.gate_outcome` rather than a
        second implementation. The CLI cannot import `ge_api`, so the function
        has to live in `ge_core` regardless -- and once it does, deriving the
        outcome a second time here is how the API and the CLI start disagreeing
        about whether a void trial is a zero.
        """
        return gate_outcome(
            checked_at=self.checked_at,
            nop_reward=self.nop_reward,
            oracle_reward=self.oracle_reward,
            nop_exceptions=self.nop_exceptions,
            oracle_exceptions=self.oracle_exceptions,
            gate_error=self.gate_error,
            canary_present=self.canary_present,
            schema_valid=self.schema_valid,
            quality_check_passed=self.quality_check_passed,
        )


class ValidityGateRun(Base):
    """One enqueued server-side gate run: which job is gating which task.

    It exists because a gate job and a lab's job are the same row in
    `job_submissions` and that row has no task. It cannot: a lab's job runs
    5,000 tasks, so a `task_id` column there would be null for the common case
    and misleading for the rest. A gate run is the special case -- exactly one
    task, by construction -- and this is where that fact is recorded.

    Recovering it from the trials instead was the alternative, and it fails on
    the case the gate exists to catch. `trials.task_id` is resolved from each
    trial's lock digest, so a run that produced trials is attributable for
    free; a run where the harness died before any trial existed produced no
    trials to read, and that is precisely when a `gate_error` has to be written
    (SPEC 8.4b, R9). A void that cannot be attributed to a task is a void that
    cannot be recorded.

    `digest` is the task's Harbor content digest **as it was when the run was
    requested**, and it is stored rather than joined for one reason: a task
    edited between enqueue and completion is a new `tasks` row with a new
    `task_id`, but a re-gate racing an edit can still land results against the
    row it was aimed at. The writer compares this against the task's current
    digest and refuses on a mismatch, which turns a silent wrong answer into a
    visible one.

    Rows are kept after the run finishes. They are the audit trail for "who
    spent what gating this task", which is a §5.5 question, and they cost one
    narrow row per gate attempt.
    """

    __tablename__ = "validity_gate_runs"
    __table_args__ = (
        digest_check("digest"),
        sa.CheckConstraint(
            "quality_estimated_usd IS NULL OR quality_estimated_usd >= 0",
            name="quality_estimated_usd_non_negative",
        ),
        sa.CheckConstraint(
            "num_nonnulls(task_id, draft_revision_id) = 1",
            name="exactly_one_subject",
        ),
        sa.ForeignKeyConstraint(
            ("task_id", "digest"),
            ("tasks.task_id", "tasks.digest"),
            name="fk_validity_gate_runs_task_digest",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ("draft_revision_id", "digest"),
            ("draft_revisions.revision_id", "draft_revisions.harbor_digest"),
            name="fk_validity_gate_runs_draft_revision_digest",
            ondelete="RESTRICT",
        ),
    )

    #: The queue row this gate run *is*. Primary key, so a job gates at most
    #: one task and the association cannot be duplicated by a retry.
    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: Indexed because "has this task been gated, and by what" is the question
    #: the review queue asks, and it asks it by task.
    task_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        nullable=True,
        index=True,
    )
    draft_revision_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        nullable=True,
        index=True,
    )
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    quality_estimated_usd: Mapped[float | None] = mapped_column(sa.Float)
    quality_credential_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("user_credentials.credential_id", ondelete="SET NULL"),
    )
    #: Which rung this job runs. One rung per job, because the two are not
    #: equivalent: nop is free and oracle is paid, and a task that fails nop
    #: must never reach the paid one (SPEC 3.4 -- the gate establishes that a
    #: task is in order *before* a real agent runs, and oracle is a real agent).
    #: So a gate is a ladder of one or two jobs, not one job with two agents.
    #:
    #: NULL means one job carried both agents: a run recorded before the ladder
    #: existed, or a Harbor-checks run, which also has a `harbor_check_runs` row.
    rung: Mapped[GateRung | None] = mapped_column(pg_enum(GateRung, "gate_rung"))
    oracle_authorized: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    #: The exact nop job whose clean result authorized this paid oracle rung.
    #: Unique across history: retrying terminal bookkeeping for that nop must
    #: recover this row, never authorize a second paid run.
    predecessor_job_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="RESTRICT"),
        nullable=True,
        unique=True,
    )
    #: Durable receipt for terminal gate bookkeeping. Unlike a passing history,
    #: this exists for every outcome, so a delayed old failure cannot overwrite
    #: a newer task verdict.
    result_recorded_at: Mapped[datetime | None] = mapped_column(Timestamp)
    requested_at: Mapped[datetime] = created_at()


class HarborCheckRun(Base):
    """One Harbor-checks press: its gate job ran nop and oracle, then analyze, check
    and lint on the same machine; the card is `report` read by `line_items`."""

    __tablename__ = "harbor_check_runs"
    __table_args__ = (
        sa.Index(
            "uq_harbor_check_runs_active_task",
            "task_id",
            unique=True,
            postgresql_where=sa.text("active AND task_id IS NOT NULL"),
        ),
        sa.Index(
            "uq_harbor_check_runs_active_draft",
            "draft_revision_id",
            unique=True,
            postgresql_where=sa.text("active AND draft_revision_id IS NOT NULL"),
        ),
        sa.Index(
            "ix_harbor_check_runs_task_latest",
            "task_id",
            sa.desc("active"),
            sa.desc("created_at"),
            sa.desc("job_id"),
            postgresql_where=sa.text("draft_revision_id IS NULL"),
        ),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("validity_gate_runs.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    task_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id", ondelete="CASCADE"), nullable=True
    )
    draft_revision_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("draft_revisions.revision_id", ondelete="SET NULL"),
        nullable=True,
    )
    active: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.true()
    )
    agent: Mapped[str] = mapped_column(sa.Text, nullable=False)
    model: Mapped[str] = mapped_column(sa.Text, nullable=False)
    harbor_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The tail's `harbor-checks.json`; NULL when it wrote none (cancelled, crashed).
    report: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    #: Every line of the card passed; NULL until the finished job is recorded.
    passed: Mapped[bool | None] = mapped_column(sa.Boolean)
    recorded_at: Mapped[datetime | None] = mapped_column(Timestamp)
    created_at: Mapped[datetime] = created_at()


class HarborCheckSweep(Base):
    """One benchmark press: the tasks in order, and the single job it is waiting on."""

    __tablename__ = "harbor_check_sweeps"
    __table_args__ = (
        sa.CheckConstraint(
            "source_kind IN ('dataset', 'custom')", name="harbor_sweep_source_known"
        ),
        sa.CheckConstraint(
            "status IN ('running', 'done', 'stopped', 'cancelled')",
            name="harbor_sweep_status_known",
        ),
        sa.CheckConstraint("next_index >= 0", name="harbor_sweep_index_nonnegative"),
        sa.Index("ix_harbor_check_sweeps_source", "source_kind", "source_id"),
        sa.Index(
            "ix_harbor_check_sweeps_one_running",
            "source_kind",
            "source_id",
            unique=True,
            postgresql_where=sa.text("status = 'running'"),
        ),
        sa.Index(
            "ix_harbor_check_sweeps_current_job",
            "current_job_id",
            postgresql_where=sa.text("status = 'running'"),
        ),
        sa.Index(
            "ix_harbor_check_sweeps_active_task_ids",
            "task_ids",
            postgresql_using="gin",
            postgresql_where=sa.text("status = 'running'"),
        ),
        sa.Index(
            "ix_harbor_check_sweeps_cancelled_current_job",
            "current_job_id",
            postgresql_where=sa.text(
                "status = 'cancelled' AND current_job_id IS NOT NULL"
            ),
        ),
    )

    sweep_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    source_kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    pressed_by: Mapped[str] = mapped_column(sa.Text, nullable=False)
    submitted_by: Mapped[str] = mapped_column(sa.Text, nullable=False)
    agent: Mapped[str] = mapped_column(sa.Text, nullable=False)
    model: Mapped[str] = mapped_column(sa.Text, nullable=False)
    picked_model: Mapped[str | None] = mapped_column(sa.Text)
    agent_options: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
    )
    credential_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    environment: Mapped[str] = mapped_column(sa.Text, nullable=False)
    estimated_usd: Mapped[float] = mapped_column(sa.Float, nullable=False)
    publish_images: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    task_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    job_ids: Mapped[list[UUID]] = mapped_column(
        ARRAY(sa.Uuid), nullable=False, server_default=sa.text("'{}'::uuid[]")
    )
    #: The task `current_job_id` is checking; the next claim moves it forward.
    next_index: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default=sa.text("0")
    )
    #: The job this sweep waits on. Null before the first claim and after it stops.
    current_job_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    status: Mapped[str] = mapped_column(
        sa.Text, nullable=False, server_default=sa.text("'running'")
    )
    stop_reason: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = created_at()
