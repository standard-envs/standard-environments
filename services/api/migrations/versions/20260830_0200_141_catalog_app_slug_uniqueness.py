"""Remove the redundant versioned catalog-app uniqueness rule."""

from collections.abc import Sequence

from alembic import op

revision: str = "141a1b2c3d4e"
down_revision: str | Sequence[str] | None = "152a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(
        op.f("uq_catalog_apps_slug_version"),
        "catalog_apps",
        type_="unique",
    )


def downgrade() -> None:
    op.create_unique_constraint(
        op.f("uq_catalog_apps_slug_version"),
        "catalog_apps",
        ["slug", "version"],
    )
