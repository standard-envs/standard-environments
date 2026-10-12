"""Record the earlier recommendations an analysis evaluates."""

import sqlalchemy as sa
from alembic import op

revision = "d94a63e21b08"
down_revision = "a21c78de903f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the optional provenance link for an optimization iteration."""
    op.add_column(
        "analyses", sa.Column("previous_analysis_id", sa.Uuid(), nullable=True)
    )
    op.add_column(
        "analyses", sa.Column("baseline_analysis_id", sa.Uuid(), nullable=True)
    )
    op.create_foreign_key(
        "fk_analyses_baseline_analysis_id_analyses",
        "analyses",
        "analyses",
        ["baseline_analysis_id"],
        ["analysis_id"],
        ondelete="RESTRICT",
    )
    op.drop_constraint(op.f("ck_analyses_target_kind_known"), "analyses", type_="check")
    op.create_check_constraint(
        op.f("ck_analyses_target_kind_known"),
        "analyses",
        "target_kind IN ('round', 'run_group', 'jobs', 'comparison')",
    )
    op.create_table(
        "analysis_sources",
        sa.Column(
            "analysis_id",
            sa.Uuid(),
            sa.ForeignKey("analyses.analysis_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "source_analysis_id",
            sa.Uuid(),
            sa.ForeignKey("analyses.analysis_id", ondelete="RESTRICT"),
            primary_key=True,
        ),
    )
    op.create_foreign_key(
        "fk_analyses_previous_analysis_id_analyses",
        "analyses",
        "analyses",
        ["previous_analysis_id"],
        ["analysis_id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    """Remove the optional analysis provenance link."""
    op.drop_constraint(
        "fk_analyses_previous_analysis_id_analyses", "analyses", type_="foreignkey"
    )
    op.drop_column("analyses", "previous_analysis_id")
    op.drop_table("analysis_sources")
    op.drop_constraint(
        "fk_analyses_baseline_analysis_id_analyses", "analyses", type_="foreignkey"
    )
    op.drop_column("analyses", "baseline_analysis_id")
    op.execute("DELETE FROM analyses WHERE target_kind = 'comparison'")
    op.drop_constraint(op.f("ck_analyses_target_kind_known"), "analyses", type_="check")
    op.create_check_constraint(
        op.f("ck_analyses_target_kind_known"),
        "analyses",
        "target_kind IN ('round', 'run_group', 'jobs')",
    )
