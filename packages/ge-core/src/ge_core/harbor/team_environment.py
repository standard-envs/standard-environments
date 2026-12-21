"""GE wiring for upstream `multi-agent-harness` (`TeamEnvironment` + `TeamAgent`)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Mapping
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from harbor.environments.base import BaseEnvironment
from harbor.environments.capabilities import EnvironmentResourceCapabilities

#: Source-build, frozen-image, and gateway-file kwargs forwarded by `LocalHarborRunner`.
_SOURCE_BUILD_KWARGS = frozenset(
    {
        "frozen_images",
        "source_build_state",
        "source_build_images",
        "source_build_registry_hosts",
        "source_build_gcp_registry_host",
        "source_build_registry_token_path",
        "source_build_owns_daemon",
        "ge_gateway_file",
    }
)
#: Private `0600` file carrying hub-only `GatewayRuntime` into `GeTeamEnvironment`.
GE_GATEWAY_FILE_KWARG = "ge_gateway_file"
#: Default inner harness when `team-agent` omits `kwargs.harness` (`agent.py:382`).
DEFAULT_TEAM_HARNESS = "codex"
#: Inner harnesses supported on GE's OpenAI/Anthropic gateway (`provider_support.py`).
TEAM_ADMITTED_HARNESSES = frozenset({"codex", "claude-code"})
#: Upstream `TeamEnvironment` default per-trial proxy cap (`environment.py:207`), which
#: `ge_api.services.jobs` reserves for a launch that names no budget.
DEFAULT_TEAM_BUDGET_USD = 5.0
#: Coroutine-scoped hub gateway keys for `upstream.resolve` (zero `os.environ` writes).
_GATEWAY_ENV_CTX: ContextVar[dict[str, str] | None] = ContextVar(
    "_ge_team_gateway_env", default=None
)
_PROXY_KEY_VARS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY")

#: Registered `bespokelabs-sandbox` backend name for GE's isolated Docker runner.
GE_DOCKER_BACKEND_NAME = "ge-docker"
#: Harness name used by GE job configs to select upstream `TeamAgent`.
TEAM_AGENT_NAME = "team-agent"
#: Upstream `TeamAgent` import path inside the batch-runner toolchain.
TEAM_AGENT_IMPORT_PATH = "multi_agent_harness.harbor.agent:TeamAgent"
#: Public name for the GE-bundled sequential strategy.
ROLE_RELAY_STRATEGY = "role-relay"
#: Trusted agent entry point used only for the sequential strategy.
_ROLE_RELAY_AGENT_IMPORT_PATH = "ge_core.harbor.role_relay_agent:RoleRelayTeamAgent"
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
        if key == "harness":
            if not isinstance(value, str) or value not in TEAM_ADMITTED_HARNESSES:
                allowed = ", ".join(sorted(TEAM_ADMITTED_HARNESSES))
                raise ValueError(f"team-agent harness must be one of: {allowed}")
        elif key == "orchestration":
            if not isinstance(value, str) or not _BUNDLED_STRATEGY_RE.fullmatch(value):
                raise ValueError(
                    "team-agent orchestration must name a bundled strategy, not a path"
                )
        elif key == "agent_names":
            if (
                not isinstance(value, str)
                or not value.strip()
                or not all(part.strip() for part in value.split(","))
            ):
                raise ValueError(
                    "team-agent agent_names must be a non-empty comma-separated string"
                )
        elif key == "max_turns" and (
            not isinstance(value, int) or isinstance(value, bool) or value < 1
        ):
            raise ValueError("team-agent max_turns must be a positive integer")
        admitted[key] = value
    return admitted


def team_inner_harness(agent_entry: Mapping[str, Any] | None) -> str:
    """Return the inner CLI harness for a `team-agent` entry (default `codex`)."""
    if isinstance(agent_entry, Mapping):
        kwargs = agent_entry.get("kwargs")
        if isinstance(kwargs, Mapping):
            harness = kwargs.get("harness")
            if isinstance(harness, str) and harness.strip():
                return harness.strip()
    return DEFAULT_TEAM_HARNESS


def team_agent_import_path(kwargs: Mapping[str, Any] | None) -> str:
    """Choose the GE adapter for the admitted sequential strategy name."""
    if kwargs and kwargs.get("orchestration") == ROLE_RELAY_STRATEGY:
        return _ROLE_RELAY_AGENT_IMPORT_PATH
    return TEAM_AGENT_IMPORT_PATH


def _read_gateway_file(raw_path: str) -> dict[str, Any]:
    """Read a hub-only gateway JSON file via `O_NOFOLLOW` without unlinking.

    Harbor constructs one environment per trial, so `discard_secrets` wipes it.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(Path(raw_path), flags)
    try:
        handle = os.fdopen(fd, "r", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
    with handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("team gateway file payload must be a JSON object")
    return data


def _install_upstream_resolve_hook() -> None:
    """Wrap `multi_agent_harness.harbor.upstream.resolve` with `_GATEWAY_ENV_CTX`."""
    import multi_agent_harness.harbor.upstream as upstream_mod

    if getattr(upstream_mod, "_ge_resolve_hooked", False):
        return
    orig_resolve = upstream_mod.resolve

    def _ge_resolve(
        mode: str, environ: Any, session_id: str, harness: Any = None
    ) -> Any:
        """Supply GE hub-only gateway keys from `_GATEWAY_ENV_CTX` when active."""
        ctx_env = _GATEWAY_ENV_CTX.get()
        if ctx_env is not None:
            return orig_resolve(mode, ctx_env, session_id, harness=harness)
        return orig_resolve(mode, environ, session_id, harness=harness)

    upstream_mod.resolve = _ge_resolve
    upstream_mod._ge_resolve_hooked = True


def _merged_proxy_pricing(
    model: str | None, pricing: Mapping[str, float]
) -> dict[str, Any]:
    """Overlay GE's admitted model pricing onto upstream `proxy/pricing.json`."""
    from multi_agent_harness.proxy.metering import Pricing

    base_table = Pricing.load().table
    merged: dict[str, Any] = {
        k: (dict(v) if isinstance(v, Mapping) else v) for k, v in base_table.items()
    }
    entry = {str(k): float(v) for k, v in pricing.items()}
    names = [model] if model else []
    if model and "/" in model:
        short = model.split("/")[-1]
        if short and short not in names:
            names.append(short)
    is_free_route = entry.get("input") == 0.0 and entry.get("output") == 0.0
    for provider in ("openai", "anthropic", "gemini"):
        bucket = dict(merged.get(provider) or {})
        for name in names:
            existing = bucket.get(name)
            if isinstance(existing, Mapping) and not is_free_route:
                # Preserve upstream-only tiers (e.g. cache_write_1h, long_context).
                bucket[name] = {**existing, **entry}
            else:
                bucket[name] = dict(entry)
        merged[provider] = bucket
    return merged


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
            self._ge_source_owns_daemon = bool(
                kwargs.pop("source_build_owns_daemon", False)
            )
            self._ge_source_builder: Any = None
            raw_gateway_file = kwargs.pop(GE_GATEWAY_FILE_KWARG, None)
            self._ge_gateway_key: str | None = None
            self._ge_gateway_model: str | None = None
            self._ge_gateway_pricing: dict[str, float] | None = None
            if unwrap_team_policies and raw_gateway_file:
                gw = _read_gateway_file(str(raw_gateway_file))
                key = gw.get("key")
                base_url = gw.get("base_url")
                if (
                    not isinstance(key, str)
                    or not key
                    or not isinstance(base_url, str)
                    or not base_url
                ):
                    raise ValueError("team gateway file missing key or base_url")
                self._ge_gateway_key = key
                model = gw.get("model")
                self._ge_gateway_model = (
                    str(model) if isinstance(model, str) and model else None
                )
                raw_pricing = gw.get("model_pricing")
                if isinstance(raw_pricing, Mapping) and raw_pricing:
                    self._ge_gateway_pricing = {
                        str(k): float(v) for k, v in raw_pricing.items()
                    }
                kwargs["model_upstream"] = base_url
                if gw.get("budget_usd") is not None:
                    kwargs["budget_usd"] = float(gw["budget_usd"])
                if gw.get("agent_budget_usd") is not None:
                    kwargs["agent_budget_usd"] = float(gw["agent_budget_usd"])
            super().__init__(*args, **kwargs)

        async def _start_with_gateway_ctx(self, force_build: bool) -> None:
            """Run `super().start` under `_GATEWAY_ENV_CTX` when a hub key is held."""
            if not self._ge_gateway_key:
                await super().start(force_build=force_build)
                return
            _install_upstream_resolve_hook()
            token = _GATEWAY_ENV_CTX.set(
                dict.fromkeys(_PROXY_KEY_VARS, self._ge_gateway_key)
            )
            try:
                await super().start(force_build=force_build)
            finally:
                _GATEWAY_ENV_CTX.reset(token)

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
                            owns_daemon=self._ge_source_owns_daemon,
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
                            await self._start_with_gateway_ctx(force_build=False)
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
            await self._start_with_gateway_ctx(force_build=force_build)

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

        async def _start_services(self: Any) -> None:
            """Overlay GE model pricing and enforce `0600 root:root` on hub secrets."""
            import multi_agent_harness.harbor.environment as env_mod

            state_dir = getattr(env_mod, "STATE_DIR", "/var/lib/multi-agent-harness")
            secret_dir = getattr(env_mod, "SECRET_DIR", "/run/multi-agent-harness")
            if self._ge_gateway_pricing is not None:
                merged = _merged_proxy_pricing(
                    self._ge_gateway_model, self._ge_gateway_pricing
                )
                pricing_path = f"{state_dir}/pricing.json"
                await self.hub.upload_bytes(
                    json.dumps(merged, indent=1).encode("utf-8"), pricing_path
                )
                self.service_limits["PROXY_PRICING"] = pricing_path
            await super(_GeSourceAwareEnvironment, self)._start_services()
            await self.hub.check(
                f"chown 0:0 {secret_dir} {secret_dir}/* "
                f"&& chmod 700 {secret_dir} && chmod 600 {secret_dir}/*",
                "lock hub secrets to root:root 0600",
            )

        _GeSourceAwareEnvironment.agent_policy = _agent_policy
        _GeSourceAwareEnvironment.hub_policy = _hub_policy
        _GeSourceAwareEnvironment._start_services = _start_services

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
            team_only = set(getattr(env_mod, "TEAM_KWARGS", ())) | {
                GE_GATEWAY_FILE_KWARG
            }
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
    "DEFAULT_TEAM_HARNESS",
    "GE_DOCKER_BACKEND_NAME",
    "GE_GATEWAY_FILE_KWARG",
    "GeTeamEnvironment",
    "ROLE_RELAY_STRATEGY",
    "TEAM_AGENT_ADMITTED_KWARGS",
    "TEAM_AGENT_IMPORT_PATH",
    "TEAM_AGENT_NAME",
    "TEAM_ENVIRONMENT_IMPORT_PATH",
    "admit_team_agent_kwargs",
    "is_team_job_config",
    "team_agent_import_path",
    "team_environment_kwargs",
    "team_inner_harness",
    "team_sizing_inputs",
]
