"""Admit the own-key judge route: `openai/byok/<provider>/<model>`.

A saved-key judge calls the LiteLLM gateway on its own job-scoped key. A group copies
its first job's selectors, so both tables take this CHECK; logins record dropped fields.

Revision ID: 7c1e4a9d2b60
Revises: e8b4d17f3a26
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "7c1e4a9d2b60"
down_revision: str | None = "e8b4d17f3a26"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CHECK_BEFORE = (
    "(name = 'AGY_MODEL_EFFORT' AND value IN ('high', 'low', 'medium')) OR (name "
    "= 'CODEX_MODEL_EFFORT' AND value IN ('high', 'low', 'max', 'medium', "
    "'ultra', 'xhigh')) OR (name = 'REWARDKIT_JUDGE' AND value IN ('agy', "
    "'claude-code', 'codex')) OR (name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openrouter/[a-z0-9][a-z0-9._-]{0,48}/[a-z0-9][a-z0-9._:-]{0,48}$' AND "
    "value NOT LIKE '%sk-%') OR (name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openai/sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$' AND value NOT LIKE "
    "'%sk-%') OR (name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openai/cheaperinference/[A-Za-z0-9][A-Za-z0-9._:/-]{0,182}$' AND value NOT"
    " LIKE '%sk-%') OR (name = 'REWARDKIT_MODEL' AND value ~ "
    "'^(gemini|claude|gpt-oss)-[a-z0-9][a-z0-9.-]{0,60}$' AND value NOT LIKE "
    "'%sk-%') OR (name = 'REWARDKIT_MODEL' AND value ~ '^(claude-[a-z0-9][a-z0-9."
    "-]{0,56}|sonnet(\\[1m\\])?|opus(\\[1m\\])?|haiku|fable(\\[1m\\])?|best|opusplan|de"
    "fault)$' AND value NOT LIKE '%sk-%') OR (name = 'REWARDKIT_MODEL' AND value "
    "~ '^[a-z0-9][a-z0-9.-]{0,48}$' AND value NOT LIKE '%sk-%')"
)
_CHECK_AFTER = (
    "(name = 'AGY_MODEL_EFFORT' AND value IN ('high', 'low', 'medium')) OR (name "
    "= 'CODEX_MODEL_EFFORT' AND value IN ('high', 'low', 'max', 'medium', "
    "'ultra', 'xhigh')) OR (name = 'REWARDKIT_JUDGE' AND value IN ('agy', "
    "'claude-code', 'codex')) OR (name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openrouter/[a-z0-9][a-z0-9._-]{0,48}/[a-z0-9][a-z0-9._:-]{0,48}$' AND "
    "value NOT LIKE '%sk-%') OR (name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openai/sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$' AND value NOT LIKE "
    "'%sk-%') OR (name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openai/cheaperinference/[A-Za-z0-9][A-Za-z0-9._:/-]{0,182}$' AND value NOT"
    " LIKE '%sk-%') OR (name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openai/byok/[a-z0-9-]+/[A-Za-z0-9][A-Za-z0-9._:/-]{0,182}$' AND value NOT "
    "LIKE '%sk-%') OR (name = 'REWARDKIT_MODEL' AND value ~ "
    "'^(gemini|claude|gpt-oss)-[a-z0-9][a-z0-9.-]{0,60}$' AND value NOT LIKE "
    "'%sk-%') OR (name = 'REWARDKIT_MODEL' AND value ~ '^(claude-[a-z0-9][a-z0-9."
    "-]{0,56}|sonnet(\\[1m\\])?|opus(\\[1m\\])?|haiku|fable(\\[1m\\])?|best|opusplan|de"
    "fault)$' AND value NOT LIKE '%sk-%') OR (name = 'REWARDKIT_MODEL' AND value "
    "~ '^[a-z0-9][a-z0-9.-]{0,48}$' AND value NOT LIKE '%sk-%')"
)

_RUN_GROUP_CHECK_BEFORE = (
    "(name = 'AGY_MODEL_EFFORT' AND value IN ('high', 'low', 'medium')) OR "
    "(name = 'CODEX_MODEL_EFFORT' AND value IN "
    "('high', 'low', 'max', 'medium', 'ultra', 'xhigh')) OR "
    "(name = 'REWARDKIT_JUDGE' AND value IN "
    "('agy', 'claude-code', 'codex')) OR "
    "(name = 'REWARDKIT_MODEL' AND value IN "
    "('claude-opus-4-6', 'claude-opus-4-6-thinking', 'claude-sonnet-4-6', "
    "'gemini-3.1-pro-high', 'gemini-3.1-pro-low', 'gemini-3.5-flash-high', "
    "'gemini-3.5-flash-low', 'gemini-3.5-flash-medium', "
    "'gemini-3.6-flash-high', 'gemini-3.6-flash-low', "
    "'gemini-3.6-flash-medium', 'gemini-3.7-flash-high', "
    "'gemini-3.7-flash-low', 'gemini-3.7-flash-medium', "
    "'gpt-oss-120b-medium', 'opus', 'sonnet')) OR "
    "(name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openrouter/[a-z0-9][a-z0-9._-]{0,48}/"
    "[a-z0-9][a-z0-9._:-]{0,48}$' AND value NOT LIKE '%sk-%') OR "
    "(name = 'REWARDKIT_MODEL' AND value ~ "
    "'^[a-z0-9][a-z0-9.-]{0,48}$' AND value NOT LIKE '%sk-%')"
)


def _replace_check(table: str, expression: str) -> None:
    """Swap one table's selector CHECK for ``expression``."""
    name = op.f(f"ck_{table}_exact_selector")
    op.drop_constraint(name, table, type_="check")
    op.create_check_constraint(name, table, expression)


def upgrade() -> None:
    """Admit own-key judges on both selector tables and record dropped fields."""
    _replace_check("job_env", _CHECK_AFTER)
    _replace_check("run_group_env", _CHECK_AFTER)
    op.add_column(
        "gateway_login_models",
        sa.Column("drop_params", postgresql.ARRAY(sa.Text()), nullable=True),
    )


def downgrade() -> None:
    """Refuse while an own-key judge is stored, then restore the older CHECKs."""
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM job_env
            WHERE name = 'REWARDKIT_JUDGE' AND value LIKE 'openai/byok/%'
            UNION ALL
            SELECT 1 FROM run_group_env
            WHERE name = 'REWARDKIT_JUDGE' AND value LIKE 'openai/byok/%'
          ) THEN
            RAISE EXCEPTION 'cannot downgrade: own-key judge selectors exist';
          END IF;
        END $$
        """
    )
    # A group row this upgrade newly admits fails the older CHECK below, and Postgres
    # rolls the whole downgrade back, so no table is left half restored.
    _replace_check("job_env", _CHECK_BEFORE)
    _replace_check("run_group_env", _RUN_GROUP_CHECK_BEFORE)
    op.drop_column("gateway_login_models", "drop_params")
