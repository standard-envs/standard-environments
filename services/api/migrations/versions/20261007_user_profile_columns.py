"""An account holds a self-filled profile, and a signed-in account starts unnamed.
Revision ID: b7d3f9a1c6e2. Revises: f8b52d0a3c69."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7d3f9a1c6e2"
down_revision: str | Sequence[str] | None = "f8b52d0a3c69"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PROFILE_COLUMNS = (
    "first_name",
    "last_name",
    "github_username",
    "linkedin_url",
    "website_url",
)
_EMAIL_UNIQUE = "uq_users_email"


def upgrade() -> None:
    """Add the profile columns, drop email uniqueness, clear signed-in labels."""
    for column in _PROFILE_COLUMNS:
        op.add_column("users", sa.Column(column, sa.Text()))
    op.drop_constraint(op.f(_EMAIL_UNIQUE), "users", type_="unique")
    # Code review, 2026-10-07: a leaderboard credit for such an account then reads
    # "Contributor" until its user saves a name. Intended: WorkOS sign-in never stored
    # a name, so the labels cleared are mapped fixture and import ones ("Dev Admin").
    op.execute(
        "UPDATE users SET display_name = NULL WHERE EXISTS "
        "(SELECT 1 FROM identities WHERE identities.user_id = users.user_id)"
    )


def downgrade() -> None:
    """Clear emails two accounts share, restore uniqueness, drop the profile columns."""
    op.execute(
        "UPDATE users SET email = NULL WHERE email IN "
        "(SELECT email FROM users GROUP BY email HAVING count(*) > 1)"
    )
    op.create_unique_constraint(op.f(_EMAIL_UNIQUE), "users", ["email"])
    for column in reversed(_PROFILE_COLUMNS):
        op.drop_column("users", column)
