"""126: every judge backend takes its reviewed models.

Principal ruling, 2026-08-27: "all judges need to be chooseable."
``REWARDKIT_MODEL`` is generic in the pinned rewardkit (``runner.
_build_judge_from_toml`` reads it for every AgentJudge; each backend's
``model_args`` renders the CLI flag), so the codex-only pairing was our
restriction, not rewardkit's. This widens both database halves to the exact
per-backend value sets the application now enforces
(``ge_cli_core.models.job_env.JUDGE_MODEL_VALUES``):

* codex: ``gpt-5.2`` (unchanged transport evidence);
* claude-code: ids/aliases probed live against the claude CLI (2026-08-27);
* agy: the measured ``agy models`` slugs, with ``AGY_MODEL_EFFORT`` admitted
  and required exactly per slug (``AGY_JUDGE_MODEL_EFFORTS``).

Values are FROZEN literals here on purpose. A migration is a snapshot; when
the measured catalog changes, a new migration ships the new snapshot, and the
suite that compares these lists against the application registry is what
notices drift.

Revision ID: 126a1b2c3d4e
Revises: 117a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "126a1b2c3d4e"
down_revision: str | None = "117a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JUDGES = "'claude-code', 'codex', 'agy'"

_CLAUDE_MODELS = "'claude-sonnet-4-6', 'claude-opus-4-6', 'sonnet', 'opus'"

#: (slug, required effort) — NULL effort means the slug rejects the flag.
_AGY_MODELS = """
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

_AGY_MODEL_LIST = (
    "'gemini-3.7-flash-high', 'gemini-3.7-flash-medium', "
    "'gemini-3.7-flash-low', 'gemini-3.6-flash-high', "
    "'gemini-3.6-flash-medium', 'gemini-3.6-flash-low', "
    "'gemini-3.5-flash-high', 'gemini-3.5-flash-medium', "
    "'gemini-3.5-flash-low', 'gemini-3.1-pro-high', 'gemini-3.1-pro-low', "
    "'claude-sonnet-4-6', 'claude-opus-4-6-thinking', 'gpt-oss-120b-medium'"
)

_CHECK_AFTER = f"""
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

_CHECK_BEFORE = f"""
(
    name = 'REWARDKIT_JUDGE'
    AND value IN ({_JUDGES})
)
OR (
    name = 'REWARDKIT_MODEL'
    AND value = 'gpt-5.2'
)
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
            pair_ok := (judge_value = 'codex' AND model_value = 'gpt-5.2')
                OR (judge_value = 'claude-code'
                    AND model_value IN ({_CLAUDE_MODELS}))
                OR (judge_value = 'agy'
                    AND model_value IN ({_AGY_MODEL_LIST}));
            -- IS NOT TRUE: with no judge row every comparison is NULL and a
            -- plain `IF NOT pair_ok` admits a model without its judge.
            IF pair_ok IS NOT TRUE THEN
                RAISE EXCEPTION
                    'job environment mapping refused; selector name(s): '
                    'REWARDKIT_JUDGE, REWARDKIT_MODEL'
                    USING ERRCODE = '23514';
            END IF;
        END IF;

        IF judge_value = 'agy' AND model_value IS NOT NULL THEN
            SELECT effort INTO required_effort
                FROM (VALUES {_AGY_MODELS}) AS agy(slug, effort)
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

_MAPPING_FUNCTION_BEFORE = """
CREATE OR REPLACE FUNCTION enforce_job_env_complete_mapping()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    candidate_job_id uuid;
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
        IF EXISTS (
            SELECT 1 FROM job_env
            WHERE job_id = candidate_job_id
              AND name = 'REWARDKIT_MODEL'
        ) AND NOT EXISTS (
            SELECT 1 FROM job_env
            WHERE job_id = candidate_job_id
              AND name = 'REWARDKIT_JUDGE'
              AND value = 'codex'
        ) THEN
            RAISE EXCEPTION
                'job environment mapping refused; selector name(s): '
                'REWARDKIT_JUDGE, REWARDKIT_MODEL'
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
    # Refuse rather than silently narrow: rows outside the old surface would
    # fail the restored CHECK, and deleting a job's stored selectors to make a
    # rollback succeed is worse than refusing the rollback.
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM job_env
            WHERE (name = 'REWARDKIT_MODEL' AND value <> 'gpt-5.2')
               OR name = 'AGY_MODEL_EFFORT'
          ) THEN
            RAISE EXCEPTION
              'cannot downgrade: expanded judge-model selectors exist';
          END IF;
        END $$
        """
    )
    _replace_check(_CHECK_BEFORE)
    op.execute(_MAPPING_FUNCTION_BEFORE)
