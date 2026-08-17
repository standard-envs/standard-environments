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
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, created_at, digest_check, pg_enum
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance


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
        sa.UniqueConstraint("org", "name", "version"),
        sa.UniqueConstraint("digest"),
        digest_check("digest"),
        digest_check("archive_digest"),
        sa.CheckConstraint("version >= 1", name="version_positive"),
        sa.Index("ix_tasks_domain_state", "domain", "state"),
        # GIN indexes: tag and app filters are the catalog's main query shape,
        # and array containment without one degrades to a sequential scan.
        sa.Index("ix_tasks_tags", "tags", postgresql_using="gin"),
        sa.Index("ix_tasks_app_slugs", "app_slugs", postgresql_using="gin"),
    )

    task_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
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
    contributor_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )

    # --- promoted search metadata (queried, not merely displayed) ---------
    title: Mapped[str] = mapped_column(sa.Text, nullable=False)
    summary: Mapped[str | None] = mapped_column(sa.Text)
    #: Free-form by design: the catalog's domains are product data, and an enum
    #: here would mean a migration every time a new vertical appears.
    domain: Mapped[str] = mapped_column(sa.Text, nullable=False, index=True)
    #: Matches Harbor's `Difficulty` vocabulary (easy/medium/hard/unknown) but
    #: is not constrained to it -- Harbor may add members, and a task we cannot
    #: index because their enum grew is a worse failure than a loose string.
    difficulty: Mapped[str | None] = mapped_column(sa.Text)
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
    """

    __tablename__ = "validity_gate_results"
    __table_args__ = (digest_check("digest"),)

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
    #: NULL until the gate has actually been run against the bundle. A gate that
    #: has never run and a gate that failed are different things, and the review
    #: queue needs to tell them apart.
    checked_at: Mapped[datetime | None] = mapped_column(Timestamp)

    #: COALESCE, not a bare comparison: `nop_reward` is NULL before the gate has
    #: run, and `NULL = 0.0` is NULL rather than false, so the unwrapped
    #: expression would make `passed` NULL for a gate that has not run. Python's
    #: `None == 0.0` is False, and the two must agree -- a task the database
    #: calls "unknown" and `ge_core` calls "failed" is a task that gets reviewed
    #: by whichever one the caller happened to ask.
    passed: Mapped[bool] = mapped_column(
        sa.Boolean,
        sa.Computed(
            "COALESCE(nop_reward = 0.0, false) "
            "AND COALESCE(oracle_reward = 1.0, false) "
            "AND canary_present AND schema_valid AND quality_check_passed",
            persisted=True,
        ),
        nullable=False,
    )
