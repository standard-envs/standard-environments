"""425: admit the CheaperInference provider LLM-judge route.

litellm has no native ``cheaperinference`` provider (proved live against the
dev gateway): the route travels as the platform gateway's own ``openai/``
route, wrapping the exact harbor model name
(``openai/cheaperinference/<slug>``).

Revision ID: 425a1b2c3d4e
Revises: 2a95a45b90ec
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "425a1b2c3d4e"
down_revision: str | None = "2a95a45b90ec"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ROUTE_CLAUSE = (
    "(name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openai/cheaperinference/[A-Za-z0-9][A-Za-z0-9._:/-]{0,182}$' "
    "AND value NOT LIKE '%sk-%')"
)

_CHECK_CLAUSES_BEFORE = (
    "(name = 'AGY_MODEL_EFFORT' AND value IN ('high', 'low', 'medium'))",
    "(name = 'CODEX_MODEL_EFFORT' AND value IN "
    "('high', 'low', 'max', 'medium', 'ultra', 'xhigh'))",
    "(name = 'REWARDKIT_JUDGE' AND value IN ('agy', 'claude-code', 'codex'))",
    "(name = 'REWARDKIT_MODEL' AND value IN "
    "('claude-opus-4-6-thinking', 'claude-sonnet-4-6', "
    "'gemini-3.1-pro-high', 'gemini-3.1-pro-low', 'gemini-3.5-flash-high', "
    "'gemini-3.5-flash-low', 'gemini-3.5-flash-medium', "
    "'gemini-3.6-flash-high', 'gemini-3.6-flash-low', "
    "'gemini-3.6-flash-medium', 'gemini-3.7-flash-high', "
    "'gemini-3.7-flash-low', 'gemini-3.7-flash-medium', "
    "'gpt-oss-120b-medium'))",
    "(name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openrouter/[a-z0-9][a-z0-9._-]{0,48}/[a-z0-9][a-z0-9._:-]{0,48}$' "
    "AND value NOT LIKE '%sk-%')",
    "(name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openai/sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$' "
    "AND value NOT LIKE '%sk-%')",
    "(name = 'REWARDKIT_MODEL' AND value ~ "
    "'^(claude-[a-z0-9][a-z0-9.-]{0,56}|sonnet(\\[1m\\])?|"
    "opus(\\[1m\\])?|haiku|fable(\\[1m\\])?|best|opusplan|default)$' "
    "AND value NOT LIKE '%sk-%')",
    "(name = 'REWARDKIT_MODEL' AND value ~ "
    "'^[a-z0-9][a-z0-9.-]{0,48}$' AND value NOT LIKE '%sk-%')",
)
_CHECK_BEFORE = " OR ".join(_CHECK_CLAUSES_BEFORE)
_CHECK_AFTER = " OR ".join(
    (*_CHECK_CLAUSES_BEFORE[:6], _ROUTE_CLAUSE, *_CHECK_CLAUSES_BEFORE[6:])
)


def _replace_check(expression: str) -> None:
    op.drop_constraint(op.f("ck_job_env_exact_selector"), "job_env", type_="check")
    op.create_check_constraint(op.f("ck_job_env_exact_selector"), "job_env", expression)


def upgrade() -> None:
    _replace_check(_CHECK_AFTER)


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM job_env
            WHERE name = 'REWARDKIT_JUDGE' AND value LIKE 'openai/cheaperinference/%'
          ) THEN
            RAISE EXCEPTION
              'cannot downgrade: CheaperInference judge selectors exist';
          END IF;
        END $$
        """
    )
    _replace_check(_CHECK_BEFORE)
