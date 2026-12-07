"""GE wiring for upstream `multi-agent-harness` (`TeamEnvironment` + `TeamAgent`)."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from harbor.environments.base import BaseEnvironment
from harbor.environments.capabilities import EnvironmentResourceCapabilities

#: Source-build and frozen-image kwargs forwarded by `LocalHarborRunner`.
_SOURCE_BUILD_KWARGS = frozenset(
    {
        "frozen_images",
        "source_build_state",
        "source_build_images",
        "source_build_registry_hosts",
        "source_build_gcp_registry_host",
        "source_build_registry_token_path",
    }
)

#: Registered `bespokelabs-sandbox` backend name for GE's isolated Docker runner.
GE_DOCKER_BACKEND_NAME = "ge-docker"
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
    """Parse *value* as a positive integer, returning None otherwise."""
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
    cleaned["backend"] = GE_DOCKER_BACKEND_NAME
    cleaned.setdefault("hub_size_at", "start")
    return cleaned


def _upstream_team_environment_class() -> type[BaseEnvironment]:
    """Register `ge-docker` and import upstream `TeamEnvironment`."""
    from ge_core.harbor.ge_docker_backend import register_ge_docker_backend

    register_ge_docker_backend()
    from multi_agent_harness.harbor.environment import TeamEnvironment

    return TeamEnvironment


_SUBCLASS_CACHE: dict[tuple[type[Any], bool], type[Any]] = {}


def _propagate_built_image(env: Any, image: str) -> None:
    """Propagate a built `main` image to *env*, its hub, and all agents."""
    env.task_env_config = env.task_env_config.model_copy(update={"docker_image": image})
    hub = getattr(env, "hub", None)
    if hub is not None and getattr(hub, "task_env_config", None) is not None:
        hub.task_env_config = hub.task_env_config.model_copy(
            update={"docker_image": image}
        )
    agents = getattr(env, "agents", None)
    if isinstance(agents, Mapping):
        for member in agents.values():
            if getattr(member, "task_env_config", None) is not None:
                member.task_env_config = member.task_env_config.model_copy(
                    update={"docker_image": image}
                )


def _source_aware_env_class(
    base_cls: type[Any], *, unwrap_team_policies: bool
) -> type[Any]:
    """Return a *base_cls* subclass running `TaskImageBuilder` on `on_demand` tasks."""
    cache_key = (base_cls, unwrap_team_policies)
    cached = _SUBCLASS_CACHE.get(cache_key)
    if cached is not None:
        return cached

    class _GeSourceAwareEnvironment(base_cls):
        """`TeamEnvironment`/`SandboxMember` subclass running isolated source builds."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            """Extract GE source-build and frozen-image kwargs before *base_cls*."""
            raw_frozen = kwargs.pop("frozen_images", None) or {}
            if raw_frozen:
                from ge_core.harbor.pinned_environment import validate_digest_aliases

                validate_digest_aliases(raw_frozen)
            self._ge_frozen_images: dict[str, str] = {
                alias: ref for alias, ref in raw_frozen.items() if alias != ref
            }
            raw_state = kwargs.pop("source_build_state", None)
            self._ge_source_state = Path(raw_state) if raw_state else None
            self._ge_source_images = kwargs.pop("source_build_images", None)
            self._ge_source_registry_hosts = tuple(
                kwargs.pop("source_build_registry_hosts", None) or ()
            )
            self._ge_source_gcp_registry_host = kwargs.pop(
                "source_build_gcp_registry_host", None
            )
            self._ge_source_registry_token_path = kwargs.pop(
                "source_build_registry_token_path", None
            )
            self._ge_source_builder: Any = None
            super().__init__(*args, **kwargs)

        async def start(self, force_build: bool) -> None:
            """Build `on_demand` recipes via `TaskImageBuilder` before start."""
            env_dir = getattr(self, "environment_dir", None)
            if isinstance(env_dir, Path):
                from ge_core.harbor.image_build import (
                    TaskImageBuilder,
                    make_task_image_builder,
                )
                from ge_core.harbor.image_sources import inspect_image_sources
                from ge_core.harbor.source_environment import (
                    source_build_clock,
                    task_build_role,
                )

                root, role = task_build_role(env_dir)
                if (root / "task.toml").is_file():
                    sources = await asyncio.to_thread(inspect_image_sources, root)
                    if sources is not None and (
                        sources.ordered(role)
                        or any(
                            key.startswith(role + "/") for key in sources.image_services
                        )
                    ):
                        trial_paths = getattr(self, "trial_paths", None)
                        log_dir = (
                            trial_paths.trial_dir
                            if trial_paths is not None
                            and getattr(trial_paths, "trial_dir", None) is not None
                            else root
                        )
                        self_any: Any = self
                        task_cfg = self_any.task_env_config
                        builder = await make_task_image_builder(
                            TaskImageBuilder,
                            sources,
                            role,
                            log_dir / f"image-build-{role.replace('/', '-')}.jsonl",
                            state=self._ge_source_state,
                            registry_images=self._ge_source_images,
                            cpus=task_cfg.cpus,
                            memory_mb=task_cfg.memory_mb,
                            registry_hosts=self._ge_source_registry_hosts,
                            gcp_registry_host=self._ge_source_gcp_registry_host,
                            registry_token_path=self._ge_source_registry_token_path,
                        )
                        self._ge_source_builder = builder
                        try:
                            clock = await asyncio.to_thread(
                                source_build_clock,
                                root,
                                role,
                                sources,
                                task_cfg.build_timeout_sec,
                            )
                            images = await builder.build(clock)
                            if "main" in images:
                                _propagate_built_image(self, images["main"])
                            await super().start(force_build=False)
                            return
                        except BaseException:
                            try:
                                await asyncio.shield(self.stop(delete=True))
                            except Exception:  # noqa: BLE001
                                logging.getLogger(__name__).exception(
                                    "team source image cleanup failed"
                                )
                            raise
            if self._ge_frozen_images:
                task_cfg = getattr(self, "task_env_config", None)
                image = getattr(task_cfg, "docker_image", None)
                if image in self._ge_frozen_images:
                    _propagate_built_image(self, self._ge_frozen_images[image])
            await super().start(force_build=force_build)

        async def stop(self, delete: bool) -> None:
            """Stop the environment and close any active `TaskImageBuilder`."""
            try:
                await super().stop(delete=True if self._ge_source_builder else delete)
            finally:
                if self._ge_source_builder is not None:
                    await asyncio.shield(self._ge_source_builder.close())
                    self._ge_source_builder = None

    if unwrap_team_policies:

        def _agent_policy(self: Any, policy: Any, name: str | None = None) -> Any:
            """Unwrap Harbor 0.28 `PolicyResolution` from upstream `agent_policy`."""
            res = super(_GeSourceAwareEnvironment, self).agent_policy(policy, name)
            return getattr(res, "policy", res)

        def _hub_policy(self: Any, policy: Any) -> Any:
            """Unwrap Harbor 0.28 `PolicyResolution` from upstream `hub_policy`."""
            res = super(_GeSourceAwareEnvironment, self).hub_policy(policy)
            return getattr(res, "policy", res)

        _GeSourceAwareEnvironment.agent_policy = _agent_policy
        _GeSourceAwareEnvironment.hub_policy = _hub_policy

    _SUBCLASS_CACHE[cache_key] = _GeSourceAwareEnvironment
    return _GeSourceAwareEnvironment


class GeTeamEnvironment(BaseEnvironment):
    """Harbor environment entry point delegating to `TeamEnvironment` safely."""

    def __new__(cls, *args: Any, **kwargs: Any) -> BaseEnvironment:
        """Instantiate source-build-aware `TeamEnvironment` or verifier member."""
        team_cls = _upstream_team_environment_class()
        cleaned = team_environment_kwargs(kwargs)
        import multi_agent_harness.harbor.environment as env_mod

        is_verifier_fn = getattr(env_mod, "is_separate_verifier", None)
        member_cls = getattr(env_mod, "SandboxMember", None)
        if (
            callable(is_verifier_fn)
            and isinstance(member_cls, type)
            and is_verifier_fn(
                cleaned.get("environment_dir"), cleaned.get("session_id")
            )
        ):
            team_only = set(getattr(env_mod, "TEAM_KWARGS", ()))
            member_kwargs = {k: v for k, v in cleaned.items() if k not in team_only}
            wrapped_member = _source_aware_env_class(
                member_cls, unwrap_team_policies=False
            )
            return wrapped_member(*args, **member_kwargs)
        wrapped_cls = _source_aware_env_class(team_cls, unwrap_team_policies=True)
        return wrapped_cls(*args, **cleaned)

    @classmethod
    def preflight(cls, kwargs: dict[str, Any] | None = None) -> None:
        """Verify team packages are installed and delegate to `TeamEnvironment`."""
        try:
            team_cls = _upstream_team_environment_class()
        except ImportError as exc:
            raise RuntimeError(
                "team-agent requires multi-agent-harness and bespokelabs-sandbox "
                "(pre-installed in the gcpbatch runner image)"
            ) from exc
        cleaned = {
            k: v
            for k, v in team_environment_kwargs(kwargs).items()
            if k not in _SOURCE_BUILD_KWARGS
        }
        team_cls.preflight(kwargs=cleaned)

    @classmethod
    def resource_capabilities(cls) -> EnvironmentResourceCapabilities:
        """Return upstream `TeamEnvironment` resource capabilities when installed."""
        try:
            team_cls = _upstream_team_environment_class()
            return team_cls.resource_capabilities()
        except ImportError:
            return BaseEnvironment.resource_capabilities()

    @staticmethod
    def type() -> str:
        """Return the Harbor environment type label for team runs."""
        return "multi-agent-harness-team"


__all__ = [
    "DEFAULT_TEAM_AGENTS",
    "GE_DOCKER_BACKEND_NAME",
    "GeTeamEnvironment",
    "TEAM_AGENT_ADMITTED_KWARGS",
    "TEAM_AGENT_IMPORT_PATH",
    "TEAM_AGENT_NAME",
    "TEAM_ENVIRONMENT_IMPORT_PATH",
    "admit_team_agent_kwargs",
    "is_team_job_config",
    "team_environment_kwargs",
    "team_sizing_inputs",
]
