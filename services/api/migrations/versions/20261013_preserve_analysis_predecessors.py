"""Preserve predecessor provenance while allowing complete chain deletion."""

from alembic import op

revision = "b73f9c14d208"
down_revision = "a62d8e90f713"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Reject surviving follow-ups whose predecessor would be removed."""
    op.drop_constraint(
        op.f("fk_analyses_previous_analysis_id"), "analyses", type_="foreignkey"
    )
    op.create_foreign_key(
        op.f("fk_analyses_previous_analysis_id"),
        "analyses",
        "analyses",
        ["previous_analysis_id"],
        ["analysis_id"],
        ondelete="NO ACTION",
        deferrable=True,
        initially="DEFERRED",
    )


def downgrade() -> None:
    """Restore the earlier nullable predecessor deletion behavior."""
    op.drop_constraint(
        op.f("fk_analyses_previous_analysis_id"), "analyses", type_="foreignkey"
    )
    op.create_foreign_key(
        op.f("fk_analyses_previous_analysis_id"),
        "analyses",
        "analyses",
        ["previous_analysis_id"],
        ["analysis_id"],
        ondelete="SET NULL",
    )
