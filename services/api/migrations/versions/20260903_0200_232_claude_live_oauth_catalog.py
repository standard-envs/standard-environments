"""232: admit models returned by the live Claude OAuth CLI catalog.

Revision ID: 232a1b2c3d4e
Revises: 161c1a2b3c4d
"""

# ruff: noqa: E501

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "232a1b2c3d4e"
down_revision: str | None = "161c1a2b3c4d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CHECK_BEFORE = " OR ".join(
    (
        "(name = 'AGY_MODEL_EFFORT' AND value IN ('high', 'low', 'medium'))",
        "(name = 'CODEX_MODEL_EFFORT' AND value IN "
        "('high', 'low', 'max', 'medium', 'ultra', 'xhigh'))",
        "(name = 'REWARDKIT_JUDGE' AND value IN ('agy', 'claude-code', 'codex'))",
        "(name = 'REWARDKIT_MODEL' AND value IN "
        "('claude-opus-4-6', 'claude-opus-4-6-thinking', 'claude-sonnet-4-6', "
        "'gemini-3.1-pro-high', 'gemini-3.1-pro-low', 'gemini-3.5-flash-high', "
        "'gemini-3.5-flash-low', 'gemini-3.5-flash-medium', "
        "'gemini-3.6-flash-high', 'gemini-3.6-flash-low', "
        "'gemini-3.6-flash-medium', 'gemini-3.7-flash-high', "
        "'gemini-3.7-flash-low', 'gemini-3.7-flash-medium', "
        "'gpt-oss-120b-medium', 'opus', 'sonnet'))",
        "(name = 'REWARDKIT_JUDGE' AND value ~ "
        "'^openrouter/[a-z0-9][a-z0-9._-]{0,48}/[a-z0-9][a-z0-9._:-]{0,48}$' "
        "AND value NOT LIKE '%sk-%')",
        "(name = 'REWARDKIT_JUDGE' AND value ~ "
        "'^openai/sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$' "
        "AND value NOT LIKE '%sk-%')",
        "(name = 'REWARDKIT_MODEL' AND value ~ "
        "'^[a-z0-9][a-z0-9.-]{0,48}$' AND value NOT LIKE '%sk-%')",
    )
)

_CHECK_AFTER = " OR ".join(
    (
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
)

_BODY_BEFORE = r"""
DECLARE
    candidate_job_id uuid;
    judge_value text;
    model_value text;
    effort_value text;
    codex_effort_value text;
    required_effort text;
    pair_ok boolean;
BEGIN
    FOR candidate_job_id IN
        SELECT DISTINCT checked_job_id
        FROM (
            VALUES
                (CASE WHEN TG_OP <> 'DELETE' THEN NEW.job_id END),
                (CASE WHEN TG_OP <> 'INSERT' THEN OLD.job_id END)
        ) AS affected(checked_job_id)
        WHERE checked_job_id IS NOT NULL
    LOOP
        SELECT value INTO judge_value FROM job_env
            WHERE job_id = candidate_job_id AND name = 'REWARDKIT_JUDGE';
        SELECT value INTO model_value FROM job_env
            WHERE job_id = candidate_job_id AND name = 'REWARDKIT_MODEL';
        SELECT value INTO effort_value FROM job_env
            WHERE job_id = candidate_job_id AND name = 'AGY_MODEL_EFFORT';
        SELECT value INTO codex_effort_value FROM job_env
            WHERE job_id = candidate_job_id AND name = 'CODEX_MODEL_EFFORT';

        IF model_value IS NOT NULL THEN
            pair_ok := (
                judge_value = 'codex'
                AND model_value ~ '^[a-z0-9][a-z0-9.-]{0,48}$'
                AND model_value NOT LIKE '%sk-%'
            )
                OR (judge_value = 'claude-code'
                    AND model_value IN ('claude-sonnet-4-6', 'claude-opus-4-6', 'sonnet', 'opus'))
                OR (judge_value = 'agy'
                    AND model_value IN ('gemini-3.7-flash-high', 'gemini-3.7-flash-medium', 'gemini-3.7-flash-low', 'gemini-3.6-flash-high', 'gemini-3.6-flash-medium', 'gemini-3.6-flash-low', 'gemini-3.5-flash-high', 'gemini-3.5-flash-medium', 'gemini-3.5-flash-low', 'gemini-3.1-pro-high', 'gemini-3.1-pro-low', 'claude-sonnet-4-6', 'claude-opus-4-6-thinking', 'gpt-oss-120b-medium'));
            -- IS NOT TRUE, never NOT pair_ok: with no judge row at all every
            -- comparison is NULL, `NOT NULL` is NULL, and a plain IF takes
            -- the false branch -- silently admitting a model without its
            -- judge (the 022 policy test caught exactly this).
            IF pair_ok IS NOT TRUE THEN
                RAISE EXCEPTION
                    'job environment mapping refused; selector name(s): '
                    'REWARDKIT_JUDGE, REWARDKIT_MODEL'
                    USING ERRCODE = '23514';
            END IF;
        END IF;

        IF judge_value = 'agy' AND model_value IS NOT NULL THEN
            SELECT effort INTO required_effort
                FROM (VALUES
    ('gemini-3.7-flash-high', 'high'),
    ('gemini-3.7-flash-medium', 'medium'),
    ('gemini-3.7-flash-low', 'low'),
    ('gemini-3.6-flash-high', 'high'),
    ('gemini-3.6-flash-medium', 'medium'),
    ('gemini-3.6-flash-low', 'low'),
    ('gemini-3.5-flash-high', 'high'),
    ('gemini-3.5-flash-medium', 'medium'),
    ('gemini-3.5-flash-low', 'low'),
    ('gemini-3.1-pro-high', 'high'),
    ('gemini-3.1-pro-low', 'low'),
    ('claude-sonnet-4-6', NULL),
    ('claude-opus-4-6-thinking', NULL),
    ('gpt-oss-120b-medium', 'medium')
) AS agy(slug, effort)
                WHERE slug = model_value;
            IF required_effort IS DISTINCT FROM effort_value THEN
                RAISE EXCEPTION
                    'job environment mapping refused; selector name(s): '
                    'AGY_MODEL_EFFORT, REWARDKIT_MODEL'
                    USING ERRCODE = '23514';
            END IF;
        ELSIF effort_value IS NOT NULL THEN
            RAISE EXCEPTION
                'job environment mapping refused; selector name(s): '
                'AGY_MODEL_EFFORT'
                USING ERRCODE = '23514';
        END IF;

        IF codex_effort_value IS NOT NULL
           AND NOT (judge_value = 'codex' AND model_value IS NOT NULL) THEN
            RAISE EXCEPTION
                'job environment mapping refused; selector name(s): '
                'CODEX_MODEL_EFFORT'
                USING ERRCODE = '23514';
        END IF;
    END LOOP;
    RETURN NULL;
END;
"""

_CLAUDE_BEFORE = """(judge_value = 'claude-code'
                    AND model_value IN ('claude-sonnet-4-6', 'claude-opus-4-6', 'sonnet', 'opus'))"""
_CLAUDE_AFTER = r"""(
                judge_value = 'claude-code'
                AND model_value ~ '^(claude-[a-z0-9][a-z0-9.-]{0,56}|sonnet(\[1m\])?|opus(\[1m\])?|haiku|fable(\[1m\])?|best|opusplan|default)$'
                AND model_value NOT LIKE '%sk-%'
            )"""
_BODY_AFTER = _BODY_BEFORE.replace(_CLAUDE_BEFORE, _CLAUDE_AFTER)


def _replace_check(expression: str) -> None:
    op.drop_constraint(op.f("ck_job_env_exact_selector"), "job_env", type_="check")
    op.create_check_constraint(op.f("ck_job_env_exact_selector"), "job_env", expression)


def _replace_mapping(body: str) -> None:
    op.execute(
        "CREATE OR REPLACE FUNCTION enforce_job_env_complete_mapping() "
        f"RETURNS trigger LANGUAGE plpgsql AS $function${body}$function$"
    )


def upgrade() -> None:
    _replace_check(_CHECK_AFTER)
    _replace_mapping(_BODY_AFTER)


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1
            FROM job_env AS model
            JOIN job_env AS judge USING (job_id)
            WHERE model.name = 'REWARDKIT_MODEL'
              AND judge.name = 'REWARDKIT_JUDGE'
              AND judge.value = 'claude-code'
              AND model.value NOT IN (
                'claude-sonnet-4-6', 'claude-opus-4-6', 'sonnet', 'opus'
              )
          ) THEN
            RAISE EXCEPTION
              'cannot downgrade: live Claude OAuth model values exist';
          END IF;
        END $$
        """
    )
    _replace_check(_CHECK_BEFORE)
    _replace_mapping(_BODY_BEFORE)
