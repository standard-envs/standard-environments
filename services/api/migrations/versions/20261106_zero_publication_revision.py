"""Track publication changes across listener disconnects."""

from alembic import op

revision = "b32e4c81a709"
down_revision = "a6d8f2c19e43"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the marker before the new launcher reads it."""
    op.execute(
        "CREATE TABLE public.zero_publication_revisions "
        "(name text NOT NULL, generation bigint NOT NULL, "
        "CONSTRAINT pk_zero_publication_revisions PRIMARY KEY (name))"
    )
    op.execute(
        "INSERT INTO public.zero_publication_revisions VALUES ('ge_zero_display', 0)"
    )


def downgrade() -> None:
    """Remove the marker after reverting the launcher."""
    op.execute("DROP TABLE public.zero_publication_revisions")
