"""128: codex judge models by shape -- the account catalog is queryable.

Principal ruling, 2026-08-27: "i want the list.. query the models and then
use that." The frozen ``gpt-5.2`` proved why frozen was wrong: it rotted
into an account-side 400 while ``gpt-5.4``/``gpt-5.6-sol`` answer, and the
catalog is enumerable live via ``codex debug models``. The row CHECK and
mapping trigger therefore admit codex judge models by the reviewed shape
(one bounded lowercase slug, ``sk-`` refused), mirroring migration 127's
OpenRouter-route reasoning: the value reaches ``codex exec -m`` as a single
argv element, and an unknown slug fails closed with the provider's own 400
at grading. Catalog membership is validated where the catalog is queryable
(application layer), never frozen into the database again.

Historical ``gpt-5.2`` rows remain valid: the old value matches the shape.

Revision ID: 128a1b2c3d4e
Revises: 127a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "128a1b2c3d4e"
down_revision: str | None = "127a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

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

_ROUTE_CLAUSE = (
    "(name = 'REWARDKIT_JUDGE'"
    " AND value ~ '^openrouter/[a-z0-9][a-z0-9._-]{0,48}"
    "/[a-z0-9][a-z0-9._:-]{0,48}$'"
    " AND value NOT LIKE '%sk-%')"
)

_CODEX_MODEL_SHAPE = "value ~ '^[a-z0-9][a-z0-9.-]{0,48}$' AND value NOT LIKE '%sk-%'"

_CHECK_AFTER = f"""
(
    name = 'REWARDKIT_JUDGE'
    AND value IN ({_JUDGES})
)
OR {_ROUTE_CLAUSE}
OR (
    name = 'REWARDKIT_MODEL'
    AND (
        value IN ({_CLAUDE_MODELS}, {_AGY_MODEL_LIST})
        OR ({_CODEX_MODEL_SHAPE})
    )
)
OR (
    name = 'AGY_MODEL_EFFORT'
    AND value IN ('low', 'medium', 'high')
)
"""

_CHECK_BEFORE = f"""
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
OR {_ROUTE_CLAUSE}
"""

_AGY_MODELS_VALUES = """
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

_MAPPING_FUNCTION_AFTER = f"""
CREATE OR REPLACE FUNCTION enforce_job_env_complete_mapping()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    candidate_job_id uuid;
    judge_value text;
    model_value text;
    effort_value text;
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

        IF model_value IS NOT NULL THEN
            pair_ok := (
                judge_value = 'codex'
                AND model_value ~ '^[a-z0-9][a-z0-9.-]{{0,48}}$'
                AND model_value NOT LIKE '%sk-%'
            )
                OR (judge_value = 'claude-code'
                    AND model_value IN ({_CLAUDE_MODELS}))
                OR (judge_value = 'agy'
                    AND model_value IN ({_AGY_MODEL_LIST}));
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
                FROM (VALUES {_AGY_MODELS_VALUES}) AS agy(slug, effort)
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
    END LOOP;
    RETURN NULL;
END;
$$
"""

_MAPPING_FUNCTION_BEFORE = f"""
CREATE OR REPLACE FUNCTION enforce_job_env_complete_mapping()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    candidate_job_id uuid;
    judge_value text;
    model_value text;
    effort_value text;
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

        IF model_value IS NOT NULL THEN
            pair_ok := (judge_value = 'codex' AND model_value = 'gpt-5.2')
                OR (judge_value = 'claude-code'
                    AND model_value IN ({_CLAUDE_MODELS}))
                OR (judge_value = 'agy'
                    AND model_value IN ({_AGY_MODEL_LIST}));
            IF pair_ok IS NOT TRUE THEN
                RAISE EXCEPTION
                    'job environment mapping refused; selector name(s): '
                    'REWARDKIT_JUDGE, REWARDKIT_MODEL'
                    USING ERRCODE = '23514';
            END IF;
        END IF;

        IF judge_value = 'agy' AND model_value IS NOT NULL THEN
            SELECT effort INTO required_effort
                FROM (VALUES {_AGY_MODELS_VALUES}) AS agy(slug, effort)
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
    END LOOP;
    RETURN NULL;
END;
$$
"""


def _replace_check(expression: str) -> None:
    op.drop_constraint(op.f("ck_job_env_exact_selector"), "job_env", type_="check")
    op.create_check_constraint(op.f("ck_job_env_exact_selector"), "job_env", expression)


def upgrade() -> None:
    _replace_check(_CHECK_AFTER)
    op.execute(_MAPPING_FUNCTION_AFTER)


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM job_env e
            WHERE e.name = 'REWARDKIT_MODEL'
              AND e.value NOT IN ('gpt-5.2',
                'claude-sonnet-4-6', 'claude-opus-4-6', 'sonnet', 'opus',
                'gemini-3.7-flash-high', 'gemini-3.7-flash-medium',
                'gemini-3.7-flash-low', 'gemini-3.6-flash-high',
                'gemini-3.6-flash-medium', 'gemini-3.6-flash-low',
                'gemini-3.5-flash-high', 'gemini-3.5-flash-medium',
                'gemini-3.5-flash-low', 'gemini-3.1-pro-high',
                'gemini-3.1-pro-low', 'claude-opus-4-6-thinking',
                'gpt-oss-120b-medium')
          ) THEN
            RAISE EXCEPTION
              'cannot downgrade: catalog-shaped codex judge models exist';
          END IF;
        END $$
        """
    )
    _replace_check(_CHECK_BEFORE)
    op.execute(_MAPPING_FUNCTION_BEFORE)
