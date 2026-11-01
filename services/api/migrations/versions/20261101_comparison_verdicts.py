"""Keep what a comparison came from and what it measured, and carry an issue to it."""

import sqlalchemy as sa
from alembic import op

revision = "e4c7a2f19b63"
down_revision = "d81f5c3a9e27"
branch_labels = None
depends_on = None

_VERDICTS = "'improved', 'regressed', 'no_change', 'too_few'"


def _group(name: str, **column: bool) -> sa.Column:
    """A run group reference that goes with its group."""
    return sa.Column(
        name,
        sa.Uuid(),
        sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
        **column,
    )


def _issue(name: str) -> sa.Column:
    """An issue reference that outlives its issue as empty."""
    return sa.Column(
        name,
        sa.Uuid(),
        sa.ForeignKey("improvement_issues.issue_id", ondelete="SET NULL"),
        nullable=True,
    )


def upgrade() -> None:
    """Create both tables and the two references; every value starts empty."""
    op.create_table(
        "comparison_origins",
        sa.Column("comparison_id", sa.Uuid(), primary_key=True),
        _group("baseline_group_id", nullable=False),
        sa.Column(
            "analysis_id",
            sa.Uuid(),
            sa.ForeignKey("analyses.analysis_id", ondelete="SET NULL"),
            nullable=True,
        ),
        _issue("issue_id"),
    )
    op.create_index(
        "ix_comparison_origins_issue_id", "comparison_origins", ["issue_id"]
    )
    op.create_index(
        "ix_comparison_origins_baseline_group_id",
        "comparison_origins",
        ["baseline_group_id"],
    )
    op.create_table(
        "comparison_verdicts",
        sa.Column("comparison_id", sa.Uuid(), primary_key=True),
        _group("group_id", primary_key=True),
        sa.Column("measure", sa.Text(), primary_key=True),
        _group("baseline_group_id", nullable=False),
        sa.Column("verdict", sa.Text(), nullable=False),
        sa.Column("tasks", sa.Integer(), nullable=False),
        sa.Column("delta", sa.Float(), nullable=True),
        sa.Column("ci_low", sa.Float(), nullable=True),
        sa.Column("ci_high", sa.Float(), nullable=True),
        sa.Column("mde", sa.Float(), nullable=True),
        sa.Column("wins", sa.Integer(), nullable=True),
        sa.Column("losses", sa.Integer(), nullable=True),
        sa.Column("p_holm", sa.Float(), nullable=True),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(f"verdict IN ({_VERDICTS})", name="verdict_known"),
    )
    op.add_column("skill_refinements", _issue("issue_id"))
    op.add_column("prompt_workspaces", _issue("origin_issue_id"))


def downgrade() -> None:
    """Drop what the upgrade added."""
    op.drop_column("prompt_workspaces", "origin_issue_id")
    op.drop_column("skill_refinements", "issue_id")
    op.drop_table("comparison_verdicts")
    op.drop_table("comparison_origins")
