"""A gateway-judged job's verifier gets a judge-only key of its own (STA-101, TM-26).
Revision ID: 7c3e9a1f5b20."""

import sqlalchemy as sa
from alembic import op

revision = "7c3e9a1f5b20"
down_revision = "c4a8e1f6b2d7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the judge key's stored-secret path and its minted token."""
    op.add_column("job_gateway_routes", sa.Column("judge_secret_ref", sa.Text()))
    op.add_column("job_gateway_routes", sa.Column("judge_token_id", sa.Text()))
    op.create_unique_constraint(
        op.f("uq_job_gateway_routes_judge_secret_ref"),
        "job_gateway_routes",
        ["judge_secret_ref"],
    )
    op.create_unique_constraint(
        op.f("uq_job_gateway_routes_judge_token_id"),
        "job_gateway_routes",
        ["judge_token_id"],
    )


def downgrade() -> None:
    """Drop the judge key columns; a judge key minted before this outlives its row."""
    # Review finding shown invalid (STA-101): no refusal, as in 20261109_one_se_key.
    # The release chain never downgrades; a hand rollback lets gateway-judged jobs end
    # first, since their judge keys outlive these rows and an older worker's verifier
    # would grade on an agent key that does not list the judge.
    op.drop_constraint(
        op.f("uq_job_gateway_routes_judge_token_id"),
        "job_gateway_routes",
        type_="unique",
    )
    op.drop_constraint(
        op.f("uq_job_gateway_routes_judge_secret_ref"),
        "job_gateway_routes",
        type_="unique",
    )
    op.drop_column("job_gateway_routes", "judge_token_id")
    op.drop_column("job_gateway_routes", "judge_secret_ref")
