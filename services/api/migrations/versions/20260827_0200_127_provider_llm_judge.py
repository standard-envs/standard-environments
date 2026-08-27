"""127: admit the OpenRouter provider LLM-judge route.

A ``REWARDKIT_JUDGE`` value that is not a registered CLI agent becomes
rewardkit's ``LLMJudge`` -- the string goes to ``litellm.acompletion``, the
same consumer as the pinned build's own default judge. That branch is model
routing, not a subprocess, so the frozen-value rationale does not apply; the
route is admitted by the reviewed shape instead (two lowercase path segments
after ``openrouter/``, bounded, ``sk-`` refused as the catchable accident
class). The application layer additionally validates catalog membership.

The 126 pairing trigger already refuses ``REWARDKIT_MODEL`` and
``AGY_MODEL_EFFORT`` alongside a route judge (a route is neither ``codex``,
``claude-code``, nor ``agy``), so only the row CHECK widens here.

Revision ID: 127a1b2c3d4e
Revises: 126a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "127a1b2c3d4e"
down_revision: str | None = "126a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ROUTE_CLAUSE = (
    "(name = 'REWARDKIT_JUDGE'"
    " AND value ~ '^openrouter/[a-z0-9][a-z0-9._-]{0,48}"
    "/[a-z0-9][a-z0-9._:-]{0,48}$'"
    " AND value NOT LIKE '%sk-%')"
)

_JUDGES = "'claude-code', 'codex', 'agy'"

_CLAUDE_MODELS = "'claude-sonnet-4-6', 'claude-opus-4-6', 'sonnet', 'opus'"

_AGY_MODEL_LIST = (
    "'gemini-3.7-flash-high', 'gemini-3.7-flash-medium', "
    "'gemini-3.7-flash-low', 'gemini-3.6-flash-high', "
    "'gemini-3.6-flash-medium', 'gemini-3.6-flash-low', "
    "'gemini-3.5-flash-high', 'gemini-3.5-flash-medium', "
    "'gemini-3.5-flash-low', 'gemini-3.1-pro-high', 'gemini-3.1-pro-low', "
    "'claude-sonnet-4-6', 'claude-opus-4-6-thinking', 'gpt-oss-120b-medium'"
)

_CHECK_BASE = f"""
(
    name = 'REWARDKIT_JUDGE'
    AND value IN ({_JUDGES})
)
OR (
    name = 'REWARDKIT_MODEL'
    AND value IN ('gpt-5.2', {_CLAUDE_MODELS}, {_AGY_MODEL_LIST})
)
OR (
    name = 'AGY_MODEL_EFFORT'
    AND value IN ('low', 'medium', 'high')
)
"""

_CHECK_AFTER = f"{_CHECK_BASE} OR {_ROUTE_CLAUSE}"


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
            WHERE name = 'REWARDKIT_JUDGE' AND value LIKE 'openrouter/%'
          ) THEN
            RAISE EXCEPTION
              'cannot downgrade: provider LLM-judge selectors exist';
          END IF;
        END $$
        """
    )
    _replace_check(_CHECK_BASE)
