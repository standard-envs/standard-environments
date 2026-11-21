"""Whether a task's grader calls a launch-picked judge, and the judge a CLI pick can be.

A task asks for the launch's judge by forwarding `REWARDKIT_JUDGE` into a verifier's
env (`REWARDKIT_JUDGE = "${REWARDKIT_JUDGE:-}"`); the judge-shim prelude and Reward Kit
judge rubrics both read it there. The judge rows are the provider table's.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ge_core.models.credential import CredentialKind
from ge_core.models.job_env import (
    effort_selector,
    judge_effort_levels,
    refused_job_env_selector_names,
    with_default_judge_effort,
)
from ge_core.models.model_providers import (
    MODEL_PROVIDERS,
    JudgeSelector,
    ModelProvider,
    ModelSurface,
)

#: The selector a verifier env forwards to receive the launch's judge.
JUDGE_SELECTOR = "REWARDKIT_JUDGE"


def names_no_judge_selector(env: Mapping[str, str] | None) -> bool:
    """Whether *env* leaves the judge to the task: no non-empty `REWARDKIT_JUDGE`
    (a `REWARDKIT_MODEL` alone still runs the task's own judge)."""
    return not (env or {}).get(JUDGE_SELECTOR)


def task_forwards_judge(task: Mapping[str, Any]) -> bool:
    """Whether a parsed task.toml's verifier, or any step's, forwards the launch's
    judge: its grader calls an AI judge the launch must name."""
    tables: list[object] = [task.get("verifier")]
    steps = task.get("steps")
    if isinstance(steps, list):
        tables += [step.get("verifier") for step in steps if isinstance(step, Mapping)]
    return any(
        isinstance(table, Mapping)
        and isinstance(env := table.get("env"), Mapping)
        and JUDGE_SELECTOR in env
        for table in tables
    )


def _judges(selector: JudgeSelector) -> tuple[ModelProvider, ...]:
    """The provider rows that judge through *selector*."""
    return tuple(
        row
        for row in MODEL_PROVIDERS.values()
        if row.serves(ModelSurface.JUDGE) and row.judge_selector is selector
    )


def _cli_judge(harness: str) -> ModelProvider | None:
    """The judge row whose CLI is *harness*, if it has one."""
    return next(
        (row for row in _judges(JudgeSelector.CLI_NAME) if row.harness == harness),
        None,
    )


def harness_judges(harness: str) -> bool:
    """Whether *harness* is also a judge CLI, so a pick on it can judge."""
    return _cli_judge(harness) is not None


def pick_judge_env(
    agent: str,
    model: str,
    effort: str | None,
    *,
    credential_kind: CredentialKind | str,
    credential_provider: str | None,
    through_gateway: bool,
) -> dict[str, str] | None:
    """The judge selectors a CLI pick names on its own credential: the CLI's judge when
    it runs the credential natively, the key provider's own-key route through the
    gateway; None when the pick cannot judge."""
    # Review finding shown invalid: a key its CLI runs natively (Anthropic on
    # claude-code, OpenAI on codex) judges as that CLI directly, as the checker runs it
    # (`picks_through_gateway`) and as CLI judge rows take `api_key`; only a key routed
    # through the gateway judges on its own-key route (plan, 2026-11-12).
    if through_gateway:
        row = MODEL_PROVIDERS.get(credential_provider or "")
        routed = row is not None and row in _judges(JudgeSelector.PROVIDER_ROUTE)
        prefix = row.own_key_judge_prefix if routed and row is not None else None
        if prefix is None:
            return None
        env = {JUDGE_SELECTOR: f"{prefix}/{model}"}
    else:
        cli = _cli_judge(agent)
        if cli is None or CredentialKind(credential_kind) not in cli.credential_kinds:
            return None
        env = {JUDGE_SELECTOR: cli.id, "REWARDKIT_MODEL": model}
    # The pick's own level when the judge takes it, else the judge's default.
    selector = effort_selector(env[JUDGE_SELECTOR])
    if selector is not None and effort in judge_effort_levels(env):
        env[selector] = str(effort)
    judged = with_default_judge_effort(env) or env
    return None if refused_job_env_selector_names(judged) else judged
