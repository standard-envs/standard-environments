"""145: optional explicit reasoning effort for Codex CLI judges.

Revision ID: 145a1b2c3d4e
Revises: 147a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "145a1b2c3d4e"
down_revision: str | None = "147a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BASE_CHECK_CLAUSES = (
    "(name = 'AGY_MODEL_EFFORT' AND value IN ('high', 'low', 'medium'))",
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
    "(name = 'REWARDKIT_MODEL' AND value ~ "
    "'^[a-z0-9][a-z0-9.-]{0,48}$' AND value NOT LIKE '%sk-%')",
)
_CODEX_EFFORT_CHECK = (
    "(name = 'CODEX_MODEL_EFFORT' AND value IN "
    "('high', 'low', 'max', 'medium', 'ultra', 'xhigh'))"
)
_CHECK_BEFORE = " OR ".join(_BASE_CHECK_CLAUSES)
_CHECK_AFTER = " OR ".join(
    (_BASE_CHECK_CLAUSES[0], _CODEX_EFFORT_CHECK, *_BASE_CHECK_CLAUSES[1:])
)

_CLAUDE_MODELS = "'claude-sonnet-4-6', 'claude-opus-4-6', 'sonnet', 'opus'"
_AGY_MODELS = (
    "'gemini-3.7-flash-high', 'gemini-3.7-flash-medium', "
    "'gemini-3.7-flash-low', 'gemini-3.6-flash-high', "
    "'gemini-3.6-flash-medium', 'gemini-3.6-flash-low', "
    "'gemini-3.5-flash-high', 'gemini-3.5-flash-medium', "
    "'gemini-3.5-flash-low', 'gemini-3.1-pro-high', 'gemini-3.1-pro-low', "
    "'claude-sonnet-4-6', 'claude-opus-4-6-thinking', 'gpt-oss-120b-medium'"
)
_AGY_EFFORT_ROWS = """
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
"""


def _mapping_function(*, codex_effort: bool) -> str:
    codex_declaration = "    codex_effort_value text;\n" if codex_effort else ""
    codex_select = (
        "        SELECT value INTO codex_effort_value FROM job_env\n"
        "            WHERE job_id = candidate_job_id "
        "AND name = 'CODEX_MODEL_EFFORT';\n"
        if codex_effort
        else ""
    )
    codex_guard = (
        """
        IF codex_effort_value IS NOT NULL
           AND NOT (judge_value = 'codex' AND model_value IS NOT NULL) THEN
            RAISE EXCEPTION
                'job environment mapping refused; selector name(s): '
                'CODEX_MODEL_EFFORT'
                USING ERRCODE = '23514';
        END IF;
"""
        if codex_effort
        else ""
    )
    return f"""
CREATE OR REPLACE FUNCTION enforce_job_env_complete_mapping()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    candidate_job_id uuid;
    judge_value text;
    model_value text;
    effort_value text;
{codex_declaration}    required_effort text;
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
{codex_select}
        IF model_value IS NOT NULL THEN
            pair_ok := (
                judge_value = 'codex'
                AND model_value ~ '^[a-z0-9][a-z0-9.-]{{0,48}}$'
                AND model_value NOT LIKE '%sk-%'
            )
                OR (judge_value = 'claude-code'
                    AND model_value IN ({_CLAUDE_MODELS}))
                OR (judge_value = 'agy'
                    AND model_value IN ({_AGY_MODELS}));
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
                FROM (VALUES {_AGY_EFFORT_ROWS}) AS agy(slug, effort)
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
{codex_guard}    END LOOP;
    RETURN NULL;
END;
$$
"""


def _replace_check(expression: str) -> None:
    op.drop_constraint(op.f("ck_job_env_exact_selector"), "job_env", type_="check")
    op.create_check_constraint(op.f("ck_job_env_exact_selector"), "job_env", expression)


def upgrade() -> None:
    _replace_check(_CHECK_AFTER)
    op.execute(_mapping_function(codex_effort=True))


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM job_env WHERE name = 'CODEX_MODEL_EFFORT'
          ) THEN
            RAISE EXCEPTION
              'cannot downgrade: explicit Codex judge effort rows exist';
          END IF;
        END $$
        """
    )
    _replace_check(_CHECK_BEFORE)
    op.execute(_mapping_function(codex_effort=False))
