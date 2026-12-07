"""GE wiring for upstream `multi-agent-harness` (`TeamEnvironment` + `TeamAgent`).

`GeTeamEnvironment` is a thin Harbor `BaseEnvironment` entry point that
registers the `ge-docker` backend inside the `harbor run` subprocess and
delegates unmodified to `multi_agent_harness.harbor.environment:TeamEnvironment`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from harbor.environments.base import BaseEnvironment
from harbor.environments.capabilities import EnvironmentResourceCapabilities

from ge_core.harbor.ge_docker_backend import BACKEND_NAME, register_ge_docker_backend

#: Harness name used by GE job configs to select upstream `TeamAgent`.
TEAM_AGENT_NAME = "team-agent"
#: Upstream `TeamAgent` import path inside the batch-runner toolchain.
TEAM_AGENT_IMPORT_PATH = "multi_agent_harness.harbor.agent:TeamAgent"
#: GE environment import path that registers `ge-docker` before `TeamEnvironment`.
TEAM_ENVIRONMENT_IMPORT_PATH = "ge_core.harbor.team_environment:GeTeamEnvironment"
#: Default number of agent sandboxes in `TeamEnvironment` (`environment.py:207`).
DEFAULT_TEAM_AGENTS = 2
#: Harbor Docker-only and unsafe kwargs stripped before `TeamEnvironment`.
_STRIPPED_ENV_KWARGS = frozenset(
    {"enable_ssh", "requested_docker_stream", "auto_mounting", "backend_options"}
)
#: Scalar `TeamAgent` kwargs admitted by GE in PR 1 (no file paths or custom scripts).
TEAM_AGENT_ADMITTED_KWARGS = frozenset(
    {"harness", "orchestration", "agent_names", "max_turns"}
)
_BUNDLED_STRATEGY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def is_mixed_team_job_config(job_config: Mapping[str, Any] | None) -> bool:
    """Return True when *job_config* mixes `team-agent` with non-team agents."""
    if not isinstance(job_config, Mapping):
        return False
    agents = job_config.get("agents")
    if not isinstance(agents, list) or not agents:
        return False
    names = [agent.get("name") for agent in agents if isinstance(agent, Mapping)]
    has_team = any(name == TEAM_AGENT_NAME for name in names)
    has_other = any(name != TEAM_AGENT_NAME for name in names)
    return has_team and has_other


def is_team_job_config(job_config: Mapping[str, Any] | None) -> bool:
    """Return True when *job_config* exclusively requests the team runner."""
    if not isinstance(job_config, Mapping):
        return False
    agents = job_config.get("agents")
    if isinstance(agents, list) and agents:
        return all(
            isinstance(agent, Mapping) and agent.get("name") == TEAM_AGENT_NAME
            for agent in agents
        )
    env = job_config.get("environment")
    return isinstance(env, Mapping) and (
        env.get("import_path") == TEAM_ENVIRONMENT_IMPORT_PATH
    )


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def team_sizing_inputs(
    job_config: Mapping[str, Any] | None,
) -> tuple[int, int | None, int | None]:
    """Return `(n_agents, hub_cpus, hub_memory_mb)` from *job_config*'s env kwargs."""
    merged: dict[str, Any] = {}
    if isinstance(job_config, Mapping):
        env = job_config.get("environment")
        if isinstance(env, Mapping) and isinstance(env.get("kwargs"), Mapping):
            merged.update(env["kwargs"])
    n_agents = _positive_int(merged.get("n_agents")) or DEFAULT_TEAM_AGENTS
    hub_cpus = _positive_int(merged.get("hub_cpus"))
    hub_memory_mb = _positive_int(merged.get("hub_memory_mb"))
    return n_agents, hub_cpus, hub_memory_mb


def admit_team_agent_kwargs(kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and return admitted scalar kwargs for `TeamAgent`."""
    admitted: dict[str, Any] = {}
    for key, value in kwargs.items():
        if key not in TEAM_AGENT_ADMITTED_KWARGS:
            raise ValueError(f"team-agent launch option {key!r} is not admitted")
        if key == "orchestration" and (
            not isinstance(value, str) or not _BUNDLED_STRATEGY_RE.fullmatch(value)
        ):
            raise ValueError(
                "team-agent orchestration must name a bundled strategy, not a path"
            )
        admitted[key] = value
    return admitted


def team_environment_kwargs(env_kwargs: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return `TeamEnvironment` kwargs enforcing GE's isolated `ge-docker` backend."""
    cleaned = {
        k: v for k, v in (env_kwargs or {}).items() if k not in _STRIPPED_ENV_KWARGS
    }
    cleaned["backend"] = BACKEND_NAME
    cleaned.setdefault("hub_size_at", "start")
    return cleaned


def _upstream_team_environment_class() -> type[BaseEnvironment]:
    register_ge_docker_backend()
    from multi_agent_harness.harbor.environment import TeamEnvironment

    return TeamEnvironment


class GeTeamEnvironment(BaseEnvironment):
    """Harbor environment entry point delegating unmodified to `TeamEnvironment`."""

    def __new__(cls, *args: Any, **kwargs: Any) -> BaseEnvironment:
        team_cls = _upstream_team_environment_class()
        cleaned = team_environment_kwargs(kwargs)
        return team_cls(*args, **cleaned)

    @classmethod
    def preflight(cls, kwargs: dict[str, Any] | None = None) -> None:
        try:
            team_cls = _upstream_team_environment_class()
        except ImportError as exc:
            raise RuntimeError(
                "team-agent requires multi-agent-harness and bespokelabs-sandbox "
                "(pre-installed in the gcpbatch runner image)"
            ) from exc
        team_cls.preflight(kwargs=team_environment_kwargs(kwargs))

    @classmethod
    def resource_capabilities(cls) -> EnvironmentResourceCapabilities:
        try:
            team_cls = _upstream_team_environment_class()
            return team_cls.resource_capabilities()
        except ImportError:
            return BaseEnvironment.resource_capabilities()

    @staticmethod
    def type() -> str:
        return "multi-agent-harness-team"


__all__ = [
    "DEFAULT_TEAM_AGENTS",
    "GeTeamEnvironment",
    "TEAM_AGENT_ADMITTED_KWARGS",
    "TEAM_AGENT_IMPORT_PATH",
    "TEAM_AGENT_NAME",
    "TEAM_ENVIRONMENT_IMPORT_PATH",
    "admit_team_agent_kwargs",
    "is_mixed_team_job_config",
    "is_team_job_config",
    "team_environment_kwargs",
    "team_sizing_inputs",
]
