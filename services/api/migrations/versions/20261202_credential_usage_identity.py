"""Invalidate stored allowance when a legacy writer changes provider or kind."""

from alembic import op

revision = "b7d2e6a93f18"
down_revision = "c7d4e1a9b2f6"
branch_labels = None
depends_on = None


def _replace_inputs(*, include_identity: bool) -> None:
    """Replace the installed input trigger while keeping its balance projection."""
    columns = (
        *(("provider", "kind") if include_identity else ()),
        "fingerprint",
        "stated_balance",
        "stated_balance_on",
        "revoked_at",
    )
    watched = ", ".join(columns)
    old = ", ".join(f"OLD.{column}" for column in columns)
    new = ", ".join(f"NEW.{column}" for column in columns)
    op.execute(f"""
        CREATE OR REPLACE FUNCTION credential_vault_inputs_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND ({old}) IS DISTINCT FROM ({new}) THEN
                NEW.usage_version := gen_random_uuid();
                NEW.usage_inputs_edited := true;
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
        DROP TRIGGER credential_vault_inputs ON user_credentials;
        CREATE TRIGGER credential_vault_inputs
        BEFORE INSERT OR UPDATE OF {watched} ON user_credentials FOR EACH ROW
        EXECUTE FUNCTION credential_vault_inputs_changed();
    """)


def upgrade() -> None:
    """Fence saved and in-flight allowance across provider and kind edits."""
    _replace_inputs(include_identity=True)
    _replace_usage_locks(scoped_owner=True)


def downgrade() -> None:
    """Restore the prior input trigger without discarding stored generations."""
    _replace_inputs(include_identity=False)
    _replace_usage_locks(scoped_owner=False)


def _replace_usage_locks(*, scoped_owner: bool) -> None:
    """Share the registry for owner-scoped writes while preserving legacy order."""
    declaration = (
        "DECLARE owner_id text := "
        "NULLIF(current_setting('ge.credential_usage_owner', true), '');"
        if scoped_owner
        else ""
    )
    lock = """
        PERFORM pg_advisory_xact_lock(
            hashtextextended('ge:secret-reference-registry', 0));
    """
    if scoped_owner:
        lock = f"""
            IF TG_OP IN ('INSERT', 'UPDATE') AND owner_id IS NOT NULL THEN
                PERFORM pg_advisory_xact_lock_shared(
                    hashtextextended('ge:secret-reference-registry', 0));
                PERFORM pg_advisory_xact_lock(
                    hashtextextended('ge:credential-usage-owner:' || owner_id, 0));
            ELSE
                {lock}
            END IF;
        """
    owner_filter = (
        "AND (NULLIF(current_setting('ge.credential_usage_owner', true), '') IS NULL"
        " OR user_id = current_setting('ge.credential_usage_owner', true))"
        if scoped_owner
        else ""
    )
    op.execute(f"""
        CREATE OR REPLACE FUNCTION credential_vault_usage_lock() RETURNS trigger
        LANGUAGE plpgsql AS $$
        {declaration}
        BEGIN
            -- A credential/user FK cascade already holds its parent row. Its
            -- usage DELETE must not take the registry lock in reverse order.
            IF TG_OP = 'DELETE' AND pg_trigger_depth() > 1 THEN
                RETURN NULL;
            END IF;
            {lock}
            RETURN NULL;
        END;
        $$;

        CREATE OR REPLACE FUNCTION credential_vault_usage_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            credential user_credentials%ROWTYPE;
        BEGIN
            SELECT * INTO credential FROM user_credentials
                WHERE credential_id = NEW.credential_id {owner_filter} FOR UPDATE;
            IF NOT FOUND OR credential.revoked_at IS NOT NULL
                OR NEW.fingerprint IS DISTINCT FROM credential.fingerprint
                OR NEW.stated_balance IS DISTINCT FROM credential.stated_balance
                OR NEW.stated_balance_on IS DISTINCT FROM credential.stated_balance_on
            THEN
                RETURN NULL;
            END IF;
            IF NEW.usage_version IS NULL THEN
                -- BEFORE INSERT fences old UPSERTs before their UPDATE arm.
                -- After any edit, only a check with a captured version can save.
                IF credential.usage_inputs_edited THEN
                    RETURN NULL;
                END IF;
            ELSIF NEW.usage_version <> credential.usage_version THEN
                RETURN NULL;
            END IF;
            IF TG_OP = 'UPDATE' THEN
                IF OLD.usage_version = credential.usage_version
                    AND NEW.checked_at <= OLD.checked_at THEN
                    RETURN NULL;
                END IF;
            END IF;
            NEW.usage_version := credential.usage_version;
            RETURN NEW;
        END;
        $$;
    """)
