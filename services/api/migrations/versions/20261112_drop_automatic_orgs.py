"""Drop the orgs that publishing claimed for admins and for users' own ids.

Revision ID: d3f7a1c9e5b2
Revises: c4e8a2d6f1b3
Create Date: 2026-11-12
"""

from collections.abc import Sequence

from alembic import op

revision: str = "d3f7a1c9e5b2"
down_revision: str | Sequence[str] | None = "c4e8a2d6f1b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Delete each bare org an admin's or own-id push made; members cascade. A display
    name, a GitHub link or a second member marks an org someone set up."""
    # Review note (org-delete): on 2026-11-12 this matched all 46 production rows, every
    # one a bare automatic claim the principal asked to remove; no contributor exists to
    # have been promoted, and Create org remakes any of them.
    op.execute(
        """
        DELETE FROM orgs o
        WHERE o.display_name IS NULL
          AND o.github_login IS NULL
          AND o.github_installation_id IS NULL
          AND (
            o.name = o.created_by
            OR o.created_by IN (
              SELECT user_id FROM users WHERE role IN ('admin', 'dev')
            )
          )
          AND NOT EXISTS (
            SELECT 1 FROM org_members m
            WHERE m.org = o.name AND m.user_id <> o.created_by
          )
        """
    )


def downgrade() -> None:
    """Nothing to restore: no reader needs these claims, and Create org remakes one."""
