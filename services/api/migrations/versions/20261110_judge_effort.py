"""Every judge takes a level: the claude-code judge's `CLAUDE_CODE_MODEL_EFFORT` and a
routed (LiteLLM) judge's `REWARDKIT_JUDGE_EFFORT` (harbor-patches #84; job_env_sql.py).

Revision ID: 9b4e7f2a1c63
Revises: c4f19a7e2d60
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "9b4e7f2a1c63"
down_revision: str | None = "c4f19a7e2d60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: `render_exact_selector_check()` before and at this revision, on both selector tables.
_CHECK_BEFORE = (
    "(name = 'AGY_MODEL_EFFORT' AND value IN ('high', 'low', 'medium')) OR "
    "(name = 'CODEX_MODEL_EFFORT' AND value IN ('high', 'low', 'max', "
    "'medium', 'ultra', 'xhigh')) OR (name = 'REWARDKIT_JUDGE' AND value IN"
    " ('agy', 'claude-code', 'codex')) OR (name = 'REWARDKIT_JUDGE' AND "
    'value ~ '
    "'^openrouter/[a-z0-9][a-z0-9._-]{0,48}/[a-z0-9][a-z0-9._:-]{0,48}$' "
    "AND value NOT LIKE '%sk-%') OR (name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openai/sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$' AND value NOT LIKE "
    "'%sk-%') OR (name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openai/cheaperinference/[A-Za-z0-9][A-Za-z0-9._:/-]{0,182}$' AND "
    "value NOT LIKE '%sk-%') OR (name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openai/byok/[a-z0-9-]+/[A-Za-z0-9][A-Za-z0-9._:/-]{0,182}$' AND "
    "value NOT LIKE '%sk-%') OR (name = 'REWARDKIT_MODEL' AND value ~ "
    "'^(gemini|claude|gpt-oss)-[a-z0-9][a-z0-9.-]{0,60}$' AND value NOT "
    "LIKE '%sk-%') OR (name = 'REWARDKIT_MODEL' AND value ~ '^(claude-[a-z0"
    '-9][a-z0-9.-]{0,56}|sonnet(\\[1m\\])?|opus(\\[1m\\])?|haiku|fable(\\[1m\\])?'
    "|best|opusplan|default)$' AND value NOT LIKE '%sk-%') OR (name = "
    "'REWARDKIT_MODEL' AND value ~ '^[a-z0-9][a-z0-9.-]{0,48}$' AND value "
    "NOT LIKE '%sk-%')"
)
_CHECK_AFTER = (
    "(name = 'AGY_MODEL_EFFORT' AND value IN ('high', 'low', 'medium')) OR "
    "(name = 'CLAUDE_CODE_MODEL_EFFORT' AND value IN ('high', 'low', 'max',"
    " 'medium', 'xhigh')) OR (name = 'CODEX_MODEL_EFFORT' AND value IN "
    "('high', 'low', 'max', 'medium', 'ultra', 'xhigh')) OR (name = "
    "'REWARDKIT_JUDGE' AND value IN ('agy', 'claude-code', 'codex')) OR "
    "(name = 'REWARDKIT_JUDGE_EFFORT' AND value IN ('high', 'low', "
    "'medium', 'minimal', 'none', 'xhigh')) OR (name = 'REWARDKIT_JUDGE' "
    'AND value ~ '
    "'^openrouter/[a-z0-9][a-z0-9._-]{0,48}/[a-z0-9][a-z0-9._:-]{0,48}$' "
    "AND value NOT LIKE '%sk-%') OR (name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openai/sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$' AND value NOT LIKE "
    "'%sk-%') OR (name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openai/cheaperinference/[A-Za-z0-9][A-Za-z0-9._:/-]{0,182}$' AND "
    "value NOT LIKE '%sk-%') OR (name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openai/byok/[a-z0-9-]+/[A-Za-z0-9][A-Za-z0-9._:/-]{0,182}$' AND "
    "value NOT LIKE '%sk-%') OR (name = 'REWARDKIT_MODEL' AND value ~ "
    "'^(gemini|claude|gpt-oss)-[a-z0-9][a-z0-9.-]{0,60}$' AND value NOT "
    "LIKE '%sk-%') OR (name = 'REWARDKIT_MODEL' AND value ~ '^(claude-[a-z0"
    '-9][a-z0-9.-]{0,56}|sonnet(\\[1m\\])?|opus(\\[1m\\])?|haiku|fable(\\[1m\\])?'
    "|best|opusplan|default)$' AND value NOT LIKE '%sk-%') OR (name = "
    "'REWARDKIT_MODEL' AND value ~ '^[a-z0-9][a-z0-9.-]{0,48}$' AND value "
    "NOT LIKE '%sk-%')"
)

#: `render_mapping_function_body()` before this revision (2c7d9e1f3a5b's).
_BODY_BEFORE = "\nDECLARE\n    candidate_job_id uuid;\n    judge_value text;\n    model_value text;\n    effort_value text;\n    codex_effort_value text;\n    required_effort text;\n    pair_ok boolean;\nBEGIN\n    FOR candidate_job_id IN\n        SELECT DISTINCT checked_job_id\n        FROM (\n            VALUES\n                (CASE WHEN TG_OP <> 'DELETE' THEN NEW.job_id END),\n                (CASE WHEN TG_OP <> 'INSERT' THEN OLD.job_id END)\n        ) AS affected(checked_job_id)\n        WHERE checked_job_id IS NOT NULL\n    LOOP\n        SELECT value INTO judge_value FROM job_env\n            WHERE job_id = candidate_job_id AND name = 'REWARDKIT_JUDGE';\n        SELECT value INTO model_value FROM job_env\n            WHERE job_id = candidate_job_id AND name = 'REWARDKIT_MODEL';\n        SELECT value INTO effort_value FROM job_env\n            WHERE job_id = candidate_job_id AND name = 'AGY_MODEL_EFFORT';\n        SELECT value INTO codex_effort_value FROM job_env\n            WHERE job_id = candidate_job_id AND name = 'CODEX_MODEL_EFFORT';\n\n        IF model_value IS NOT NULL THEN\n            pair_ok := (\n                judge_value = 'codex'\n                AND model_value ~ '^[a-z0-9][a-z0-9.-]{0,48}$'\n                AND model_value NOT LIKE '%sk-%'\n            )\n                OR (\n                judge_value = 'claude-code'\n                AND model_value ~ '^(claude-[a-z0-9][a-z0-9.-]{0,56}|sonnet(\\[1m\\])?|opus(\\[1m\\])?|haiku|fable(\\[1m\\])?|best|opusplan|default)$'\n                AND model_value NOT LIKE '%sk-%'\n            )\n                OR (\n                judge_value = 'agy'\n                AND model_value ~ '^(gemini|claude|gpt-oss)-[a-z0-9][a-z0-9.-]{0,60}$'\n                AND model_value NOT LIKE '%sk-%'\n            );\n            -- IS NOT TRUE, never NOT pair_ok: with no judge row at all every\n            -- comparison is NULL, `NOT NULL` is NULL, and a plain IF takes\n            -- the false branch -- silently admitting a model without its\n            -- judge (the 022 policy test caught exactly this).\n            IF pair_ok IS NOT TRUE THEN\n                RAISE EXCEPTION\n                    'job environment mapping refused; selector name(s): '\n                    'REWARDKIT_JUDGE, REWARDKIT_MODEL'\n                    USING ERRCODE = '23514';\n            END IF;\n        END IF;\n\n        IF judge_value = 'agy' AND model_value IS NOT NULL THEN\n            required_effort := substring(model_value from '-(high|medium|low)$');\n            IF required_effort IS NOT NULL THEN\n                pair_ok := effort_value IS NOT DISTINCT FROM required_effort;\n            ELSIF model_value ~ '^(gemini|gpt-oss)-' THEN\n                pair_ok := effort_value IN ('high', 'low', 'medium');\n            ELSE\n                pair_ok := effort_value IS NULL;\n            END IF;\n            IF pair_ok IS NOT TRUE THEN\n                RAISE EXCEPTION\n                    'job environment mapping refused; selector name(s): '\n                    'AGY_MODEL_EFFORT, REWARDKIT_MODEL'\n                    USING ERRCODE = '23514';\n            END IF;\n        ELSIF effort_value IS NOT NULL THEN\n            RAISE EXCEPTION\n                'job environment mapping refused; selector name(s): '\n                'AGY_MODEL_EFFORT'\n                USING ERRCODE = '23514';\n        END IF;\n\n        IF codex_effort_value IS NOT NULL\n           AND NOT (judge_value = 'codex' AND model_value IS NOT NULL) THEN\n            RAISE EXCEPTION\n                'job environment mapping refused; selector name(s): '\n                'CODEX_MODEL_EFFORT'\n                USING ERRCODE = '23514';\n        END IF;\n    END LOOP;\n    RETURN NULL;\nEND;\n"

#: `render_mapping_function_body()` at this revision; test_migrations compares it.
_BODY_AFTER = "\nDECLARE\n    candidate_job_id uuid;\n    judge_value text;\n    model_value text;\n    effort_value text;\n    codex_effort_value text;\n    claude_code_effort_value text;\n    model_judge_effort_value text;\n    required_effort text;\n    pair_ok boolean;\nBEGIN\n    FOR candidate_job_id IN\n        SELECT DISTINCT checked_job_id\n        FROM (\n            VALUES\n                (CASE WHEN TG_OP <> 'DELETE' THEN NEW.job_id END),\n                (CASE WHEN TG_OP <> 'INSERT' THEN OLD.job_id END)\n        ) AS affected(checked_job_id)\n        WHERE checked_job_id IS NOT NULL\n    LOOP\n        SELECT value INTO judge_value FROM job_env\n            WHERE job_id = candidate_job_id AND name = 'REWARDKIT_JUDGE';\n        SELECT value INTO model_value FROM job_env\n            WHERE job_id = candidate_job_id AND name = 'REWARDKIT_MODEL';\n        SELECT value INTO effort_value FROM job_env\n            WHERE job_id = candidate_job_id AND name = 'AGY_MODEL_EFFORT';\n        SELECT value INTO codex_effort_value FROM job_env\n            WHERE job_id = candidate_job_id AND name = 'CODEX_MODEL_EFFORT';\n        SELECT value INTO claude_code_effort_value FROM job_env\n            WHERE job_id = candidate_job_id AND name = 'CLAUDE_CODE_MODEL_EFFORT';\n        SELECT value INTO model_judge_effort_value FROM job_env\n            WHERE job_id = candidate_job_id AND name = 'REWARDKIT_JUDGE_EFFORT';\n\n        IF model_value IS NOT NULL THEN\n            pair_ok := (\n                judge_value = 'codex'\n                AND model_value ~ '^[a-z0-9][a-z0-9.-]{0,48}$'\n                AND model_value NOT LIKE '%sk-%'\n            )\n                OR (\n                judge_value = 'claude-code'\n                AND model_value ~ '^(claude-[a-z0-9][a-z0-9.-]{0,56}|sonnet(\\[1m\\])?|opus(\\[1m\\])?|haiku|fable(\\[1m\\])?|best|opusplan|default)$'\n                AND model_value NOT LIKE '%sk-%'\n            )\n                OR (\n                judge_value = 'agy'\n                AND model_value ~ '^(gemini|claude|gpt-oss)-[a-z0-9][a-z0-9.-]{0,60}$'\n                AND model_value NOT LIKE '%sk-%'\n            );\n            -- IS NOT TRUE, never NOT pair_ok: with no judge row at all every\n            -- comparison is NULL, `NOT NULL` is NULL, and a plain IF takes\n            -- the false branch -- silently admitting a model without its\n            -- judge (the 022 policy test caught exactly this).\n            IF pair_ok IS NOT TRUE THEN\n                RAISE EXCEPTION\n                    'job environment mapping refused; selector name(s): '\n                    'REWARDKIT_JUDGE, REWARDKIT_MODEL'\n                    USING ERRCODE = '23514';\n            END IF;\n        END IF;\n\n        IF judge_value = 'agy' AND model_value IS NOT NULL THEN\n            required_effort := substring(model_value from '-(high|medium|low)$');\n            IF required_effort IS NOT NULL THEN\n                pair_ok := effort_value IS NOT DISTINCT FROM required_effort;\n            ELSIF model_value ~ '^(gemini|gpt-oss)-' THEN\n                pair_ok := effort_value IN ('high', 'low', 'medium');\n            ELSE\n                pair_ok := effort_value IS NULL;\n            END IF;\n            IF pair_ok IS NOT TRUE THEN\n                RAISE EXCEPTION\n                    'job environment mapping refused; selector name(s): '\n                    'AGY_MODEL_EFFORT, REWARDKIT_MODEL'\n                    USING ERRCODE = '23514';\n            END IF;\n        ELSIF effort_value IS NOT NULL THEN\n            RAISE EXCEPTION\n                'job environment mapping refused; selector name(s): '\n                'AGY_MODEL_EFFORT'\n                USING ERRCODE = '23514';\n        END IF;\n\n        IF codex_effort_value IS NOT NULL\n           AND NOT (judge_value = 'codex' AND model_value IS NOT NULL) THEN\n            RAISE EXCEPTION\n                'job environment mapping refused; selector name(s): '\n                'CODEX_MODEL_EFFORT'\n                USING ERRCODE = '23514';\n        END IF;\n\n        IF claude_code_effort_value IS NOT NULL\n           AND NOT (judge_value = 'claude-code' AND model_value IS NOT NULL) THEN\n            RAISE EXCEPTION\n                'job environment mapping refused; selector name(s): '\n                'CLAUDE_CODE_MODEL_EFFORT'\n                USING ERRCODE = '23514';\n        END IF;\n\n        IF model_judge_effort_value IS NOT NULL\n           AND (judge_value IS NULL OR judge_value IN ('codex', 'claude-code', 'agy') OR judge_value ~ '^openai/sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$') THEN\n            RAISE EXCEPTION\n                'job environment mapping refused; selector name(s): '\n                'REWARDKIT_JUDGE_EFFORT'\n                USING ERRCODE = '23514';\n        END IF;\n    END LOOP;\n    RETURN NULL;\nEND;\n"


def _replace_check(table: str, expression: str) -> None:
    """Swap one table's selector CHECK for ``expression``."""
    name = op.f(f"ck_{table}_exact_selector")
    op.drop_constraint(name, table, type_="check")
    op.create_check_constraint(name, table, expression)


def _replace_body(body: str) -> None:
    """Install `body` as the job_env mapping trigger's function."""
    op.execute(
        "CREATE OR REPLACE FUNCTION enforce_job_env_complete_mapping() "
        f"RETURNS trigger LANGUAGE plpgsql AS $${body}$$;"
    )


def upgrade() -> None:
    """Admit both judge level selectors and pair each with its own judge."""
    _replace_check("job_env", _CHECK_AFTER)
    _replace_check("run_group_env", _CHECK_AFTER)
    _replace_body(_BODY_AFTER)


def downgrade() -> None:
    """Refuse while either selector is stored, then restore the older rules."""
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM job_env
            WHERE name IN ('CLAUDE_CODE_MODEL_EFFORT', 'REWARDKIT_JUDGE_EFFORT')
            UNION ALL
            SELECT 1 FROM run_group_env
            WHERE name IN ('CLAUDE_CODE_MODEL_EFFORT', 'REWARDKIT_JUDGE_EFFORT')
          ) THEN
            RAISE EXCEPTION 'cannot downgrade: judge level selectors exist';
          END IF;
        END $$
        """
    )
    _replace_body(_BODY_BEFORE)
    _replace_check("job_env", _CHECK_BEFORE)
    _replace_check("run_group_env", _CHECK_BEFORE)
