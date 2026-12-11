"""SQL for the job_env selector surface, rendered from the provider table.

The ORM CHECK reads :func:`render_exact_selector_check`; the mapping-trigger
body a migration installs is :func:`render_mapping_function_body`. Migrations
stay frozen literals — authored by pasting renderer output — and the parity
tests in ``test_job_env_sql.py`` go red the day the table and the live
database disagree, naming the next migration as the fix (ticket 138.A).
"""

from __future__ import annotations

from ge_cli_core.models.job_env import JOB_ENV_SELECTOR_VALUES
from ge_cli_core.models.model_providers import (
    MODEL_PROVIDERS,
    CatalogSource,
    JudgeSelector,
    ModelProvider,
    ModelSurface,
)
from ge_cli_core.models.model_shapes import (
    AGY_EFFORT_BASE_PATTERN,
    AGY_EFFORT_SUFFIX_PATTERN,
    AGY_EFFORT_VALUES,
    AGY_MODEL_ID_PATTERN,
    CHEAPERINFERENCE_JUDGE_ROUTE_PATTERN,
    CLAUDE_JUDGE_MODEL_PATTERN,
    CODEX_JUDGE_MODEL_PATTERN,
    MODEL_JUDGE_EFFORT_ENV,
    OPENROUTER_JUDGE_ROUTE_PATTERN,
    OWN_KEY_JUDGE_ROUTE_PATTERN,
    OWN_KEY_JUDGE_WRAPPER,
    SELF_HOSTED_JUDGE_ROUTE_PATTERN,
)

__all__ = ["render_exact_selector_check", "render_mapping_function_body"]

#: SQL shape per shaped judge row. Patterns live in ``model_shapes`` (one
#: source for Python and SQL); this maps provider id -> its SQL pattern.
_SQL_SHAPES: dict[str, str] = {
    "agy": AGY_MODEL_ID_PATTERN,
    "claude-code": CLAUDE_JUDGE_MODEL_PATTERN,
    "codex": CODEX_JUDGE_MODEL_PATTERN,
}

#: SQL shape per routed (provider-route) judge row, in clause order.
_ROUTED_SQL_SHAPES: tuple[tuple[str, str], ...] = (
    ("openrouter", OPENROUTER_JUDGE_ROUTE_PATTERN),
    ("self-hosted", SELF_HOSTED_JUDGE_ROUTE_PATTERN),
    ("cheaperinference", CHEAPERINFERENCE_JUDGE_ROUTE_PATTERN),
)


def _cli_judges() -> list:
    return [
        provider
        for provider in MODEL_PROVIDERS.values()
        if provider.serves(ModelSurface.JUDGE)
        and provider.judge_selector is JudgeSelector.CLI_NAME
    ]


def render_exact_selector_check() -> str:
    """The ``job_env`` and ``run_group_env`` CHECK: registry pairs plus reviewed shapes;
    an empty registry adds no clause (462), since ``value IN ()`` is a syntax error."""
    clauses = [
        "(name = '{name}' AND value IN ({values}))".format(
            name=name,
            values=", ".join(f"'{value}'" for value in sorted(values)),
        )
        for name, values in sorted(JOB_ENV_SELECTOR_VALUES.items())
        if values
    ]
    routed = {
        provider.id
        for provider in MODEL_PROVIDERS.values()
        if provider.serves(ModelSurface.JUDGE)
        and provider.judge_selector is JudgeSelector.PROVIDER_ROUTE
        # A row with only the own-key route shares the one clause below.
        and provider.judge_route_wrapper != OWN_KEY_JUDGE_WRAPPER
    }
    if routed != {provider_id for provider_id, _ in _ROUTED_SQL_SHAPES}:
        raise ValueError("every routed judge row needs exactly one SQL shape")
    for pattern in (
        *(pattern for _provider_id, pattern in _ROUTED_SQL_SHAPES),
        OWN_KEY_JUDGE_ROUTE_PATTERN,
    ):
        clauses.append(
            "(name = 'REWARDKIT_JUDGE'"
            f" AND value ~ '{pattern}'"
            " AND value NOT LIKE '%sk-%')"
        )
    for provider_id in sorted(_SQL_SHAPES):
        clauses.append(
            "(name = 'REWARDKIT_MODEL'"
            f" AND value ~ '{_SQL_SHAPES[provider_id]}'"
            " AND value NOT LIKE '%sk-%')"
        )
    return " OR ".join(clauses)


def _pairing_branches() -> str:
    branches: list[str] = []
    for provider in _cli_judges():
        if provider.catalog_source is not CatalogSource.FROZEN_PROBED:
            pattern = _SQL_SHAPES[provider.id]
            branches.append(
                f"(\n                judge_value = '{provider.id}'\n"
                f"                AND model_value ~ '{pattern}'\n"
                "                AND model_value NOT LIKE '%sk-%'\n"
                "            )"
            )
        else:
            values = ", ".join(f"'{model.slug}'" for model in provider.frozen_models)
            branches.append(
                f"(judge_value = '{provider.id}'\n"
                f"                    AND model_value IN ({values}))"
            )
    return "\n                OR ".join(branches)


def _paired_effort_judges() -> list[ModelProvider]:
    """CLI judges whose level selector needs only its own judge and a model."""
    return [p for p in _cli_judges() if p.effort_env and not p.effort_required]


def _effort_variable(provider: ModelProvider) -> str:
    """The plpgsql variable holding *provider*'s level selector."""
    return f"{provider.id.replace('-', '_')}_effort_value"


def _effort_declarations() -> str:
    """The trigger's `DECLARE` lines: one variable per judge level selector."""
    return "".join(
        f"    {_effort_variable(p)} text;\n" for p in _paired_effort_judges()
    ) + ("    model_judge_effort_value text;\n" if _routed_effort() else "")


def _effort_selects() -> str:
    """The trigger's reads of each judge level selector for the candidate job."""
    selects = [
        f"        SELECT value INTO {_effort_variable(p)} FROM job_env\n"
        f"            WHERE job_id = candidate_job_id AND name = '{p.effort_env}';\n"
        for p in _paired_effort_judges()
    ]
    if _routed_effort():
        selects.append(
            "        SELECT value INTO model_judge_effort_value FROM job_env\n"
            "            WHERE job_id = candidate_job_id"
            f" AND name = '{MODEL_JUDGE_EFFORT_ENV}';\n"
        )
    return "".join(selects)


def _effort_pairings() -> str:
    """One refusal per level selector naming a judge it does not belong to."""
    # Review (PR 1740): with no judge row this NOT(...) is NULL only when a model is
    # present, and the trigger's model branch already refuses a model without its judge
    # (`pair_ok IS NOT TRUE`); with no model it is TRUE and raises. A migrated database
    # refused both orphan writes, so no `judge_value IS NULL` term is needed here.
    checks = [
        f"""
        IF {_effort_variable(p)} IS NOT NULL
           AND NOT (judge_value = '{p.id}' AND model_value IS NOT NULL) THEN
            RAISE EXCEPTION
                'job environment mapping refused; selector name(s): '
                '{p.effort_env}'
                USING ERRCODE = '23514';
        END IF;
"""
        for p in _paired_effort_judges()
    ]
    if _routed_effort():
        names = ", ".join(f"'{p.id}'" for p in _cli_judges())
        # A routed row that takes no level (a self-hosted endpoint) refuses one.
        unlevelled = "".join(
            f" OR judge_value ~ '{pattern}'"
            for provider_id, pattern in _ROUTED_SQL_SHAPES
            if MODEL_PROVIDERS[provider_id].judge_effort_env is None
        )
        checks.append(
            f"""
        IF model_judge_effort_value IS NOT NULL
           AND (judge_value IS NULL OR judge_value IN ({names}){unlevelled}) THEN
            RAISE EXCEPTION
                'job environment mapping refused; selector name(s): '
                '{MODEL_JUDGE_EFFORT_ENV}'
                USING ERRCODE = '23514';
        END IF;
"""
        )
    return "".join(checks)


def _routed_effort() -> bool:
    """Whether any judge row takes the routed (LiteLLM) judge's level selector."""
    return MODEL_JUDGE_EFFORT_ENV in JOB_ENV_SELECTOR_VALUES


def _agy_required_effort_expression() -> str:
    """The one row whose per-slug effort is enforced structurally: a regex
    over the slug's suffix (462), not a pasted per-model table."""
    required_effort_judges = [p.id for p in _cli_judges() if p.effort_required]
    if required_effort_judges != ["agy"]:
        raise ValueError(
            "trigger renders agy's required per-slug effort rule only, "
            f"provider table has {required_effort_judges}"
        )
    return f"substring(model_value from '{AGY_EFFORT_SUFFIX_PATTERN}')"


def _agy_base_effort_values() -> str:
    """The tiers a tiered family's bare base may take, as a SQL list (2026-10-02)."""
    return ", ".join(f"'{value}'" for value in sorted(AGY_EFFORT_VALUES))


def render_mapping_function_body() -> str:
    """The plpgsql body of ``enforce_job_env_complete_mapping``, table-derived.

    Shaped judges validate by pattern; frozen judges by their enumeration;
    agy's required effort is a regex over the slug's suffix, not a lookup.
    """
    return f"""
DECLARE
    candidate_job_id uuid;
    judge_value text;
    model_value text;
    effort_value text;
{_effort_declarations()}    required_effort text;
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
{_effort_selects()}
        IF model_value IS NOT NULL THEN
            pair_ok := {_pairing_branches()};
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
            required_effort := {_agy_required_effort_expression()};
            IF required_effort IS NOT NULL THEN
                pair_ok := effort_value IS NOT DISTINCT FROM required_effort;
            ELSIF model_value ~ '{AGY_EFFORT_BASE_PATTERN}' THEN
                pair_ok := effort_value IN ({_agy_base_effort_values()});
            ELSE
                pair_ok := effort_value IS NULL;
            END IF;
            IF pair_ok IS NOT TRUE THEN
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
{_effort_pairings()}    END LOOP;
    RETURN NULL;
END;
"""
