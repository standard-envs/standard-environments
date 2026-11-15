"""Join the benchmark facet pairs (#1896) and stored compute usage reads (#1907) heads.
Revision ID: 5de587441ffc. Revises: b5e81d0c4a37, c7d2e5a19f43."""

revision = "5de587441ffc"
down_revision = ("b5e81d0c4a37", "c7d2e5a19f43")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Keep both schema changes; they touch disjoint tables, triggers and functions."""


def downgrade() -> None:
    """Return to the benchmark facet pairs and stored compute usage reads heads."""
