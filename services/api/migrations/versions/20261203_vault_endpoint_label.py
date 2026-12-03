"""Publish the endpoint label separately while older clients read its display."""

from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op

revision = "5d7c1f8a40e2"
down_revision = "f3b0a41d8e92"
branch_labels = None
depends_on = None


def _endpoint_function(*, with_label: bool) -> str:
    """Keep the original dirty and authority rules while mirroring the label."""
    original = run_path(
        str(Path(__file__).with_name("20261202_vault_endpoint_rows.py"))
    )
    changed = original["_changed"](original["_ENDPOINT_FIELDS"])
    label_column = ", label" if with_label else ""
    label_value = ", NEW.label" if with_label else ""
    label_update = "label = EXCLUDED.label," if with_label else ""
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
                 last_seen_at, dirty_version{label_column})
            VALUES (NEW.endpoint_id, NEW.user_id, NEW.created_at, NEW.revoked_at,
                NEW.status::text,
                CASE WHEN NEW.access = 'relay' AND NEW.status = 'connected'
                    THEN NULL ELSE NEW.last_seen_at END,
                gen_random_uuid(){label_value})
            ON CONFLICT (endpoint_id) DO UPDATE SET
                user_id = EXCLUDED.user_id, created_at = EXCLUDED.created_at,
                revoked_at = EXCLUDED.revoked_at, status = EXCLUDED.status,
                last_seen_at = EXCLUDED.last_seen_at,
                {label_update}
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


def upgrade() -> None:
    """Backfill the source label and mirror it alongside legacy display rebuilds."""
    op.add_column("vault_endpoint_rows", sa.Column("label", sa.Text()))
    op.execute("""
        UPDATE vault_endpoint_rows AS target
        SET label = source.label
        FROM model_endpoints AS source
        WHERE target.endpoint_id = source.endpoint_id
          AND target.user_id = source.user_id
    """)
    op.alter_column("vault_endpoint_rows", "label", nullable=False)
    # Keep label dirtiness and the display label until older browsers can retire.
    op.execute(_endpoint_function(with_label=True))


def downgrade() -> None:
    """Restore the original parent trigger before removing the additive label."""
    op.execute(_endpoint_function(with_label=False))
    op.drop_column("vault_endpoint_rows", "label")
