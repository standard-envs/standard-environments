"""Stop rebuilding the endpoint display when only its label changes."""

from pathlib import Path
from runpy import run_path

from alembic import op

revision = "682208f07284"
down_revision = "a4d9e2f7c1b8"
branch_labels = None
depends_on = None


def _endpoint_function() -> str:
    """Write the scalar label on every edit; a label-only edit leaves the display."""
    original = run_path(
        str(Path(__file__).with_name("20261202_vault_endpoint_rows.py"))
    )
    changed = original["_changed"](
        tuple(field for field in original["_ENDPOINT_FIELDS"] if field != "label")
    )
    return f"""
        CREATE OR REPLACE FUNCTION vault_endpoint_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE dirty boolean;
        BEGIN
            IF NEW.revoked_at IS NOT NULL THEN
                DELETE FROM vault_endpoint_rows WHERE endpoint_id = NEW.endpoint_id;
                RETURN NEW;
            END IF;
            IF TG_OP = 'INSERT' THEN
                dirty := true;
            ELSE
                dirty := {changed};
            END IF;
            INSERT INTO vault_endpoint_rows AS target
                (endpoint_id, user_id, created_at, revoked_at, status,
                 last_seen_at, dirty_version, label)
            VALUES (NEW.endpoint_id, NEW.user_id, NEW.created_at, NEW.revoked_at,
                NEW.status::text,
                CASE WHEN NEW.access = 'relay' AND NEW.status = 'connected'
                    THEN NULL ELSE NEW.last_seen_at END,
                gen_random_uuid(), NEW.label)
            ON CONFLICT (endpoint_id) DO UPDATE SET
                user_id = EXCLUDED.user_id, created_at = EXCLUDED.created_at,
                revoked_at = EXCLUDED.revoked_at, status = EXCLUDED.status,
                last_seen_at = EXCLUDED.last_seen_at,
                label = EXCLUDED.label,
                display = CASE WHEN target.user_id IS DISTINCT FROM EXCLUDED.user_id
                    THEN NULL ELSE target.display END,
                dirty_version = CASE WHEN dirty THEN EXCLUDED.dirty_version
                    ELSE target.dirty_version END;
            IF dirty THEN
                PERFORM pg_notify('ge_worker_queues', 'queue:vault-endpoint-rows');
            END IF;
            RETURN NEW;
        END;
        $$;
    """


def _display_guard() -> str:
    """Strip a legacy label from any display an older worker writes during rollout."""
    return """
        CREATE FUNCTION vault_endpoint_display_without_label() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            NEW.display := NEW.display - 'label';
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER vault_endpoint_display_without_label
            BEFORE INSERT OR UPDATE OF display ON vault_endpoint_rows
            FOR EACH ROW WHEN (NEW.display ? 'label')
            EXECUTE FUNCTION vault_endpoint_display_without_label();
    """


def _restore_label_function() -> str:
    """Return the function that dirties a label change and keeps the JSON label."""
    return run_path(str(Path(__file__).with_name("20261203_vault_endpoint_label.py")))[
        "_endpoint_function"
    ](with_label=True)


def upgrade() -> None:
    """Stop the display rebuild on a rename and remove the stale JSON copies."""
    op.execute(_endpoint_function())
    op.execute(_display_guard())
    op.execute("""
        UPDATE vault_endpoint_rows
        SET display = display - 'label'
        WHERE display ? 'label'
    """)


def downgrade() -> None:
    """Restore the JSON label and the function that rebuilds it on a rename."""
    op.execute(
        "DROP TRIGGER vault_endpoint_display_without_label ON vault_endpoint_rows"
    )
    op.execute("DROP FUNCTION vault_endpoint_display_without_label()")
    op.execute(_restore_label_function())
    op.execute("""
        UPDATE vault_endpoint_rows
        SET display = display || jsonb_build_object('label', label)
        WHERE display IS NOT NULL AND NOT (display ? 'label')
    """)
