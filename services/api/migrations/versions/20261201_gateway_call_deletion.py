"""Durable gateway-record work, deletion requests and creation-time backfill."""

import sqlalchemy as sa
from alembic import op

revision = "c7b82a30e491"
down_revision = "4f8d2b7c9e11"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Protect new timestamps, queue old ones and retain deletion requests."""
    op.add_column(
        "gateway_call_records",
        sa.Column("object_created_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_gateway_call_records_object_created_at",
        "gateway_call_records",
        ["object_created_at"],
    )
    op.create_table(
        "gateway_call_work",
        sa.Column("work_id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('delete', 'backfill', 'expiry')",
            name=op.f("ck_gateway_call_work_kind"),
        ),
    )
    op.create_index(
        "ix_gateway_call_work_kind_subject", "gateway_call_work", ["kind", "subject"]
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
        CREATE FUNCTION gateway_call_work_wake() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('ge_worker_queues', 'queue:gateway-sync');
            RETURN NULL;
        END; $$;
        CREATE TRIGGER gateway_call_work_wake AFTER INSERT ON gateway_call_work
        FOR EACH ROW EXECUTE FUNCTION gateway_call_work_wake();
        CREATE FUNCTION gateway_call_record_missing_time() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            -- One ask per legacy insert: a pass reads its NULL rows once, so a row
            -- inserted mid-pass needs an ask the drain did not read and delete.
            INSERT INTO gateway_call_work (kind, subject)
            VALUES ('backfill', 'legacy');
            RETURN NULL;
        END; $$;
        CREATE TRIGGER gateway_call_record_missing_time AFTER INSERT
        ON gateway_call_records FOR EACH ROW
        WHEN (NEW.object_created_at IS NULL)
        EXECUTE FUNCTION gateway_call_record_missing_time();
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
            -- One waiting ask per user: a request changed mid-cleanup fails the
            -- generation fence, and the worker then queues the new request's ask.
            IF NEW.pending THEN
                INSERT INTO gateway_call_work (kind, subject)
                SELECT 'delete', NEW.user_id WHERE NOT EXISTS (
                    SELECT 1 FROM gateway_call_work
                    WHERE kind = 'delete' AND subject = NEW.user_id);
            END IF;
            RETURN NULL;
        END; $$;
        CREATE TRIGGER gateway_call_deletion_ask AFTER INSERT OR UPDATE
        ON gateway_call_deletions FOR EACH ROW
        EXECUTE FUNCTION gateway_call_deletion_ask();
        -- Review (#3097), shown invalid: a tombstone older than this trigger gets its
        -- request from the worker's reconcile, as tombstones_requiring_recovery picks
        -- every tombstoned owner with no request on each deployment's recovery pass.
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
    op.execute(
        "INSERT INTO gateway_call_work (kind, subject) SELECT 'backfill', 'legacy' "
        "WHERE EXISTS (SELECT 1 FROM gateway_call_records "
        "WHERE object_created_at IS NULL)"
    )


def downgrade() -> None:
    """Remove the handoff; objects and index rows remain untouched."""
    # Review (#3097), shown invalid: no workflow runs a downgrade, and a failed release
    # is never repaired by rolling back the schema (CLAUDE.md After merge rule 3); after
    # a later upgrade, the worker's reconcile requeues every tombstoned owner's request.
    op.execute("DROP TRIGGER gateway_call_deletion_identity ON identity_deletions")
    op.execute("DROP FUNCTION gateway_call_deletion_identity()")
    op.execute("DROP TRIGGER gateway_call_record_missing_time ON gateway_call_records")
    op.execute("DROP FUNCTION gateway_call_record_missing_time()")
    op.drop_table("gateway_call_deletions")
    op.drop_table("gateway_call_work")
    op.execute("DROP FUNCTION gateway_call_work_wake()")
    op.drop_index(
        "ix_gateway_call_records_object_created_at", table_name="gateway_call_records"
    )
    op.drop_column("gateway_call_records", "object_created_at")
    op.execute("DROP FUNCTION gateway_call_deletion_ask()")
    op.execute("DROP FUNCTION gateway_call_deletion_generation()")
