"""Whether a task's grader calls a launch-picked judge, and the judge a CLI pick can be.

A task asks for the launch's judge by forwarding `REWARDKIT_JUDGE` into a verifier's
env (`REWARDKIT_JUDGE = "${REWARDKIT_JUDGE:-}"`); the judge-shim prelude and Reward Kit
judge rubrics both read it there. The judge rows are the provider table's.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable, Iterator, Mapping
from typing import Any

from harbor.utils.env import get_required_host_vars

from ge_cli_core.models.job_env import (
    effort_selector,
    judge_effort_levels,
    refused_job_env_selector_names,
    with_default_judge_effort,
)
from ge_cli_core.models.model_providers import (
    MODEL_PROVIDERS,
    JudgeSelector,
    ModelProvider,
    ModelSurface,
    own_key_judge_row,
)
from ge_core.models.credential import CredentialKind

#: The selector a verifier env forwards to receive the launch's judge.
JUDGE_SELECTOR = "REWARDKIT_JUDGE"
#: Refusal prefix when a judge-required task is launched with no judge configured.
LAUNCH_JUDGE_REQUIRED = (
    "this task requires a judge; select a judge (REWARDKIT_JUDGE) before starting "
    "the run"
)


def names_no_judge_selector(env: Mapping[str, str] | None) -> bool:
    """Whether *env* leaves the judge to the task: no non-empty `REWARDKIT_JUDGE`
    (a `REWARDKIT_MODEL` alone still runs the task's own judge)."""
    return not (env or {}).get(JUDGE_SELECTOR)


def _verifier_envs(task: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """Each `[verifier.env]` and `[steps.verifier.env]` mapping on *task*."""
    tables: list[object] = [task.get("verifier")]
    steps = task.get("steps")
    if isinstance(steps, list):
        tables += [step.get("verifier") for step in steps if isinstance(step, Mapping)]
    for table in tables:
        if isinstance(table, Mapping) and isinstance(env := table.get("env"), Mapping):
            yield env


def task_forwards_judge(task: Mapping[str, Any]) -> bool:
    """Whether a parsed task.toml's verifier, or any step's, forwards the launch's
    judge: its grader calls an AI judge the launch must name."""
    return any(JUDGE_SELECTOR in env for env in _verifier_envs(task))


def task_requires_judge(task: Mapping[str, Any]) -> bool:
    """Whether a verifier env forwards `REWARDKIT_JUDGE` with no non-empty default."""
    for env in _verifier_envs(task):
        for key, value in env.items():
            if not isinstance(value, str):
                continue
            for var, default in get_required_host_vars({key: value}):
                if var == JUDGE_SELECTOR and not (default or "").strip():
                    return True
    return False


def missing_launch_judge_refusal(
    *,
    requires_judge: bool,
    env: Mapping[str, str] | None,
    has_judge_credential: bool,
    graded_in_place: bool = False,
    subject_label: str | None = None,
) -> str | None:
    """Refusal text when a judge-required run has no judge selector or key."""
    if (
        requires_judge is not True
        or graded_in_place
        or has_judge_credential
        or not names_no_judge_selector(env)
    ):
        return None
    if subject_label:
        return f"{LAUNCH_JUDGE_REQUIRED} ({subject_label})"
    return LAUNCH_JUDGE_REQUIRED


#: Where Reward Kit reads rubric TOMLs: the task's own tests and each step's.
RUBRIC_GLOBS = ("tests/**/*.toml", "steps/*/tests/**/*.toml")
#: Grader scripts in the task's tests and each step's, by extension: all of `tests/`
#: would pull vendored trees, and another extension falls to the grader's own error.
GRADER_GLOBS = tuple(
    f"{base}/**/*.{ext}"
    for base in ("tests", "steps/*/tests")
    for ext in ("py", "sh", "bash", "js", "ts", "mjs", "rb", "r")
)
_NAME_A_JUDGE = "; name a judge with REWARDKIT_JUDGE or run without a judge key"


class UnroutableTaskJudge(ValueError):
    """A task's own judge no single own-key gateway route can carry."""


def grader_script_key_read(
    files: Mapping[str, bytes], key_names: Iterable[str]
) -> tuple[str, str] | None:
    """The first (script, name) of a non-TOML file naming a variable of *key_names*."""
    names = "|".join(map(re.escape, sorted(key_names)))
    if not names:
        return None
    pattern = re.compile(rf"\b({names})\b")
    for path in sorted(files):
        if path.endswith(
            ".toml"
        ):  # a `[verifier.env]` declares the name, never reads it
            continue
        if found := pattern.search(files[path].decode("utf-8", "replace")):
            return path, found.group(1)
    return None


def rubric_judge_names(files: Mapping[str, bytes]) -> list[str | None]:
    """The judge each rubric TOML names (None for none); a TOML counts as Reward Kit
    keeps it, with a `[judge]` table and criteria."""
    names: list[str | None] = []
    for path in sorted(files):
        try:
            doc = tomllib.loads(files[path].decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError):
            continue
        table = doc.get("judge")
        if isinstance(table, Mapping) and doc.get("criterion"):
            name = table.get("judge")
            names.append(name if isinstance(name, str) and name else None)
    return names


def task_default_judge_selector(
    names: list[str | None], credential_provider: str
) -> str | None:
    """The own-key route for the one model every rubric names on the key's provider,
    None when none names a judge; else `UnroutableTaskJudge` with the reason."""
    named = {name for name in names if name}
    if not named:
        return None
    if None in names or len(named) > 1:
        raise UnroutableTaskJudge(
            f"a saved key cannot judge this task: its rubrics name {len(named)} "
            f"judge(s) and {names.count(None)} rubric(s) name none; a saved key "
            f"judges one model{_NAME_A_JUDGE}"
        )
    (judge,) = named
    # Review (#2527): every own-key row's id is its credential provider's value, and
    # a row with no upstream (Google, Cursor) has no prefix, so the lookup agrees.
    row = MODEL_PROVIDERS.get(credential_provider)
    prefix = row.own_key_judge_prefix if row is not None else None
    # A rubric names its model by the row's own prefix, or the row's litellm wrapper.
    # Review finding shown invalid: `openai/byok/...` is the gateway's own route, not
    # a model a rubric names; a hand-built id the provider does not serve fails on the
    # caller's key at grading (PR 1703), as any wrong model name does.
    leads = (
        ()
        if row is None
        else (f"{row.credential_provider.value}/", f"{row.judge_route_prefix}/")
    )
    model_id = next(
        (judge.removeprefix(lead) for lead in leads if judge.startswith(lead)), ""
    )
    # Review finding shown invalid: every route key is minted with no `max_budget` (the
    # per-run limit went 2026-11-06), whichever row, so this adds no exposure an OpenAI
    # key lacks; Code rule 12 adds no cap without an incident.
    selector = f"{prefix}/{model_id}"
    # A selector the route shape refuses would leave the key bound, so it fails here.
    if (
        row is None
        or prefix is None
        or "$" in judge
        or not model_id
        or own_key_judge_row(selector) is not row
    ):
        raise UnroutableTaskJudge(
            f"a saved key cannot judge this task: its judge {judge!r} has no "
            f"gateway route on a saved {credential_provider} key{_NAME_A_JUDGE}"
        )
    return selector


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
        if cli is None or CredentialKind(credential_kind) not in cli.cli_kinds:
            return None
        env = {JUDGE_SELECTOR: cli.id, "REWARDKIT_MODEL": model}
    # The pick's own level when the judge takes it, else the judge's default.
    selector = effort_selector(env[JUDGE_SELECTOR])
    if selector is not None and effort in judge_effort_levels(env):
        env[selector] = str(effort)
    judged = with_default_judge_effort(env) or env
    return None if refused_job_env_selector_names(judged) else judged
