"""Organization plans and balances the ledger keeps, and starting grants (ADR-0043)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "4ae6095e95ee"
down_revision = "c874a1f9e302"
branch_labels = None
depends_on = None

_PROVISION = """
CREATE FUNCTION provision_organization_billing() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  INSERT INTO organization_billing (organization_id) VALUES (NEW.organization_id)
  ON CONFLICT (organization_id) DO NOTHING;
  RETURN NULL;
END $$
"""

# Review finding (a missing billing row fails a whole close pass at commit) shown
# invalid: no code deletes an organization, the jobs and analyses it charges hold
# RESTRICT keys on it, and a retried pass reads charges_from again and posts nothing.
# 'organization:' is 13 characters, so the id starts at the 14th.
_BALANCE = """
CREATE FUNCTION organization_balance_from_ledger() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.credit_account LIKE 'organization:%' THEN
    UPDATE organization_billing
       SET balance_cents = balance_cents + NEW.amount_usd_cents
     WHERE organization_id = substr(NEW.credit_account, 14)::uuid;
    IF NOT FOUND THEN
      RAISE EXCEPTION 'ledger account % names no organization', NEW.credit_account
        USING ERRCODE = 'foreign_key_violation';
    END IF;
  END IF;
  IF NEW.debit_account LIKE 'organization:%' THEN
    UPDATE organization_billing
       SET balance_cents = balance_cents - NEW.amount_usd_cents
     WHERE organization_id = substr(NEW.debit_account, 14)::uuid;
    IF NOT FOUND THEN
      RAISE EXCEPTION 'ledger account % names no organization', NEW.debit_account
        USING ERRCODE = 'foreign_key_violation';
    END IF;
  END IF;
  RETURN NULL;
END $$
"""

_REFUSE_BALANCE_WRITE = """
CREATE FUNCTION refuse_balance_write() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'only a ledger entry moves an organization balance'
    USING ERRCODE = 'check_violation';
END $$
"""

# The enrolling write holds the organization's row, so two enrollments cannot both
# miss an earlier grant; a reversed grant still counts, so none is posted twice.
_STARTER_GRANT = """
CREATE FUNCTION post_starter_grant() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  account text := 'organization:' || NEW.organization_id;
  cents bigint := (SELECT amount_cents FROM starter_grant);
BEGIN
  IF cents IS NULL OR EXISTS (
    SELECT 1 FROM ledger_entries
     WHERE credit_account = account AND kind = 'starter_grant'
  ) THEN
    RETURN NULL;
  END IF;
  INSERT INTO ledger_entries (
    kind, amount_usd_cents, debit_account, credit_account, transaction_id,
    ref_type, ref_id, memo
  ) VALUES (
    'starter_grant', cents, 'platform:grants', account, gen_random_uuid(),
    'organization', NEW.organization_id, 'starter grant at enrollment'
  );
  RETURN NULL;
END $$
"""

_REFUSE_UNMIRRORED = """
CREATE FUNCTION refuse_unmirrored_reversal() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  reversed ledger_entries%ROWTYPE;
BEGIN
  SELECT * INTO reversed FROM ledger_entries WHERE entry_id = NEW.reverses_entry_id;
  IF NOT FOUND
     OR reversed.reverses_entry_id IS NOT NULL
     OR NEW.kind <> reversed.kind
     OR NEW.amount_usd_cents <> reversed.amount_usd_cents
     OR NEW.debit_account <> reversed.credit_account
     OR NEW.credit_account <> reversed.debit_account THEN
    RAISE EXCEPTION 'entry % is reversed only by its mirror, and never a reversal',
      NEW.reverses_entry_id USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$
"""

_BACKFILL = """
INSERT INTO organization_billing (organization_id, balance_cents)
SELECT o.organization_id, coalesce(sum(moved.cents), 0)
  FROM organizations o
  LEFT JOIN (
    SELECT credit_account AS account, amount_usd_cents AS cents
      FROM ledger_entries WHERE credit_account LIKE 'organization:%'
    UNION ALL
    SELECT debit_account, -amount_usd_cents
      FROM ledger_entries WHERE debit_account LIKE 'organization:%'
  ) moved ON moved.account = 'organization:' || o.organization_id
 GROUP BY o.organization_id
"""


def upgrade() -> None:
    """Add the grant kinds, the billing rows with their balances, and the triggers that
    keep them, in one transaction; nothing here uses the new kinds."""
    op.execute("ALTER TYPE ledger_entry_kind ADD VALUE IF NOT EXISTS 'starter_grant'")
    op.execute("ALTER TYPE ledger_entry_kind ADD VALUE IF NOT EXISTS 'credit_grant'")
    op.execute("CREATE TYPE organization_billing_plan AS ENUM ('prepaid')")
    op.create_table(
        "organization_billing",
        sa.Column(
            "organization_id",
            sa.Uuid(),
            sa.ForeignKey("organizations.organization_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "plan",
            postgresql.ENUM(name="organization_billing_plan", create_type=False),
            server_default="prepaid",
            nullable=False,
        ),
        sa.Column("balance_cents", sa.BigInteger(), server_default="0", nullable=False),
    )
    op.create_table(
        "starter_grant",
        sa.Column(
            "singleton", sa.Boolean(), server_default=sa.true(), primary_key=True
        ),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("singleton", name=op.f("ck_starter_grant_one_row")),
        sa.CheckConstraint(
            "amount_cents > 0", name=op.f("ck_starter_grant_amount_positive")
        ),
    )
    op.execute(_PROVISION)
    op.execute(
        "CREATE TRIGGER trg_organizations_billing AFTER INSERT ON organizations "
        "FOR EACH ROW EXECUTE FUNCTION provision_organization_billing()"
    )
    op.execute(_BALANCE)
    # At commit, so a pass closing many attempts holds no balance row while it works.
    op.execute(
        "CREATE CONSTRAINT TRIGGER trg_ledger_entries_balance "
        "AFTER INSERT ON ledger_entries DEFERRABLE INITIALLY DEFERRED "
        "FOR EACH ROW EXECUTE FUNCTION organization_balance_from_ledger()"
    )
    # bounded: one row per organization (11 on 2026-12-13) over ledger_entries (none
    # then); the two triggers above hold off writes to both tables until commit.
    op.execute(_BACKFILL)
    op.execute(_REFUSE_BALANCE_WRITE)
    # Depth 0 is a statement no trigger issued: anything but the ledger's own.
    op.execute(
        "CREATE TRIGGER trg_organization_billing_balance_insert "
        "BEFORE INSERT ON organization_billing FOR EACH ROW "
        "WHEN (NEW.balance_cents <> 0 AND pg_trigger_depth() < 1) "
        "EXECUTE FUNCTION refuse_balance_write()"
    )
    op.execute(
        "CREATE TRIGGER trg_organization_billing_balance_update "
        "BEFORE UPDATE OF balance_cents ON organization_billing FOR EACH ROW "
        "WHEN (NEW.balance_cents IS DISTINCT FROM OLD.balance_cents "
        "AND pg_trigger_depth() < 1) "
        "EXECUTE FUNCTION refuse_balance_write()"
    )
    op.execute(_STARTER_GRANT)
    op.execute(
        "CREATE TRIGGER trg_organizations_starter_grant_insert "
        "AFTER INSERT ON organizations FOR EACH ROW "
        "WHEN (NEW.kind = 'personal' AND NEW.charges_from IS NOT NULL) "
        "EXECUTE FUNCTION post_starter_grant()"
    )
    op.execute(
        "CREATE TRIGGER trg_organizations_starter_grant_update "
        "AFTER UPDATE OF charges_from ON organizations FOR EACH ROW "
        "WHEN (NEW.kind = 'personal' AND OLD.charges_from IS NULL "
        "AND NEW.charges_from IS NOT NULL) "
        "EXECUTE FUNCTION post_starter_grant()"
    )
    op.create_index(
        "uq_ledger_entries_reverses_entry_id",
        "ledger_entries",
        ["reverses_entry_id"],
        unique=True,
        postgresql_where=sa.text("reverses_entry_id IS NOT NULL"),
    )
    op.execute(_REFUSE_UNMIRRORED)
    op.execute(
        "CREATE TRIGGER trg_ledger_entries_reversal "
        "BEFORE INSERT ON ledger_entries FOR EACH ROW "
        "WHEN (NEW.reverses_entry_id IS NOT NULL) "
        "EXECUTE FUNCTION refuse_unmirrored_reversal()"
    )


def downgrade() -> None:
    """Drop the rules, the billing rows and the stored amount; the ledger keeps every
    entry, so an upgrade rebuilds the same balances. The kinds stay (no DROP VALUE)."""
    op.execute("DROP TRIGGER trg_ledger_entries_reversal ON ledger_entries")
    op.execute("DROP FUNCTION refuse_unmirrored_reversal()")
    op.drop_index("uq_ledger_entries_reverses_entry_id", table_name="ledger_entries")
    op.execute("DROP TRIGGER trg_organizations_starter_grant_update ON organizations")
    op.execute("DROP TRIGGER trg_organizations_starter_grant_insert ON organizations")
    op.execute("DROP FUNCTION post_starter_grant()")
    op.execute("DROP TRIGGER trg_ledger_entries_balance ON ledger_entries")
    op.execute("DROP FUNCTION organization_balance_from_ledger()")
    op.execute("DROP TRIGGER trg_organizations_billing ON organizations")
    op.execute("DROP FUNCTION provision_organization_billing()")
    op.drop_table("starter_grant")
    op.drop_table("organization_billing")
    op.execute("DROP FUNCTION refuse_balance_write()")
    op.execute("DROP TYPE organization_billing_plan")
