"""Track publication changes across listener disconnects."""

import sqlalchemy as sa
from alembic import op

from ge_api.db.zero_publication import load_document, quote

revision = "b32e4c81a709"
down_revision = "9c4e7b2a6d18"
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
    publication = document["publication"].replace("'", "''")
    role = quote(document["zero_server_db_login"])
    tag = "$ge_zero_marker$"
    while tag in publication or tag in role:
        tag = tag[:-1] + "_$"
    op.execute(
        sa.DDL(
            f"DO {tag} BEGIN "
            "IF EXISTS (SELECT 1 FROM pg_publication "
            f"WHERE pubname = '{publication}') THEN "
            "GRANT SELECT (name, generation) ON public.zero_publication_revisions "
            f"TO {role}; END IF; END {tag}"
        )
    )


def downgrade() -> None:
    """Remove the marker after reverting the launcher."""
    op.execute("DROP TABLE public.zero_publication_revisions")
