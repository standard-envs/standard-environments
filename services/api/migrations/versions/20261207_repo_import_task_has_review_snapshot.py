"""Publish whether a repository import folder carries a human-review snapshot.
Revision ID: a4c9f1d2e803."""

from alembic import op

revision = "a4c9f1d2e803"
down_revision = "c41f7d90b2e6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Derive has_review_snapshot in PostgreSQL so every writer stays consistent."""
    # Migrate runs before Deploy, so a non-generated column would miss old-API writes.
    # Rewrites repo_import_tasks under ACCESS EXCLUSIVE (2 s bounded lock wait);
    # accepted on 75 repo_imports rows and the 42,038-row run_list_parts ~0.6 s
    # precedent (repo_import_tasks itself was not measured in production).
    op.execute(
        "ALTER TABLE repo_import_tasks "
        "ADD COLUMN has_review_snapshot boolean "
        "GENERATED ALWAYS AS (review_snapshot IS NOT NULL) STORED NOT NULL"
    )


def downgrade() -> None:
    """Remove the review-snapshot presence projection."""
    op.drop_column("repo_import_tasks", "has_review_snapshot")
