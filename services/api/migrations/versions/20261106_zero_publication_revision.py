"""Track publication changes across listener disconnects."""

import sqlalchemy as sa
from alembic import op

from ge_api.db.zero_publication import load_document, quote

revision = "b32e4c81a709"
down_revision = "d4f7a1c93e2b"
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
    document = load_document()
    connection = op.get_bind()
    if connection.scalar(
        sa.text("SELECT 1 FROM pg_publication WHERE pubname = :name"),
        {"name": document["publication"]},
    ):
        connection.exec_driver_sql(
            "GRANT SELECT (name, generation) ON public.zero_publication_revisions "
            f"TO {quote(document['zero_server_db_login'])}"
        )


def downgrade() -> None:
    """Remove the marker after reverting the launcher."""
    op.execute("DROP TABLE public.zero_publication_revisions")
