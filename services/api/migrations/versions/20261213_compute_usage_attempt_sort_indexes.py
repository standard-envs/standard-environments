"""Concurrent sort indexes on compute_usage_attempt_views with Zero notify (STA-874)."""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from alembic import op

from ge_api.db import zero_publication

revision = "c874a1f9e302"
down_revision = "b98c09d51d22"
branch_labels = None
depends_on = None

_TABLE = "compute_usage_attempt_views"
_PUBLICATION = zero_publication.load_document()["publication"]
_TIE_AND_FILTER: tuple[Any, ...] = (
    sa.text("started_at_key DESC"),
    "attempt_key",
    "attempt_id",
    "organization_id",
    "feature",
    "owner_key",
)
_INDEXES: tuple[tuple[str, list[Any]], ...] = (
    (
        "ix_compute_usage_attempt_views_month_user_billed",
        [
            "month",
            "user_id",
            sa.text("has_billed DESC"),
            sa.text("billed_cents DESC"),
            *_TIE_AND_FILTER,
        ],
    ),
    (
        "ix_compute_usage_attempt_views_month_user_estimate",
        [
            "month",
            "user_id",
            sa.text("has_estimate DESC"),
            sa.text("estimate_cents DESC"),
            *_TIE_AND_FILTER,
        ],
    ),
    (
        "ix_compute_usage_attempt_views_month_user_outcome",
        ["month", "user_id", sa.text("outcome DESC"), *_TIE_AND_FILTER],
    ),
)


def upgrade() -> None:
    """Build the three sort indexes concurrently, repairing any invalid leftovers,
    then wake Zero once to copy the new indexes."""
    with op.get_context().autocommit_block():
        for name, columns in _INDEXES:
            valid = (
                None
                if op.get_context().as_sql
                else op.get_bind()
                .execute(  # bounded: single-row pg_index lookup by index name
                    sa.text(
                        "SELECT indisvalid FROM pg_index "
                        "WHERE indexrelid = to_regclass(:name)"
                    ),
                    {"name": name},
                )
                .scalar()
            )
            if valid is False:
                op.drop_index(name, table_name=_TABLE, postgresql_concurrently=True)
            op.create_index(
                name,
                _TABLE,
                columns,
                postgresql_concurrently=True,
                if_not_exists=True,
            )
    if not op.get_context().as_sql:
        zero_publication.notify(op.get_bind(), _PUBLICATION)


def downgrade() -> None:
    """Drop the three sort indexes transactionally and wake Zero once."""
    for name, _ in reversed(_INDEXES):
        op.drop_index(name, table_name=_TABLE, if_exists=True)
    if not op.get_context().as_sql:
        zero_publication.notify(op.get_bind(), _PUBLICATION)
