"""462: agy's model catalog is live-enumerated, not a frozen list.

`agy models` on the account listed Gemini 3.8, 3.7 and 3.6 Flash; the row
this replaces still checked job_env against the 14 slugs measured on
2026-08-26, which no longer include 3.8 and still admit the retired 3.5.

`REWARDKIT_MODEL` for `agy` is now admitted by shape
(``^(gemini|claude|gpt-oss)-[a-z0-9][a-z0-9.-]{0,60}$``, the three families
the account owner decided to offer -- agy_models.py), the same way codex and
claude-code already are. With every CLI judge shape-admitted, the exact
`REWARDKIT_MODEL` registry is empty, so that clause drops out entirely
(``value IN ()`` is a Postgres syntax error, not a vacuous truth).

`AGY_MODEL_EFFORT`'s required value no longer comes from a per-slug table
pasted here: it is a regex over the slug's own suffix
(``-(high|medium|low)$``), applied to whatever `REWARDKIT_MODEL` the caller
sent.

Revision ID: 462a1b2c3d4e
Revises: 461a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "462a1b2c3d4e"
down_revision: str | None = "461a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_AGY_MODEL_SHAPE_CLAUSE = (
    "(name = 'REWARDKIT_MODEL' AND value ~ "
    "'^(gemini|claude|gpt-oss)-[a-z0-9][a-z0-9.-]{0,60}$' "
    "AND value NOT LIKE '%sk-%')"
)

#: (slug, required effort) as migration 126 pasted it -- kept here only to
#: state what the trigger's regex now derives instead of looking up.
_AGY_MODEL_LIST = (
    "'gemini-3.7-flash-high', 'gemini-3.7-flash-medium', "
    "'gemini-3.7-flash-low', 'gemini-3.6-flash-high', "
    "'gemini-3.6-flash-medium', 'gemini-3.6-flash-low', "
    "'gemini-3.5-flash-high', 'gemini-3.5-flash-medium', "
    "'gemini-3.5-flash-low', 'gemini-3.1-pro-high', 'gemini-3.1-pro-low', "
    "'claude-sonnet-4-6', 'claude-opus-4-6-thinking', 'gpt-oss-120b-medium'"
)

_CHECK_CLAUSES_BEFORE = (
    "(name = 'AGY_MODEL_EFFORT' AND value IN ('high', 'low', 'medium'))",
    "(name = 'CODEX_MODEL_EFFORT' AND value IN "
    "('high', 'low', 'max', 'medium', 'ultra', 'xhigh'))",
    "(name = 'REWARDKIT_JUDGE' AND value IN ('agy', 'claude-code', 'codex'))",
    f"(name = 'REWARDKIT_MODEL' AND value IN ({_AGY_MODEL_LIST}))",
    "(name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openrouter/[a-z0-9][a-z0-9._-]{0,48}/[a-z0-9][a-z0-9._:-]{0,48}$' "
    "AND value NOT LIKE '%sk-%')",
    "(name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openai/sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$' "
    "AND value NOT LIKE '%sk-%')",
    "(name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openai/cheaperinference/[A-Za-z0-9][A-Za-z0-9._:/-]{0,182}$' "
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
    (
        *(
            clause
            for clause in _CHECK_CLAUSES_BEFORE
            # Drops the agy exact-list REWARDKIT_MODEL clause: shaped below.
            if not clause.startswith("(name = 'REWARDKIT_MODEL' AND value IN (")
        ),
        _AGY_MODEL_SHAPE_CLAUSE,
    )
)

_PAIRING_BEFORE = f"""(
                judge_value = 'codex'
                AND model_value ~ '^[a-z0-9][a-z0-9.-]{{0,48}}$'
                AND model_value NOT LIKE '%sk-%'
            )
                OR (
                judge_value = 'claude-code'
                AND model_value ~ '^(claude-[a-z0-9][a-z0-9.-]{{0,56}}|sonnet(\\[1m\\])?|opus(\\[1m\\])?|haiku|fable(\\[1m\\])?|best|opusplan|default)$'
                AND model_value NOT LIKE '%sk-%'
            )
                OR (judge_value = 'agy'
                    AND model_value IN ({_AGY_MODEL_LIST}))"""

_PAIRING_AFTER = """(
                judge_value = 'codex'
                AND model_value ~ '^[a-z0-9][a-z0-9.-]{0,48}$'
                AND model_value NOT LIKE '%sk-%'
            )
                OR (
                judge_value = 'claude-code'
                AND model_value ~ '^(claude-[a-z0-9][a-z0-9.-]{0,56}|sonnet(\\[1m\\])?|opus(\\[1m\\])?|haiku|fable(\\[1m\\])?|best|opusplan|default)$'
                AND model_value NOT LIKE '%sk-%'
            )
                OR (
                judge_value = 'agy'
                AND model_value ~ '^(gemini|claude|gpt-oss)-[a-z0-9][a-z0-9.-]{0,60}$'
                AND model_value NOT LIKE '%sk-%'
            )"""

_EFFORT_LOOKUP_BEFORE = f"""SELECT effort INTO required_effort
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
                WHERE slug = model_value;"""

_EFFORT_LOOKUP_AFTER = "required_effort := substring(model_value from '-(high|medium|low)$');"


def _mapping_function(pairing: str, effort_lookup: str) -> str:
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
            pair_ok := {pairing};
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
            {effort_lookup}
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
$$
"""


_MAPPING_FUNCTION_AFTER = _mapping_function(_PAIRING_AFTER, _EFFORT_LOOKUP_AFTER)
_MAPPING_FUNCTION_BEFORE = _mapping_function(_PAIRING_BEFORE, _EFFORT_LOOKUP_BEFORE)


def _replace_check(expression: str) -> None:
    op.drop_constraint(op.f("ck_job_env_exact_selector"), "job_env", type_="check")
    op.create_check_constraint(op.f("ck_job_env_exact_selector"), "job_env", expression)


def upgrade() -> None:
    _replace_check(_CHECK_AFTER)
    op.execute(_MAPPING_FUNCTION_AFTER)


def downgrade() -> None:
    # Refuse rather than silently narrow: an agy row outside the old frozen
    # list, or an AGY_MODEL_EFFORT that no longer matches a pasted lookup,
    # would fail the restored CHECK/trigger -- and deleting job rows to make a
    # rollback succeed is worse than refusing the rollback.
    op.execute(
        f"""
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM job_env
            WHERE name = 'REWARDKIT_JUDGE' AND value = 'agy'
          ) AND EXISTS (
            SELECT 1 FROM job_env j1
            JOIN job_env j2 ON j1.job_id = j2.job_id
            WHERE j1.name = 'REWARDKIT_JUDGE' AND j1.value = 'agy'
              AND j2.name = 'REWARDKIT_MODEL'
              AND j2.value NOT IN ({_AGY_MODEL_LIST})
          ) THEN
            RAISE EXCEPTION
              'cannot downgrade: a live-enumerated agy model value exists';
          END IF;
        END $$
        """
    )
    _replace_check(_CHECK_BEFORE)
    op.execute(_MAPPING_FUNCTION_BEFORE)
