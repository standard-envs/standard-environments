"""Durable gateway-record deletion requests and account-deletion handoff."""

import sqlalchemy as sa
from alembic import op

revision = "c7b82a30e491"
down_revision = "4f8d2b7c9e11"
branch_labels = None
depends_on = None


def _kinds(value: str) -> None:
    """Replace the worker ask kind constraint."""
    op.drop_constraint(
        op.f("ck_gateway_sync_asks_kind"), "gateway_sync_asks", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_gateway_sync_asks_kind"), "gateway_sync_asks", value
    )


def upgrade() -> None:
    """Keep requests until their exact cutoff has been removed from storage."""
    _kinds("kind IN ('saved_key', 'se_key', 'record_switch', 'record_delete')")
    op.add_column(
        "gateway_call_records",
        sa.Column("object_created_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "gateway_call_deletions",
        sa.Column("user_id", sa.Text(), primary_key=True),
        sa.Column("cutoff", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "account_deleted", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("pending", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("generation", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.execute("""
        CREATE FUNCTION gateway_call_deletion_generation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            NEW.generation := OLD.generation + 1;
            RETURN NEW;
        END; $$;
        CREATE TRIGGER gateway_call_deletion_generation BEFORE UPDATE
        ON gateway_call_deletions FOR EACH ROW
        EXECUTE FUNCTION gateway_call_deletion_generation();
        CREATE FUNCTION gateway_call_deletion_ask() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.pending THEN
                INSERT INTO gateway_sync_asks (kind, subject)
                VALUES ('record_delete', NEW.user_id);
            END IF;
            RETURN NULL;
        END; $$;
        CREATE TRIGGER gateway_call_deletion_ask AFTER INSERT OR UPDATE
        ON gateway_call_deletions
        FOR EACH ROW EXECUTE FUNCTION gateway_call_deletion_ask();
        CREATE FUNCTION gateway_call_deletion_identity() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO gateway_call_deletions
                (user_id, cutoff, account_deleted, pending)
            SELECT user_id, now(), true, true FROM identities
            WHERE provider = NEW.provider AND subject = NEW.subject
            ON CONFLICT (user_id) DO UPDATE SET
                cutoff = greatest(gateway_call_deletions.cutoff, EXCLUDED.cutoff),
                account_deleted = true, pending = true;
            RETURN NULL;
        END; $$;
        CREATE TRIGGER gateway_call_deletion_identity AFTER INSERT ON identity_deletions
        FOR EACH ROW EXECUTE FUNCTION gateway_call_deletion_identity();
    """)


def downgrade() -> None:
    """Remove the handoff; objects and index rows remain untouched."""
    op.execute("DROP TRIGGER gateway_call_deletion_identity ON identity_deletions")
    op.execute("DROP FUNCTION gateway_call_deletion_identity()")
    op.drop_table("gateway_call_deletions")
    op.drop_column("gateway_call_records", "object_created_at")
    op.execute("DROP FUNCTION gateway_call_deletion_ask()")
    op.execute("DROP FUNCTION gateway_call_deletion_generation()")
    op.execute("DELETE FROM gateway_sync_asks WHERE kind = 'record_delete'")
    _kinds("kind IN ('saved_key', 'se_key', 'record_switch')")
