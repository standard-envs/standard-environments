"""Store safe vault usage and deployment options for owner-scoped Zero reads."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "f3a7c9e24b61"
down_revision = "e6a3f9d12c84"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Guard allowance snapshots across edits, concurrent checks and old writers."""
    op.add_column(
        "user_credentials",
        sa.Column(
            "usage_version",
            sa.Uuid(),
            nullable=False,
            server_default=sa.text("'00000000-0000-0000-0000-000000000000'::uuid"),
        ),
    )
    op.add_column(
        "user_credentials",
        sa.Column(
            "usage_changed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    # Stable ADD COLUMN defaults keep existing rows on PostgreSQL's fast-default path.
    op.alter_column(
        "user_credentials", "usage_version", server_default=sa.text("gen_random_uuid()")
    )
    op.alter_column(
        "user_credentials", "usage_changed_at", server_default=sa.func.clock_timestamp()
    )
    op.add_column("user_credentials", sa.Column("vault_usage", JSONB, nullable=True))
    op.add_column(
        "user_credentials", sa.Column("vault_stated_balance", JSONB, nullable=True)
    )
    op.add_column(
        "credential_usage_reads", sa.Column("usage_version", sa.Uuid(), nullable=True)
    )
    op.create_table(
        "credential_vault_options",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("options", JSONB, nullable=False),
        sa.Column("display_facts", JSONB, nullable=False),
    )
    op.execute("""
        CREATE FUNCTION credential_vault_usage_json(r credential_usage_reads)
        RETURNS jsonb LANGUAGE sql STABLE AS $$
            SELECT jsonb_build_object(
                'credential_id', r.credential_id, 'status', r.status,
                'detail', r.detail, 'windows', r.windows, 'balance', r.balance,
                'spent', r.spent, 'checked_at', r.checked_at)
        $$;
        UPDATE user_credentials SET vault_stated_balance = CASE
            WHEN stated_balance IS NULL OR stated_balance_on IS NULL THEN NULL
            ELSE jsonb_build_object('amount', stated_balance::text,
                                   'on', stated_balance_on::text) END
            WHERE stated_balance IS NOT NULL AND stated_balance_on IS NOT NULL;
        UPDATE credential_usage_reads r SET usage_version = c.usage_version
        FROM user_credentials c WHERE r.credential_id = c.credential_id
            AND c.revoked_at IS NULL AND r.fingerprint = c.fingerprint
            AND r.stated_balance IS NOT DISTINCT FROM c.stated_balance
            AND r.stated_balance_on IS NOT DISTINCT FROM c.stated_balance_on;
        UPDATE user_credentials c SET vault_usage = credential_vault_usage_json(r)
        FROM credential_usage_reads r WHERE r.credential_id = c.credential_id
            AND r.usage_version = c.usage_version;

        CREATE FUNCTION credential_vault_inputs_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND
                (OLD.fingerprint, OLD.stated_balance, OLD.stated_balance_on,
                 OLD.revoked_at) IS DISTINCT FROM
                (NEW.fingerprint, NEW.stated_balance, NEW.stated_balance_on,
                 NEW.revoked_at) THEN
                NEW.usage_version := gen_random_uuid();
                NEW.usage_changed_at := clock_timestamp();
                NEW.vault_usage := NULL;
            END IF;
            NEW.vault_stated_balance := CASE
                WHEN NEW.stated_balance IS NULL OR NEW.stated_balance_on IS NULL
                    THEN NULL
                ELSE jsonb_build_object('amount', NEW.stated_balance::text,
                                       'on', NEW.stated_balance_on::text) END;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER credential_vault_inputs
        BEFORE INSERT OR UPDATE OF fingerprint, stated_balance, stated_balance_on,
            revoked_at ON user_credentials FOR EACH ROW
        EXECUTE FUNCTION credential_vault_inputs_changed();

        -- Acquire the registry lock before report or credential rows, as edits do.
        CREATE FUNCTION credential_vault_usage_lock() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            -- A credential/user FK cascade already holds its parent row. Its
            -- usage DELETE must not take the registry lock in reverse order.
            IF TG_OP = 'DELETE' AND pg_trigger_depth() > 1 THEN
                RETURN NULL;
            END IF;
            PERFORM pg_advisory_xact_lock(
                hashtextextended('ge:secret-reference-registry', 0));
            RETURN NULL;
        END;
        $$;
        CREATE TRIGGER credential_vault_usage_lock
        BEFORE INSERT OR UPDATE OR DELETE ON credential_usage_reads
        FOR EACH STATEMENT EXECUTE FUNCTION credential_vault_usage_lock();

        CREATE FUNCTION credential_vault_usage_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            credential user_credentials%ROWTYPE;
            legacy boolean;
        BEGIN
            SELECT * INTO credential FROM user_credentials
                WHERE credential_id = NEW.credential_id FOR UPDATE;
            IF NOT FOUND OR credential.revoked_at IS NOT NULL
                OR NEW.fingerprint IS DISTINCT FROM credential.fingerprint
                OR NEW.stated_balance IS DISTINCT FROM credential.stated_balance
                OR NEW.stated_balance_on IS DISTINCT FROM credential.stated_balance_on
            THEN
                RETURN NULL;
            END IF;
            legacy := NEW.usage_version IS NULL;
            IF TG_OP = 'UPDATE' THEN
                -- An old UPSERT does not assign the version on its UPDATE arm.
                legacy := legacy OR (
                    NEW.usage_version IS NOT DISTINCT FROM OLD.usage_version
                    AND NEW.checked_at IS DISTINCT FROM OLD.checked_at);
            END IF;
            IF legacy THEN
                -- Legacy processes timestamp checks in UTC. This rolling-deploy
                -- path assumes their clocks and the database clock are synchronized.
                IF NEW.checked_at < credential.usage_changed_at THEN
                    RETURN NULL;
                END IF;
            ELSIF NEW.usage_version <> credential.usage_version THEN
                RETURN NULL;
            END IF;
            NEW.usage_version := credential.usage_version;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER credential_vault_usage_guard
        BEFORE INSERT OR UPDATE ON credential_usage_reads FOR EACH ROW
        EXECUTE FUNCTION credential_vault_usage_guard();

        CREATE FUNCTION credential_vault_usage_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                UPDATE user_credentials SET vault_usage = NULL
                    WHERE credential_id = OLD.credential_id;
                RETURN OLD;
            END IF;
            UPDATE user_credentials SET vault_usage = credential_vault_usage_json(NEW)
                WHERE credential_id = NEW.credential_id
                    AND usage_version = NEW.usage_version AND revoked_at IS NULL;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER credential_vault_usage_changed
        AFTER INSERT OR UPDATE OR DELETE ON credential_usage_reads FOR EACH ROW
        EXECUTE FUNCTION credential_vault_usage_changed();
    """)


def downgrade() -> None:
    """Remove the safe replica fields and restore the earlier usage write path."""
    for trigger in (
        "credential_vault_usage_changed",
        "credential_vault_usage_guard",
        "credential_vault_usage_lock",
    ):
        op.execute(f"DROP TRIGGER {trigger} ON credential_usage_reads")
        op.execute(f"DROP FUNCTION {trigger}()")
    op.execute("DROP TRIGGER credential_vault_inputs ON user_credentials")
    op.execute("DROP FUNCTION credential_vault_inputs_changed()")
    op.execute("DROP FUNCTION credential_vault_usage_json(credential_usage_reads)")
    op.drop_table("credential_vault_options")
    op.drop_column("credential_usage_reads", "usage_version")
    for column in (
        "vault_stated_balance",
        "vault_usage",
        "usage_changed_at",
        "usage_version",
    ):
        op.drop_column("user_credentials", column)
