"""The host variables a task declares, and what the platform fills them with.

Harbor requires every no-default `${VAR}` in `[verifier.env]` and `[environment.env]`
of the host, so a value the platform holds must arrive under the task's own key."""

from __future__ import annotations

import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harbor.utils.env import get_required_host_vars

from ge_core.models.credential import (
    AGENT_CREDENTIAL_FILES,
    PROVIDER_CREDENTIAL_ENV_NAMES,
)
from ge_core.models.job_env import JOB_ENV_SELECTOR_NAMES
from ge_core.ports.gateway_route import GATEWAY_PROTOCOL_DEFINITIONS

__all__ = [
    "JUDGE_FILL_NAMES",
    "SERVICE_CHANNEL_NAMES",
    "RequiredVar",
    "job_required_host_vars",
    "required_host_vars",
    "verifier_fills",
]

#: The selector that chooses the judge; a run with none still fails before spend.
JUDGE_SELECTOR = "REWARDKIT_JUDGE"

#: Judge names a task may require that the selected judge does not use: they resolve
#: to empty. Derived from the selector and credential registries, never listed.
JUDGE_FILL_NAMES: frozenset[str] = (
    JOB_ENV_SELECTOR_NAMES
    | PROVIDER_CREDENTIAL_ENV_NAMES
    | {file.path_env for file in AGENT_CREDENTIAL_FILES}
) - {JUDGE_SELECTOR}

#: What a task's own Compose services may receive: the run's judge and its route.
SERVICE_CHANNEL_NAMES: frozenset[str] = (
    JUDGE_FILL_NAMES
    | {JUDGE_SELECTOR}
    | {channel.base_url_env for channel in GATEWAY_PROTOCOL_DEFINITIONS.values()}
)


@dataclass(frozen=True)
class RequiredVar:
    """One no-default `KEY = "${VAR}"` entry of a task's env section."""

    section: str
    key: str
    var: str


def required_host_vars(task_toml: str) -> tuple[RequiredVar, ...]:
    """The no-default host variables a task.toml's two env sections declare."""
    try:
        document = tomllib.loads(task_toml)
    except tomllib.TOMLDecodeError:
        return ()
    found: list[RequiredVar] = []
    for section in ("environment", "verifier"):
        table = document.get(section)
        env = table.get("env") if isinstance(table, dict) else None
        for key, value in (env if isinstance(env, dict) else {}).items():
            if not isinstance(value, str):
                continue
            found.extend(
                RequiredVar(section, key, var)
                for var, default in get_required_host_vars({key: value})
                if default is None
            )
    return tuple(found)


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
