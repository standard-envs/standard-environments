"""103: persist trial provenance and explicit submission delivery intent.

Revision ID: 103a1b2c3d4e
Revises: 104c1d2e3f4a
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "103a1b2c3d4e"
down_revision: str | None = "104c1d2e3f4a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CREDENTIAL_SOURCE = postgresql.ENUM(
    "platform",
    "byo_oauth",
    "byo_api_key",
    "unknown",
    name="credential_source",
    create_type=False,
)
_SUBMISSION_TARGET = sa.Enum("review_only", "rfq", "catalog", name="submission_target")
_SUBMISSION_TARGET_COLUMN = postgresql.ENUM(
    "review_only",
    "rfq",
    "catalog",
    name="submission_target",
    create_type=False,
)


def upgrade() -> None:
    _SUBMISSION_TARGET.create(op.get_bind(), checkfirst=True)

    op.add_column(
        "job_submissions",
        sa.Column("credential_source", _CREDENTIAL_SOURCE, nullable=True),
    )
    op.add_column(
        "trials",
        sa.Column("credential_source", _CREDENTIAL_SOURCE, nullable=True),
    )
    op.execute(
        "UPDATE trials AS trial SET credential_source = COALESCE("
        "(SELECT cost.credential_source FROM cost_attribution AS cost "
        "WHERE cost.trial_id = trial.trial_id), "
        "'unknown'::credential_source)"
    )
    # The schema has deferred trial foreign keys. Flush their queued events
    # before altering the table again in this migration transaction.
    op.execute("SET CONSTRAINTS ALL IMMEDIATE")
    op.alter_column("trials", "credential_source", nullable=False)

    op.add_column(
        "submissions",
        sa.Column("target", _SUBMISSION_TARGET_COLUMN, nullable=True),
    )
    op.execute(
        "UPDATE submissions SET target = CASE "
        "WHEN rfq_id IS NOT NULL THEN 'rfq'::submission_target "
        "ELSE 'review_only'::submission_target END"
    )
    op.execute("SET CONSTRAINTS ALL IMMEDIATE")
    op.alter_column("submissions", "target", nullable=False)

    op.drop_constraint(op.f("fk_submissions_rfq_id"), "submissions", type_="foreignkey")
    op.create_foreign_key(
        op.f("fk_submissions_rfq_id"),
        "submissions",
        "rfqs",
        ["rfq_id"],
        ["rfq_id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        op.f("ck_submissions_target_matches_rfq"),
        "submissions",
        "(target = 'rfq'::submission_target AND rfq_id IS NOT NULL) OR "
        "(target IN ('review_only'::submission_target, "
        "'catalog'::submission_target) AND rfq_id IS NULL)",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_submissions_target_matches_rfq"),
        "submissions",
        type_="check",
    )
    op.drop_constraint(op.f("fk_submissions_rfq_id"), "submissions", type_="foreignkey")
    op.create_foreign_key(
        op.f("fk_submissions_rfq_id"),
        "submissions",
        "rfqs",
        ["rfq_id"],
        ["rfq_id"],
        ondelete="SET NULL",
    )
    op.drop_column("submissions", "target")
    _SUBMISSION_TARGET.drop(op.get_bind(), checkfirst=True)

    op.drop_column("trials", "credential_source")
    op.drop_column("job_submissions", "credential_source")
