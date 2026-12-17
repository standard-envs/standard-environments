"""Private Stripe Checkout and usage delivery tied to ledger entries."""

from datetime import datetime
from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at

CheckoutStatus = Literal["open", "completed", "expired"]
StripeLedgerSource = Literal["checkout_session", "refund", "refund_failed", "dispute"]
StripeUsageStatus = Literal["pending", "sent", "failed_permanent"]
STRIPE_USAGE_PENDING = sa.text("status = 'pending'")


class StripeCheckoutSession(Base):
    """One organization owner's payment session, through fulfillment or expiry."""

    __tablename__ = "stripe_checkout_sessions"
    __table_args__ = (
        sa.CheckConstraint("amount_usd_cents > 0", name="amount_positive"),
        sa.CheckConstraint("currency = 'usd'", name="currency_usd"),
        sa.CheckConstraint(
            "status IN ('open', 'completed', 'expired')", name="status_known"
        ),
        sa.Index(
            "uq_stripe_checkout_sessions_payment_intent_id",
            "payment_intent_id",
            unique=True,
            postgresql_where=sa.text("payment_intent_id IS NOT NULL"),
        ),
        sa.Index(
            "uq_stripe_checkout_sessions_ledger_entry_id",
            "ledger_entry_id",
            unique=True,
            postgresql_where=sa.text("ledger_entry_id IS NOT NULL"),
        ),
        sa.Index(
            "ix_stripe_checkout_sessions_organization_created",
            "organization_id",
            sa.text("created_at DESC"),
        ),
    )

    checkout_session_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    organization_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("organizations.organization_id", ondelete="RESTRICT")
    )
    created_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT")
    )
    amount_usd_cents: Mapped[int] = mapped_column(sa.BigInteger)
    currency: Mapped[str] = mapped_column(sa.Text)
    status: Mapped[CheckoutStatus] = mapped_column(sa.Text)
    payment_intent_id: Mapped[str | None] = mapped_column(sa.Text)
    ledger_entry_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("ledger_entries.entry_id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = created_at()
    completed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class StripeLedgerEvent(Base):
    """The ledger entry posted for one economic object from Stripe."""

    __tablename__ = "stripe_ledger_events"
    __table_args__ = (
        sa.CheckConstraint(
            "source IN ('checkout_session', 'refund', 'refund_failed', 'dispute')",
            name="source_known",
        ),
        sa.CheckConstraint(
            "source = 'refund_failed' OR ledger_entry_id IS NOT NULL",
            name="ledger_entry_required",
        ),
    )

    source: Mapped[StripeLedgerSource] = mapped_column(sa.Text, primary_key=True)
    external_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    stripe_event_id: Mapped[str | None] = mapped_column(sa.Text)
    organization_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("organizations.organization_id", ondelete="RESTRICT")
    )
    ledger_entry_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("ledger_entries.entry_id", ondelete="RESTRICT"),
        unique=True,
    )
    created_at: Mapped[datetime] = created_at()


class StripeUsageDelivery(Base):
    """The send state of one immutable compute or transfer ledger charge."""

    __tablename__ = "stripe_usage_deliveries"
    __table_args__ = (
        sa.CheckConstraint("amount_usd_cents > 0", name="amount_positive"),
        sa.CheckConstraint(
            "status IN ('pending', 'sent', 'failed_permanent')", name="status_known"
        ),
        sa.CheckConstraint("attempts >= 0", name="attempts_nonnegative"),
        sa.CheckConstraint(
            "(attempt_id IS NOT NULL) <> (transfer_event_id IS NOT NULL)",
            name="exactly_one_source",
        ),
        sa.Index(
            "ix_stripe_usage_deliveries_pending",
            sa.text("next_attempt_at NULLS FIRST"),
            "created_at",
            postgresql_where=STRIPE_USAGE_PENDING,
        ),
    )

    entry_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("ledger_entries.entry_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    attempt_id: Mapped[UUID | None] = mapped_column(sa.Uuid, unique=True)
    transfer_event_id: Mapped[UUID | None] = mapped_column(sa.Uuid, unique=True)
    organization_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("organizations.organization_id", ondelete="RESTRICT")
    )
    amount_usd_cents: Mapped[int] = mapped_column(sa.BigInteger)
    identifier: Mapped[str] = mapped_column(sa.Text, unique=True)
    event_occurred_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    status: Mapped[StripeUsageStatus] = mapped_column(sa.Text, server_default="pending")
    attempts: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(sa.Text)
    updated_at: Mapped[datetime] = created_at()
    created_at: Mapped[datetime] = created_at()
