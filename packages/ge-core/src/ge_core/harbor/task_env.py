"""The host variables a task declares, and what the platform fills them with.

Harbor requires every no-default `${VAR}` in `[verifier.env]` and `[environment.env]`
of the host, so a value the platform holds must arrive under the task's own key."""

from __future__ import annotations

import tomllib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harbor.utils.env import get_required_host_vars
from harbor.utils.env import is_sensitive_env_key as sensitive

from ge_cli_core.models.job_env import JOB_ENV_SELECTOR_NAMES
from ge_core.models.credential import (
    AGENT_CREDENTIAL_FILES,
    PROVIDER_CREDENTIAL_ENV_NAMES,
)
from ge_core.ports.gateway_route import GATEWAY_PROTOCOL_DEFINITIONS

__all__ = [
    "JUDGE_FILL_NAMES",
    "SERVICE_CHANNEL_NAMES",
    "RequiredVar",
    "environment_fills",
    "job_required_host_vars",
    "required_host_vars",
    "user_required_vars",
    "verifier_fills",
    "verifier_vars",
]

#: The selector that chooses the judge; a run with none still fails before spend.
JUDGE_SELECTOR = "REWARDKIT_JUDGE"

#: Judge names a task may require that the selected judge does not use: they resolve
#: to empty. Derived from the selector, credential and gateway-protocol registries.
JUDGE_FILL_NAMES: frozenset[str] = (
    JOB_ENV_SELECTOR_NAMES
    | PROVIDER_CREDENTIAL_ENV_NAMES
    | {file.path_env for file in AGENT_CREDENTIAL_FILES}
    | {channel.base_url_env for channel in GATEWAY_PROTOCOL_DEFINITIONS.values()}
) - {JUDGE_SELECTOR}

#: What a task's own Compose services may receive: the run's judge and its route.
SERVICE_CHANNEL_NAMES: frozenset[str] = JUDGE_FILL_NAMES | {JUDGE_SELECTOR}


@dataclass(frozen=True)
class RequiredVar:
    """One no-default `KEY = "${VAR}"` entry of a task's env section."""

    section: str
    key: str
    var: str


def _declared_vars(task_toml: str) -> Iterator[tuple[str, str, str, str | None]]:
    """Section, key, variable and default of each `${VAR}` in the two env sections."""
    # Review (PR 1328): a step verifier's env stays out. All 3,025 multi-step public
    # tasks, read 2026-10-30, set literals there and no `${VAR}`.
    try:
        document = tomllib.loads(task_toml)
    except tomllib.TOMLDecodeError:
        return
    for section in ("environment", "verifier"):
        table = document.get(section)
        env = table.get("env") if isinstance(table, dict) else None
        for key, value in (env if isinstance(env, dict) else {}).items():
            if isinstance(value, str):
                for var, default in get_required_host_vars({key: value}):
                    yield section, key, var, default


def required_host_vars(task_toml: str) -> tuple[RequiredVar, ...]:
    """The no-default host variables a task.toml's two env sections declare."""
    return tuple(
        RequiredVar(section, key, var)
        for section, key, var, default in _declared_vars(task_toml)
        if default is None
    )


def verifier_vars(task_toml: str) -> frozenset[str]:
    """Every host variable `[verifier.env]` reads, one with a default included."""
    return frozenset(
        var for section, _, var, _ in _declared_vars(task_toml) if section == "verifier"
    )


def user_required_vars(task_toml: str) -> list[str]:
    """Names a run leaves to its user: any no-default variable, and a secret its
    environment reads as `${VAR:-}`, which runs blank; never one the platform sends."""
    return sorted(
        {
            var
            for section, _, var, default in _declared_vars(task_toml)
            if var not in SERVICE_CHANNEL_NAMES
            and (
                default is None
                or (default == "" and section == "environment" and sensitive(var))
            )
        }
    )


def job_required_host_vars(config: Mapping[str, Any]) -> tuple[RequiredVar, ...]:
    """`required_host_vars` over every task of a job config that names a local path."""
    found: list[RequiredVar] = []
    for entry in config.get("tasks") or ():
        path = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(path, str):
            continue
        try:
            found.extend(required_host_vars((Path(path) / "task.toml").read_text()))
        except OSError:
            continue
    return tuple(found)


def environment_fills(
    required: Iterable[RequiredVar], secrets: Mapping[str, str]
) -> dict[str, str]:
    """The task secrets Harbor's own process gets, by variable: only those a no-default
    `[environment.env]` entry names, since Harbor resolves that table from it."""
    return {
        item.var: secrets[item.var]
        for item in required
        if item.section == "environment" and item.var in secrets
    }


def verifier_fills(
    required: Iterable[RequiredVar],
    supplied: Mapping[str, str],
    secrets: Mapping[str, str],
) -> tuple[dict[str, str], frozenset[str]]:
    """Values and empty keys for the verifier entries nothing else supplies.

    A key already supplied is left; else its variable's supplied value, else a task
    secret, else empty for a judge name; anything else is left for Harbor to name."""
    values: dict[str, str] = {}
    blank: set[str] = set()
    # Each key is filled whole: none of b0407d05's 258 tasks (one per reference
    # benchmark, read 2026-10-29) puts a `${VAR}` beside other text, reuses a judge key,
    # or aliases a secret to a key Harbor won't redact (GA_JUDGE_KEY and
    # WEBDEV_JUDGE_KEY, the only aliases, match its sensitive-key pattern).
    for item in required:
        if item.section != "verifier" or item.key in supplied or item.key in values:
            continue
        if item.var in supplied:
            values[item.key] = supplied[item.var]
        elif item.var in secrets:
            values[item.key] = secrets[item.var]
        elif item.var in JUDGE_FILL_NAMES:
            blank.add(item.key)
    return values, frozenset(blank)
