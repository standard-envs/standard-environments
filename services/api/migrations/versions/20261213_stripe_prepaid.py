"""Store Stripe Checkout sessions and the Stripe objects posted to the ledger."""

import sqlalchemy as sa
from alembic import op

revision = "b76e0c43ea59"
down_revision = "f3a8c6d21e94"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add prepaid Stripe objects and the ledger kinds that record their amounts."""
    op.execute("ALTER TYPE ledger_entry_kind ADD VALUE IF NOT EXISTS 'top_up'")
    op.execute("ALTER TYPE ledger_entry_kind ADD VALUE IF NOT EXISTS 'refund'")
    op.execute("ALTER TYPE ledger_entry_kind ADD VALUE IF NOT EXISTS 'dispute'")
    op.add_column("organizations", sa.Column("stripe_customer_id", sa.Text()))
    op.create_check_constraint(
        op.f("ck_organizations_stripe_customer_billable"),
        "organizations",
        "stripe_customer_id IS NULL OR kind <> 'internal'",
    )
    op.create_index(
        "uq_organizations_stripe_customer_id",
        "organizations",
        ["stripe_customer_id"],
        unique=True,
        postgresql_where=sa.text("stripe_customer_id IS NOT NULL"),
    )
    op.create_table(
        "stripe_checkout_sessions",
        sa.Column("checkout_session_id", sa.Text(), primary_key=True),
        sa.Column(
            "organization_id",
            sa.Uuid(),
            sa.ForeignKey("organizations.organization_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "created_by",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("amount_usd_cents", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("payment_intent_id", sa.Text()),
        sa.Column(
            "ledger_entry_id",
            sa.Uuid(),
            sa.ForeignKey("ledger_entries.entry_id", ondelete="RESTRICT"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "amount_usd_cents > 0",
            name=op.f("ck_stripe_checkout_sessions_amount_positive"),
        ),
        sa.CheckConstraint(
            "currency = 'usd'", name=op.f("ck_stripe_checkout_sessions_currency_usd")
        ),
        sa.CheckConstraint(
            "status IN ('open', 'completed', 'expired')",
            name=op.f("ck_stripe_checkout_sessions_status_known"),
        ),
    )
    for column in ("payment_intent_id", "ledger_entry_id"):
        op.create_index(
            f"uq_stripe_checkout_sessions_{column}",
            "stripe_checkout_sessions",
            [column],
            unique=True,
            postgresql_where=sa.text(f"{column} IS NOT NULL"),
        )
    op.create_index(
        "ix_stripe_checkout_sessions_organization_created",
        "stripe_checkout_sessions",
        ["organization_id", sa.text("created_at DESC")],
    )
    op.create_table(
        "stripe_ledger_events",
        sa.Column("source", sa.Text(), primary_key=True),
        sa.Column("external_id", sa.Text(), primary_key=True),
        sa.Column("stripe_event_id", sa.Text()),
        sa.Column(
            "organization_id",
            sa.Uuid(),
            sa.ForeignKey("organizations.organization_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "ledger_entry_id",
            sa.Uuid(),
            sa.ForeignKey("ledger_entries.entry_id", ondelete="RESTRICT"),
            unique=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "source IN ('checkout_session', 'refund', 'refund_failed', 'dispute')",
            name=op.f("ck_stripe_ledger_events_source_known"),
        ),
        sa.CheckConstraint(
            "source = 'refund_failed' OR ledger_entry_id IS NOT NULL",
            name=op.f("ck_stripe_ledger_events_ledger_entry_required"),
        ),
    )


def downgrade() -> None:
    """Drop unused Stripe schema only, keeping enum values and ledger history."""
    op.execute(
        "LOCK TABLE organizations, stripe_checkout_sessions, stripe_ledger_events "
        "IN ACCESS EXCLUSIVE MODE"
    )
    # bounded: three read-only existence checks, with no writes or iteration.
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM stripe_checkout_sessions)
             OR EXISTS (SELECT 1 FROM stripe_ledger_events)
             OR EXISTS (SELECT 1 FROM organizations
                         WHERE stripe_customer_id IS NOT NULL) THEN
            RAISE EXCEPTION 'cannot discard Stripe billing history';
          END IF;
        END $$
        """)
    op.drop_table("stripe_ledger_events")
    op.drop_table("stripe_checkout_sessions")
    op.drop_index("uq_organizations_stripe_customer_id", table_name="organizations")
    op.drop_constraint(
        op.f("ck_organizations_stripe_customer_billable"),
        "organizations",
        type_="check",
    )
    op.drop_column("organizations", "stripe_customer_id")
