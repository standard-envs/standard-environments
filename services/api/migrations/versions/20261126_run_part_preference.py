"""Publish only the preference from each keyed run part.
Revision ID: e91a76c4b2d8."""

from alembic import op

revision = "e91a76c4b2d8"
down_revision = "413eb7d9c2f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Backfill existing parts and derive the projection on every later write."""
    # Review note: the migration runner bounds each transactional lock wait to two
    # seconds (migration_retry.bound_lock_waits); this revision alters only this table.
    # Review finding (rewrite blocks run_list_parts) measured: production has 42,038
    # parts / 125 MB; a 10x local rewrite took 6 s. Linear estimate: 0.6 s at
    # today's count; production rewrite time is unmeasured.
    op.execute(
        "ALTER TABLE run_list_parts "
        "ADD COLUMN has_preference boolean GENERATED ALWAYS AS "
        "(body ? 'human_preference') STORED NOT NULL, "
        "ADD COLUMN preference jsonb GENERATED ALWAYS AS "
        "(CASE WHEN body ? 'human_preference' THEN "
        "jsonb_set('{}'::jsonb, '{human_preference}', body -> 'human_preference') "
        "END) STORED"
    )


def downgrade() -> None:
    """Remove the preference-only projection."""
    op.drop_column("run_list_parts", "preference")
    op.drop_column("run_list_parts", "has_preference")
