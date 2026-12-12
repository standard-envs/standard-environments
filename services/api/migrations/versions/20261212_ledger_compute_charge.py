"""Post compute charges to the ledger from an organization's enrollment (ADR-0039)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "f2aa6338ae87"
down_revision = "e7a4c19b2d50"
branch_labels = None
depends_on = None

_REFUSE_PAST = """
CREATE FUNCTION refuse_past_charges_from() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'charges_from % is already past: charges start now or later',
    NEW.charges_from USING ERRCODE = 'check_violation';
END $$
"""


def upgrade() -> None:
    """Add 'compute_charge', the boundary, NULL for every organization, and the
    triggers that keep it from reaching into the past, in one transaction."""
    # PostgreSQL 12+ adds an enum value inside a transaction, so a lost lock rolls it
    # back too and the runner replays the revision; nothing here uses the value.
    op.execute("ALTER TYPE ledger_entry_kind ADD VALUE IF NOT EXISTS 'compute_charge'")
    op.add_column(
        "organizations",
        sa.Column("charges_from", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(_REFUSE_PAST)
    # Not now(): that is the transaction's start, which a slow write outlives.
    op.execute(
        "CREATE TRIGGER trg_organizations_charges_from_insert "
        "BEFORE INSERT ON organizations FOR EACH ROW "
        "WHEN (NEW.charges_from < clock_timestamp()) "
        "EXECUTE FUNCTION refuse_past_charges_from()"
    )
    op.execute(
        "CREATE TRIGGER trg_organizations_charges_from_update "
        "BEFORE UPDATE OF charges_from ON organizations FOR EACH ROW "
        "WHEN (NEW.charges_from IS DISTINCT FROM OLD.charges_from "
        "AND NEW.charges_from < clock_timestamp()) "
        "EXECUTE FUNCTION refuse_past_charges_from()"
    )


def downgrade() -> None:
    """Refused while an organization is enrolled or a charge is posted;
    'compute_charge' stays a label (no DROP VALUE)."""
    # bounded: two EXISTS probes that stop at the first row; it writes nothing.
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM organizations WHERE charges_from IS NOT NULL)
             OR EXISTS (
               SELECT 1 FROM ledger_entries WHERE kind::text = 'compute_charge'
             ) THEN
            RAISE EXCEPTION
              'cannot downgrade: an organization is enrolled or a charge is posted';
          END IF;
        END $$
        """
    )
    op.execute("DROP TRIGGER trg_organizations_charges_from_update ON organizations")
    op.execute("DROP TRIGGER trg_organizations_charges_from_insert ON organizations")
    op.execute("DROP FUNCTION refuse_past_charges_from()")
    op.drop_column("organizations", "charges_from")
