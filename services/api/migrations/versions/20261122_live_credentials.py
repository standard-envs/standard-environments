"""Wake the owner's vault when saved credential metadata changes."""

from alembic import op

revision = "c54b2a7e190f"
down_revision = "5d2c8e1a7b94"
branch_labels = None
depends_on = None

#: Only this revision's added table; shipped live-change registries stay frozen.
LIVE_TABLES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "user_credentials",
        "SELECT 'credentials:' || r.user_id",
        (
            "revoked_at",
            "is_default",
            "label",
            "fingerprint",
            "hint",
            "expires_at",
            "admin_credential_id",
            "stated_balance",
            "stated_balance_on",
        ),
    ),
)


def _function(table: str, subjects: str) -> str:
    """The table's notify function; its payload contains only the owner's subject."""
    return f"""
CREATE FUNCTION live_change_{table}() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    r {table}%ROWTYPE;
    subject text;
BEGIN
    IF TG_OP = 'DELETE' THEN r := OLD; ELSE r := NEW; END IF;
    FOR subject IN {subjects} LOOP
        IF subject IS NOT NULL THEN
            PERFORM pg_notify('ge_live_changes', subject);
        END IF;
    END LOOP;
    RETURN NULL;
END;
$$;
"""


def upgrade() -> None:
    """Add the credentials declaration's notify function and write/update triggers."""
    for table, subjects, columns in LIVE_TABLES:
        old = ", ".join(f"OLD.{c}" for c in columns)
        new = ", ".join(f"NEW.{c}" for c in columns)
        op.execute(_function(table, subjects))
        op.execute(
            f"""CREATE TRIGGER live_change_write AFTER INSERT OR DELETE ON {table}
                FOR EACH ROW EXECUTE FUNCTION live_change_{table}()"""
        )
        op.execute(
            f"""CREATE TRIGGER live_change_update AFTER UPDATE ON {table}
                FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
                EXECUTE FUNCTION live_change_{table}()"""
        )


def downgrade() -> None:
    """Remove this revision's triggers and notify function."""
    for table, _subjects, _columns in LIVE_TABLES:
        op.execute(f"DROP TRIGGER live_change_update ON {table}")
        op.execute(f"DROP TRIGGER live_change_write ON {table}")
        op.execute(f"DROP FUNCTION live_change_{table}()")
