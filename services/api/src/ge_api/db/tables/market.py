"""Category B -- marketplace, RFQ, access grants (SPEC 8.1, 8.2).

Harbor is not building this and does not intend to, so it is modelled entirely
on our own terms: normalized columns, real foreign keys, no jsonb anywhere.

Money is integer cents. The one float in the system is `cost_usd`, which is a
float because Harbor's is -- a measurement we inherit, not an obligation we owe.
Float cents produce settlement errors that no amount of rounding at the edges
fixes, and the errors surface as a contributor being paid the wrong amount.

`VerificationStandard` is a value object in `ge_core` and is flattened into
`rfqs` with a `verification_` prefix rather than given a table of its own. It has
no identity, is never shared between RFQs, and is always read with its parent --
a join table for it would buy nothing and cost a join on every RFQ page.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, created_at, pg_enum
from ge_core.models.market import (
    AccessSource,
    LicenseKind,
    ListingState,
    RfqState,
    RfqSubmissionState,
)


class Listing(Base):
    """An accepted task offered for sale."""

    __tablename__ = "listings"
    __table_args__ = (
        sa.CheckConstraint("price_usd_cents >= 0", name="price_non_negative"),
        sa.Index("ix_listings_state_published_at", "state", "published_at"),
    )

    listing_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    #: A specific accepted task *version*. Listing a task rather than a version
    #: would mean the thing a lab bought could change after they bought it.
    task_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id", ondelete="RESTRICT"), nullable=False
    )
    contributor_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    title: Mapped[str] = mapped_column(sa.Text, nullable=False)
    summary: Mapped[str | None] = mapped_column(sa.Text)
    price_usd_cents: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    license: Mapped[LicenseKind] = mapped_column(
        pg_enum(LicenseKind, "license_kind"), nullable=False, index=True
    )
    state: Mapped[ListingState] = mapped_column(
        pg_enum(ListingState, "listing_state"),
        nullable=False,
        default=ListingState.DRAFT,
    )
    published_at: Mapped[datetime | None] = mapped_column(Timestamp)
    created_at: Mapped[datetime] = created_at()


class ListingSampleTask(Base):
    """A free-preview task attached to a listing.

    Listed explicitly rather than derived, because "free preview" is a
    commercial decision the contributor makes per listing. Deriving it from,
    say, the first N tasks would give away whichever task happened to sort
    first (SPEC 8.1).
    """

    __tablename__ = "listing_sample_tasks"

    listing_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("listings.listing_id", ondelete="CASCADE"),
        primary_key=True,
    )
    task_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id", ondelete="CASCADE"), primary_key=True
    )


class ListingDomainTag(Base):
    """A catalog facet. Its own table because faceted browse queries it from
    the tag side, which an array column answers only with a scan."""

    __tablename__ = "listing_domain_tags"

    listing_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("listings.listing_id", ondelete="CASCADE"),
        primary_key=True,
    )
    tag: Mapped[str] = mapped_column(sa.Text, primary_key=True, index=True)


class AccessGrant(Base):
    """Task-granular access for one lab.

    Provenance lives on the grant rather than in a separate audit table -- this
    is the one commerce pattern rl-studio got right
    (`customer_workspace_task_access.source`), and it answers "why can they see
    this?" without a join.

    Granular per task rather than per listing because purchase, sample, and RFQ
    delivery all produce access at different granularities, and a grant that has
    to be interpreted differently depending on its source is a bug waiting for
    its first edge case.
    """

    __tablename__ = "access_grants"
    __table_args__ = (
        # Re-granting the same task from the same source is a no-op, not a
        # second grant. Revocation is a timestamp, so history survives.
        sa.UniqueConstraint("task_id", "lab_id", "source"),
        sa.CheckConstraint(
            "(source <> 'purchase' AND source <> 'sample') OR listing_id IS NOT NULL",
            name="listing_required_for_listing_sources",
        ),
        sa.CheckConstraint(
            "source <> 'rfq_delivery' OR rfq_id IS NOT NULL",
            name="rfq_required_for_rfq_delivery",
        ),
    )

    grant_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    task_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id", ondelete="CASCADE"), nullable=False
    )
    lab_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    source: Mapped[AccessSource] = mapped_column(
        pg_enum(AccessSource, "access_source"), nullable=False
    )
    listing_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("listings.listing_id", ondelete="SET NULL")
    )
    rfq_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("rfqs.rfq_id", ondelete="SET NULL")
    )
    granted_at: Mapped[datetime] = created_at()
    #: Revocation is a timestamp, not a delete: a lab that lost access still
    #: ran trials against the task, and those trials must stay explicable.
    revoked_at: Mapped[datetime | None] = mapped_column(Timestamp)


class Rfq(Base):
    """A lab's request for tasks.

    The `verification_*` columns are the acceptance bar, and they are explicit
    and machine-checkable on purpose. "High quality" in a spec document is
    unarguable after the fact; a calibration threshold and a required set of
    criterion kinds are things a submission either meets or does not.
    """

    __tablename__ = "rfqs"
    __table_args__ = (
        sa.CheckConstraint("target_volume >= 1", name="target_volume_positive"),
        sa.CheckConstraint(
            "price_band_min_usd_cents >= 0 AND price_band_max_usd_cents >= 0",
            name="price_band_non_negative",
        ),
        sa.CheckConstraint(
            "price_band_min_usd_cents <= price_band_max_usd_cents",
            name="price_band_ordered",
        ),
        sa.CheckConstraint(
            "verification_min_calibration_agreement IS NULL "
            "OR (verification_min_calibration_agreement >= 0.0 "
            "AND verification_min_calibration_agreement <= 1.0)",
            name="calibration_threshold_range",
        ),
        sa.CheckConstraint(
            "verification_min_gt_graded_trials >= 0",
            name="min_gt_graded_trials_non_negative",
        ),
    )

    rfq_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    lab_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    title: Mapped[str] = mapped_column(sa.Text, nullable=False)
    spec_markdown: Mapped[str] = mapped_column(sa.Text, nullable=False)
    state: Mapped[RfqState] = mapped_column(
        pg_enum(RfqState, "rfq_state"),
        nullable=False,
        default=RfqState.OPEN,
        index=True,
    )
    difficulty: Mapped[str | None] = mapped_column(sa.Text)
    target_volume: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    price_band_min_usd_cents: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    price_band_max_usd_cents: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)

    # --- VerificationStandard, flattened ---------------------------------
    verification_min_calibration_agreement: Mapped[float | None] = mapped_column(
        sa.Float
    )
    verification_require_golden_trajectory: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    verification_min_gt_graded_trials: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )

    deadline: Mapped[datetime | None] = mapped_column(Timestamp)
    created_at: Mapped[datetime] = created_at()


class RfqDomainTag(Base):
    __tablename__ = "rfq_domain_tags"

    rfq_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("rfqs.rfq_id", ondelete="CASCADE"), primary_key=True
    )
    tag: Mapped[str] = mapped_column(sa.Text, primary_key=True, index=True)


class RfqRequiredCriterionKind(Base):
    """One criterion kind an RFQ's submissions must include.

    Part of `VerificationStandard`, but a set rather than a scalar, so it gets a
    table where the scalars got columns.
    """

    __tablename__ = "rfq_required_criterion_kinds"

    rfq_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("rfqs.rfq_id", ondelete="CASCADE"), primary_key=True
    )
    criterion_kind: Mapped[str] = mapped_column(sa.Text, primary_key=True)


class RfqRequiredApp(Base):
    """A catalog app an RFQ's environments must use.

    Referenced by slug rather than app id, matching how a task bundle names
    apps -- the bundle is portable and cannot carry our primary keys.
    """

    __tablename__ = "rfq_required_apps"

    rfq_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("rfqs.rfq_id", ondelete="CASCADE"), primary_key=True
    )
    app_slug: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("catalog_apps.slug", ondelete="RESTRICT"),
        primary_key=True,
    )


class RfqSubmission(Base):
    """A contributor's claim on, and delivery against, an RFQ slot.

    Claiming is a distinct state from submitting so target volume can be
    reserved. Without it, ten contributors build the same task and nine waste
    metered runs they paid for out of their own balance (SPEC 5.5).

    Review runs through the ordinary pipeline; `submission_id` points at it
    rather than duplicating review state here, so there is one answer to "where
    is this in review".
    """

    __tablename__ = "rfq_submissions"
    __table_args__ = (
        sa.CheckConstraint(
            "agreed_price_usd_cents IS NULL OR agreed_price_usd_cents >= 0",
            name="agreed_price_non_negative",
        ),
        # A claimed-but-unsubmitted slot has no task, so this cannot be a plain
        # unique constraint over a nullable column -- it would collapse every
        # open claim into one.
        sa.Index(
            "uq_rfq_submissions_rfq_id_task_id",
            "rfq_id",
            "task_id",
            unique=True,
            postgresql_where=sa.text("task_id IS NOT NULL"),
        ),
        sa.CheckConstraint(
            "state = 'claimed' OR state = 'withdrawn' OR task_id IS NOT NULL",
            name="task_required_once_submitted",
        ),
    )

    rfq_submission_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    rfq_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("rfqs.rfq_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    contributor_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    task_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id", ondelete="SET NULL")
    )
    submission_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("submissions.submission_id", ondelete="SET NULL")
    )
    state: Mapped[RfqSubmissionState] = mapped_column(
        pg_enum(RfqSubmissionState, "rfq_submission_state"),
        nullable=False,
        default=RfqSubmissionState.CLAIMED,
    )
    agreed_price_usd_cents: Mapped[int | None] = mapped_column(sa.BigInteger)
    claimed_at: Mapped[datetime] = created_at()
    delivered_at: Mapped[datetime | None] = mapped_column(Timestamp)
