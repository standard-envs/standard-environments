"""125: admit `agy` as a reviewed RewardKit judge selector.

The pinned RewardKit now registers three agent backends, not two: the fork
commit the `harbor` extra names carries `rewardkit.agents.AntigravityCLI` under
the name `agy` alongside `codex` and `claude-code`. `JOB_ENV_SELECTOR_VALUES`
is the application's half of that boundary and `ck_job_env_exact_selector` is
the database's; Alembic does not diff CHECK expressions, so widening one
without the other silently leaves the row constraint refusing a pair the API
accepts.

Only the judge name is admitted. `agy` gets no `REWARDKIT_MODEL`: its backend
takes `AGY_MODEL_EFFORT` rather than a model name, and no value of either has
been exercised through the pinned transport test. The deferred mapping trigger
is untouched -- it constrains `REWARDKIT_MODEL` to require the Codex judge,
which this neither relaxes nor needs.

Revision ID: 125b1c2d3e4f
Revises: 125a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "125b1c2d3e4f"
down_revision: str | None = "125a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SELECTOR_CHECK = """
(
    name = 'REWARDKIT_JUDGE'
    AND value IN ({judges})
)
OR (
    name = 'REWARDKIT_MODEL'
    AND value = 'gpt-5.2'
)
"""

_JUDGES_AFTER = "'claude-code', 'codex', 'agy'"
_JUDGES_BEFORE = "'claude-code', 'codex'"


def _replace_check(judges: str) -> None:
    op.drop_constraint(
        op.f("ck_job_env_exact_selector"), "job_env", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_job_env_exact_selector"),
        "job_env",
        _SELECTOR_CHECK.format(judges=judges),
    )


def upgrade() -> None:
    _replace_check(_JUDGES_AFTER)


def downgrade() -> None:
    # Refuse rather than silently narrow: a stored `agy` row would fail the
    # restored CHECK at validation time and take the whole downgrade with it,
    # and deleting somebody's job selector to make a rollback succeed is worse
    # than refusing the rollback.
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM job_env
            WHERE name = 'REWARDKIT_JUDGE' AND value = 'agy'
          ) THEN
            RAISE EXCEPTION 'cannot downgrade: agy judge selectors exist';
          END IF;
        END $$
        """
    )
    _replace_check(_JUDGES_BEFORE)
