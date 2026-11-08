"""An `event` analysis target, its key and verdict, and a triggered plugin's state."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c4a81e72d5b9"
down_revision = "c4a8f1d27e93"
branch_labels = None
depends_on = None

_KINDS = "'round','run_group','jobs','comparison','refinement','event'"


def upgrade() -> None:
    """Admit the `event` target and add its event and state tables."""
    op.drop_constraint(op.f("ck_analyses_target_kind_known"), "analyses", type_="check")
    op.create_check_constraint(
        "target_kind_known", "analyses", f"target_kind IN ({_KINDS})"
    )
    op.create_table(
        "analysis_events",
        sa.Column("analysis_id", sa.Uuid(), nullable=False),
        sa.Column("plugin", sa.Text(), nullable=False),
        sa.Column("event_key", sa.Text(), nullable=False),
        sa.Column("verdict", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["analysis_id"],
            ["analyses.analysis_id"],
            name=op.f("fk_analysis_events_analysis_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("analysis_id", name=op.f("pk_analysis_events")),
        sa.UniqueConstraint(
            "plugin", "event_key", name=op.f("uq_analysis_events_plugin_event_key")
        ),
    )
    op.create_table(
        "plugin_trigger_state",
        sa.Column("plugin", sa.Text(), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("plugin", "key", name=op.f("pk_plugin_trigger_state")),
    )


def downgrade() -> None:
    """Drop both tables and the event rows' analyses, then the `event` kind."""
    op.drop_table("plugin_trigger_state")
    op.drop_table("analysis_events")
    op.execute("DELETE FROM analyses WHERE target_kind = 'event'")
    op.drop_constraint(op.f("ck_analyses_target_kind_known"), "analyses", type_="check")
    op.create_check_constraint(
        "target_kind_known",
        "analyses",
        "target_kind IN ('round','run_group','jobs','comparison','refinement')",
    )
