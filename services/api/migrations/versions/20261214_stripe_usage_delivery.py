"""Record Stripe meter enrollment and delivery for compute ledger charges."""

import sqlalchemy as sa
from alembic import op

revision = "0c95837bf213"
down_revision = "b76e0c43ea59"
branch_labels = None
depends_on = None

_REFUSE_PAST = """
CREATE FUNCTION refuse_past_stripe_usage_from() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'stripe_usage_from % must be in the future',
    NEW.stripe_usage_from USING ERRCODE = 'check_violation';
END $$
"""


def upgrade() -> None:
    """Add the forward-only enrollment boundary and private delivery outbox."""
    op.add_column(
        "organizations", sa.Column("stripe_usage_from", sa.DateTime(timezone=True))
    )
    op.create_check_constraint(
        op.f("ck_organizations_stripe_usage_billable"),
        "organizations",
        "stripe_usage_from IS NULL OR kind <> 'internal'",
    )
    op.execute(_REFUSE_PAST)
    op.execute(
        "CREATE TRIGGER trg_organizations_stripe_usage_from_insert "
        "BEFORE INSERT ON organizations FOR EACH ROW "
        "WHEN (NEW.stripe_usage_from < clock_timestamp()) "
        "EXECUTE FUNCTION refuse_past_stripe_usage_from()"
    )
    op.execute(
        "CREATE TRIGGER trg_organizations_stripe_usage_from_update "
        "BEFORE UPDATE OF stripe_usage_from ON organizations FOR EACH ROW "
        "WHEN (NEW.stripe_usage_from IS DISTINCT FROM OLD.stripe_usage_from "
        "AND NEW.stripe_usage_from < clock_timestamp()) "
        "EXECUTE FUNCTION refuse_past_stripe_usage_from()"
    )
    op.create_table(
        "stripe_usage_deliveries",
        sa.Column(
            "entry_id",
            sa.Uuid(),
            sa.ForeignKey("ledger_entries.entry_id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("attempt_id", sa.Uuid(), nullable=False, unique=True),
        sa.Column(
            "organization_id",
            sa.Uuid(),
            sa.ForeignKey("organizations.organization_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("amount_usd_cents", sa.BigInteger(), nullable=False),
        sa.Column("identifier", sa.Text(), nullable=False, unique=True),
        sa.Column("event_occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.Text()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "amount_usd_cents > 0",
            name=op.f("ck_stripe_usage_deliveries_amount_positive"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'sent', 'failed_permanent')",
            name=op.f("ck_stripe_usage_deliveries_status_known"),
        ),
        sa.CheckConstraint(
            "attempts >= 0",
            name=op.f("ck_stripe_usage_deliveries_attempts_nonnegative"),
        ),
    )
    op.create_index(
        "ix_stripe_usage_deliveries_pending",
        "stripe_usage_deliveries",
        [sa.text("next_attempt_at NULLS FIRST"), "created_at"],
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    """Drop unused Stripe usage schema while preserving enrollment and history."""
    op.execute(
        "LOCK TABLE organizations, stripe_usage_deliveries IN ACCESS EXCLUSIVE MODE"
    )
    # bounded: two read-only existence checks, with no writes or iteration.
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM stripe_usage_deliveries)
             OR EXISTS (SELECT 1 FROM organizations
                        WHERE stripe_usage_from IS NOT NULL) THEN
            RAISE EXCEPTION 'cannot discard Stripe usage enrollment or history';
          END IF;
        END $$
        """)
    op.drop_table("stripe_usage_deliveries")
    op.execute(
        "DROP TRIGGER trg_organizations_stripe_usage_from_update ON organizations"
    )
    op.execute(
        "DROP TRIGGER trg_organizations_stripe_usage_from_insert ON organizations"
    )
    op.execute("DROP FUNCTION refuse_past_stripe_usage_from()")
    op.drop_constraint(
        op.f("ck_organizations_stripe_usage_billable"), "organizations", type_="check"
    )
    op.drop_column("organizations", "stripe_usage_from")
