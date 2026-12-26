"""The runner's one hard requirement: survive our own restart (SPEC 8.7).

`harbor_bin` is pointed at a stand-in shell command so these exercise the
durability machinery -- handle file, exit code, resume -- without needing
Harbor, Docker, or a model key. What is under test is our plumbing; what
happens inside a real run is Harbor's business (D11).
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import importlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import textwrap
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path, PurePosixPath
from types import ModuleType, SimpleNamespace
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
import yaml
from process_support import pid_dead

import ge_core.adapters.local_runner as local_runner_module
from ge_cli_core.credential_channel import RoleCredentialChannel
from ge_cli_core.models.job_env import JOB_ENV_SELECTOR_VALUES
from ge_core.adapters.local_runner import (
    LocalHarborRunner,
    UnsafeJobEnvironment,
    UnsafeModelRoute,
    UnsafeRuntimeState,
)
from ge_core.benchmark_agents.port_keys import PROMPT_CACHE_MODELS_ENV
from ge_core.harbor import evidence as harbor_evidence
from ge_core.harbor.harness_hosts import run_hosts
from ge_core.harbor.provider_liveness import DOCKER_CLIENT_ENV_NAMES
from ge_core.harbor_runtime import runtime_state as probe_runtime_state
from ge_core.harbor_runtime import signal_runtime
from ge_core.models.credential import (
    PROVIDER_ENV_SURFACE,
    CredentialKind,
    CredentialMaterial,
    CredentialProvider,
    env_for,
)
from ge_core.models.market import CredentialSource
from ge_core.pinned_clis import UPDATE_OFF, judge_minimum_env
from ge_core.ports.model_gateway import (
    GatewayKind,
    ModelPrice,
    ModelRoute,
    ModelRouteTarget,
    ProviderRuntimeRoute,
)
from ge_core.ports.runner import JobRunner, JobSpec, RunHandle, RunStatus, RuntimeState
from ge_core.process_identity import process_start_identity
from ge_core.pytest_isolation import await_terminal as _await_terminal

#: Every CLI's update switch; the runner gives the verifier all of them.
_JUDGE_SWITCHES = {
    **{k: v for env in UPDATE_OFF.values() for k, v in env.items()},
    "LITELLM_DROP_PARAMS": "true",
}
_PRIVATE_KEY_BODY = "g" * 40
_PRIVATE_KEY = (
    f"-----BEGIN PRIVATE KEY-----\n{_PRIVATE_KEY_BODY}\n-----END PRIVATE KEY-----"
)


def _spec(**overrides) -> JobSpec:
    base = {
        "job_id": uuid4(),
        "harbor_job_config": {
            "agents": [{"name": "claude-code"}],
            "n_attempts": 2,
        },
    }
    return JobSpec(**(base | overrides))


def test_admitted_source_images_use_bounded_builder(tmp_path):
    """Admitted private image pins select the bounded source builder."""
    images = {"alpine:3": "docker.io/library/alpine@sha256:" + "b" * 64}
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    rendered = runner._render_config(
        _spec(environment_kwargs={"source_build_images": images})
    )
    assert rendered["environment"]["import_path"] == (
        "ge_core.harbor.source_environment:SourceDockerEnvironment"
    )
    assert rendered["environment"]["kwargs"]["source_build_images"] == images
    assert "images" not in rendered["environment"]["kwargs"]


def test_source_harness_setup_and_inference_have_distinct_allowlists(tmp_path):
    """Install hosts stay in setup; an explicit offline verifier remains offline."""
    from harbor.models.job.config import JobConfig
    from harbor.models.task.config import TaskConfig, VerifierEnvironmentMode
    from harbor.trial.network_policy import resolve_trial_network_plan

    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    rendered = runner._render_config(
        _spec(
            harbor_job_config={"agents": [{"name": "codex"}]},
            environment_kwargs={"source_build_images": {}},
        )
    )
    parsed = JobConfig.model_validate(rendered)
    task = TaskConfig.model_validate(
        {
            "agent": {"network_mode": "no-network"},
            "environment": {"network_mode": "no-network"},
            "verifier": {"network_mode": "no-network"},
        }
    )
    plan = resolve_trial_network_plan(
        task,
        parsed.agents[0],
        parsed.environment,
        parsed.verifier,
        None,
        verifier_mode=VerifierEnvironmentMode.SHARED,
    )
    assert {"registry.npmjs.org"} <= set(plan.agent_env_baseline.allowed_hosts)
    assert {"chatgpt.com"} <= set(plan.agent_phase.allowed_hosts)
    assert "registry.npmjs.org" not in plan.agent_phase.allowed_hosts
    assert plan.verifier_phase.network_mode.value == "no-network"
    assert not plan.verifier_phase.allowed_hosts


def test_openrouter_route_uses_private_role_channel_and_exact_harbor_config(
    tmp_path: Path,
) -> None:
    observed = datetime.now(UTC)
    route = ModelRoute(
        route_id=uuid4(),
        gateway_kind=GatewayKind.DIRECT_OPENROUTER,
        provider=CredentialProvider.OPENROUTER,
        credential_id=uuid4(),
        credential_source=CredentialSource.BYO_API_KEY,
        endpoint="https://snapshot.openrouter.example/api/v1",
        catalog_observed_at=observed,
        fresh_until=observed + timedelta(minutes=5),
        targets=(
            ModelRouteTarget(
                ordinal=0,
                harness="aider",
                provider_model_id="openai/gpt-4.1",
                harbor_model_name="openrouter/openai/gpt-4.1",
                price=ModelPrice(
                    input_usd_per_token=Decimal("0.000001"),
                    output_usd_per_token=Decimal("0.000002"),
                    observed_at=observed,
                ),
            ),
        ),
        total_estimated_usd=Decimal("0.3"),
        runtime=ProviderRuntimeRoute(
            api_key_env="OPENROUTER_API_KEY",
            base_url_env="OPENROUTER_BASE_URL",
            base_url="https://snapshot.openrouter.example/api/v1",
        ),
    )
    spec = _spec(
        harbor_job_config={
            "agents": [{"name": "aider", "model_name": "openrouter/openai/gpt-4.1"}]
        },
        credential=env_for(
            CredentialProvider.OPENROUTER,
            CredentialKind.API_KEY,
            "sk-or-v1-runner-route-A9x_Kd3Qw8Ex2mQw8Ex2m",
        ),
        model_route=route,
    )
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    config = runner._render_config(spec)
    agent, verifier = runner._credential_channels(spec, runner.job_dir(spec.job_id))

    # The runner adds the route's own host to every task's agent phase (2026-10-28).
    assert config["agents"] == [
        {
            "name": "aider",
            "model_name": "openrouter/openai/gpt-4.1",
            "extra_allowed_hosts": ["snapshot.openrouter.example"],
        }
    ]
    assert agent.env["OPENROUTER_BASE_URL"] == route.endpoint
    assert "OPENROUTER_BASE_URL" not in runner._child_env(spec)
    assert verifier.env == _JUDGE_SWITCHES
    with pytest.raises(UnsafeModelRoute):
        runner._render_config(
            spec.model_copy(
                update={"harbor_job_config": {"agents": [{"name": "aider"}]}}
            )
        )


def _cache_route(
    observed: datetime,
    targets: tuple[tuple[str, Decimal | None], ...],
) -> ModelRoute:
    """A direct OpenRouter route; each target is (model id, cache-write price)."""
    return ModelRoute(
        route_id=uuid4(),
        gateway_kind=GatewayKind.DIRECT_OPENROUTER,
        provider=CredentialProvider.OPENROUTER,
        credential_id=uuid4(),
        credential_source=CredentialSource.BYO_API_KEY,
        endpoint="https://snapshot.openrouter.example/api/v1",
        catalog_observed_at=observed,
        fresh_until=observed + timedelta(minutes=5),
        targets=tuple(
            ModelRouteTarget(
                ordinal=ordinal,
                harness="atlas",
                provider_model_id=model_id,
                harbor_model_name=f"openrouter/{model_id}",
                price=ModelPrice(
                    input_usd_per_token=Decimal("0.000001"),
                    output_usd_per_token=Decimal("0.000002"),
                    observed_at=observed,
                    input_cache_write_usd_per_token=write_price,
                ),
            )
            for ordinal, (model_id, write_price) in enumerate(targets)
        ),
        total_estimated_usd=Decimal("0.3"),
        runtime=ProviderRuntimeRoute(
            api_key_env="OPENROUTER_API_KEY",
            base_url_env="OPENROUTER_BASE_URL",
            base_url="https://snapshot.openrouter.example/api/v1",
        ),
    )


def _cache_spec(route: ModelRoute) -> JobSpec:
    """A job whose agent credential can carry the route's OpenRouter key."""
    return _spec(
        harbor_job_config={
            "agents": [
                {
                    "name": "atlas",
                    "model_name": route.targets[0].harbor_model_name,
                }
            ]
        },
        credential=env_for(
            CredentialProvider.OPENROUTER,
            CredentialKind.API_KEY,
            "sk-or-v1-runner-route-A9x_Kd3Qw8Ex2mQw8Ex2m",
        ),
        model_route=route,
    )


def test_agent_env_carries_the_cache_models_flag_for_a_write_priced_target(
    tmp_path: Path,
) -> None:
    """The agent channel maps each model that needs markers to its own points."""
    observed = datetime.now(UTC)
    write = Decimal("0.000000125")
    route = _cache_route(
        observed,
        (
            ("qwen/qwen3.7-flash", write),
            ("google/gemini-3.7-flash", write),
            ("openai/gpt-4.1", None),
            ("anthropic/claude-haiku-4.5", None),
        ),
    )
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _cache_spec(route)

    agent, verifier = runner._credential_channels(spec, runner.job_dir(spec.job_id))

    assert json.loads(agent.env[PROMPT_CACHE_MODELS_ENV]) == {
        "openrouter/qwen/qwen3.7-flash": [
            {"location": "message", "role": "system"},
            {"location": "message", "index": -1},
        ],
        "openrouter/google/gemini-3.7-flash": [
            {"location": "message", "role": "system"},
        ],
        "openrouter/anthropic/claude-haiku-4.5": [
            {"location": "message", "role": "system"},
            {"location": "message", "index": -1},
        ],
    }
    assert PROMPT_CACHE_MODELS_ENV not in verifier.env
    assert PROMPT_CACHE_MODELS_ENV not in runner._child_env(spec)


@pytest.mark.parametrize("priced", [True, False])
def test_agent_env_has_no_cache_flag_when_no_target_needs_markers(
    tmp_path: Path,
    priced: bool,
) -> None:
    """A route whose prices need no markers leaves the agent env unchanged."""
    observed = datetime.now(UTC)
    route = _cache_route(observed, (("openai/gpt-4.1", None),))
    if not priced:
        from dataclasses import replace

        route = replace(route, targets=(replace(route.targets[0], price=None),))
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _cache_spec(route)

    agent, _verifier = runner._credential_channels(spec, runner.job_dir(spec.job_id))

    assert PROMPT_CACHE_MODELS_ENV not in agent.env
    assert agent.env["OPENROUTER_BASE_URL"] == route.endpoint


def test_a_reasoning_effort_kwarg_rides_beside_the_admitted_route(
    tmp_path: Path,
) -> None:
    """Agent model effort (2026-09-14): Harbor `agents[].kwargs` on an admitted
    route is not a route change, and only flat scalars may reach Harbor."""
    observed = datetime.now(UTC)
    route = ModelRoute(
        route_id=uuid4(),
        gateway_kind=GatewayKind.DIRECT_OPENROUTER,
        provider=CredentialProvider.OPENROUTER,
        credential_id=uuid4(),
        credential_source=CredentialSource.BYO_API_KEY,
        endpoint="https://snapshot.openrouter.example/api/v1",
        catalog_observed_at=observed,
        fresh_until=observed + timedelta(minutes=5),
        targets=(
            ModelRouteTarget(
                ordinal=0,
                harness="codex",
                provider_model_id="openai/gpt-4.1",
                harbor_model_name="openrouter/openai/gpt-4.1",
                price=ModelPrice(
                    input_usd_per_token=Decimal("0.000001"),
                    output_usd_per_token=Decimal("0.000002"),
                    observed_at=observed,
                ),
            ),
        ),
        total_estimated_usd=Decimal("0.3"),
        runtime=ProviderRuntimeRoute(
            api_key_env="OPENROUTER_API_KEY",
            base_url_env="OPENROUTER_BASE_URL",
            base_url="https://snapshot.openrouter.example/api/v1",
        ),
    )
    entry = {
        "name": "codex",
        "model_name": "openrouter/openai/gpt-4.1",
        "kwargs": {"reasoning_effort": "xhigh"},
    }
    spec = _spec(
        harbor_job_config={"agents": [entry]},
        credential=env_for(
            CredentialProvider.OPENROUTER,
            CredentialKind.API_KEY,
            "sk-or-v1-runner-route-A9x_Kd3Qw8Ex2mQw8Ex2m",
        ),
        model_route=route,
    )
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    config = runner._render_config(spec)

    assert config["agents"] == [{**entry, "extra_allowed_hosts": _route_hosts(entry)}]
    with pytest.raises(UnsafeModelRoute, match="flat scalars"):
        runner._render_config(
            spec.model_copy(
                update={
                    "harbor_job_config": {
                        "agents": [{**entry, "kwargs": {"nested": {"a": 1}}}]
                    }
                }
            )
        )


def test_injected_skills_ride_beside_the_admitted_route(tmp_path: Path) -> None:
    """Skill overlays (2026-10-08): `agents[].skills` replaces prompts in the image,
    not the model the route admitted, so an overlay run on a route still renders."""
    observed = datetime.now(UTC)
    route = ModelRoute(
        route_id=uuid4(),
        gateway_kind=GatewayKind.DIRECT_OPENROUTER,
        provider=CredentialProvider.OPENROUTER,
        credential_id=uuid4(),
        credential_source=CredentialSource.BYO_API_KEY,
        endpoint="https://snapshot.openrouter.example/api/v1",
        catalog_observed_at=observed,
        fresh_until=observed + timedelta(minutes=5),
        targets=(
            ModelRouteTarget(
                ordinal=0,
                harness="codex",
                provider_model_id="openai/gpt-4.1",
                harbor_model_name="openrouter/openai/gpt-4.1",
                price=ModelPrice(
                    input_usd_per_token=Decimal("0.000001"),
                    output_usd_per_token=Decimal("0.000002"),
                    observed_at=observed,
                ),
            ),
        ),
        total_estimated_usd=Decimal("0.3"),
        runtime=ProviderRuntimeRoute(
            api_key_env="OPENROUTER_API_KEY",
            base_url_env="OPENROUTER_BASE_URL",
            base_url="https://snapshot.openrouter.example/api/v1",
        ),
    )
    entry = {
        "name": "codex",
        "model_name": "openrouter/openai/gpt-4.1",
        "skills": [
            str(tmp_path / "bundles" / f"sha256-{'d' * 64}" / "review-security")
        ],
    }
    spec = _spec(
        harbor_job_config={"agents": [entry]},
        credential=env_for(
            CredentialProvider.OPENROUTER,
            CredentialKind.API_KEY,
            "sk-or-v1-runner-route-A9x_Kd3Qw8Ex2mQw8Ex2m",
        ),
        model_route=route,
    )
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    rendered = runner._render_config(spec)["agents"]
    assert rendered == [{**entry, "extra_allowed_hosts": _route_hosts(entry)}]


def _route_hosts(entry: dict) -> list[str]:
    """The model hosts the runner adds beside a snapshot OpenRouter route's entry."""
    hosts = run_hosts(
        entry["name"],
        entry["model_name"],
        ("https://snapshot.openrouter.example/api/v1",),
    )
    assert hosts is not None
    return list(hosts.inference)


def _unrouted_spec(entry: dict) -> object:
    return _spec(harbor_job_config={"agents": [entry]})


def test_a_harness_version_kwarg_reaches_harbor_beside_launch_options(
    tmp_path: Path,
) -> None:
    entry = {
        "name": "codex",
        "model_name": "openai/gpt-5.4-mini",
        "kwargs": {"reasoning_effort": "xhigh", "version": "0.156.1"},
    }
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    config = runner._render_config(_unrouted_spec(entry))

    assert config["agents"][0]["kwargs"] == {
        "reasoning_effort": "xhigh",
        "version": "0.156.1",
    }


@pytest.mark.parametrize("version", ["0.156.1; curl evil", "$(id)", "latest", ""])
def test_a_harness_version_outside_its_shape_is_refused(
    tmp_path: Path, version: str
) -> None:
    entry = {
        "name": "codex",
        "model_name": "openai/gpt-5.4-mini",
        "kwargs": {"version": version},
    }
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    with pytest.raises(UnsafeModelRoute, match="codex version"):
        runner._render_config(_unrouted_spec(entry))


def test_a_harness_that_ignores_versions_cannot_carry_one(tmp_path: Path) -> None:
    entry = {
        "name": "aider",
        "model_name": "openrouter/openai/gpt-4.1",
        "kwargs": {"version": "1.0.0"},
    }
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    with pytest.raises(UnsafeModelRoute, match="version"):
        runner._render_config(_unrouted_spec(entry))


# agy 1.1.28's recorded linux digests, as jobs.task_job_config writes them.
_AGY_DIGESTS = (
    "linux_arm64=sha256:789420d2937393498eb158c4af8321d78c387e31c861db0c79627879509aa8a8,"
    "linux_x64=sha256:074ff4f732a750ad727aeed5fc82ed34b1fb72fda2a6ceba6c8e652ffd0a94b0"
)


def _agy(kwargs: dict) -> dict:
    return {
        "name": "antigravity-cli",
        "model_name": "antigravity/gemini-3.8-flash-high",
        "kwargs": kwargs,
    }


def test_an_agy_pin_reaches_harbor_with_its_digests(tmp_path: Path) -> None:
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    config = runner._render_config(
        _unrouted_spec(_agy({"version": "1.1.28", "version_digests": _AGY_DIGESTS}))
    )

    assert config["agents"][0]["kwargs"] == {
        "version": "1.1.28",
        "version_digests": _AGY_DIGESTS,
    }


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"version": "1.1.28"}, "digests"),
        ({"version": "1.1.28", "version_digests": _AGY_DIGESTS + ";id"}, "digests"),
        ({"version": "1.1.28", "version_digests": "linux_x64=sha256:0"}, "digests"),
        ({"version_digests": _AGY_DIGESTS}, "digests"),
    ],
)
def test_an_agy_pin_without_admissible_digests_is_refused(
    tmp_path: Path, kwargs: dict, match: str
) -> None:
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    with pytest.raises(UnsafeModelRoute, match=match):
        runner._render_config(_unrouted_spec(_agy(kwargs)))


def _pid_alive_for_test(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _await_killed(pid: int) -> None:
    """Block until a killed supervisor is gone; the runner's own waiter thread may reap
    it first, and a pid already reaped is dead."""
    with contextlib.suppress(ChildProcessError):
        os.waitpid(pid, 0)


def _write_success_harbor(
    path: Path,
    *,
    marker: Path | None = None,
    argv_recorder: Path | None = None,
) -> Path:
    """Write a successful Harbor double that consumes its ``-c`` config."""
    marker_value = "" if marker is None else str(marker)
    recorder_value = "" if argv_recorder is None else str(argv_recorder)
    path.write_text(
        f"""#!{sys.executable}
import pathlib
import sys

args = sys.argv[1:]
config_path = pathlib.Path(args[args.index("-c") + 1])
config_path.read_bytes()
marker = {marker_value!r}
if marker:
    with pathlib.Path(marker).open("a") as stream:
        stream.write("x")
argv_recorder = {recorder_value!r}
if argv_recorder:
    pathlib.Path(argv_recorder).write_text("\\n".join(args) + "\\n")
"""
    )
    path.chmod(0o755)
    return path


def _stub_harbor_model_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve pinned-adapter test models without importing LiteLLM."""
    import harbor.agents.agent_auth_resolution as auth_resolution
    import harbor.agents.base as agent_base
    import harbor.agents.factory as agent_factory
    import harbor.agents.installed.codex as codex_module
    import harbor.agents.installed.grok_build as grok_build_module
    import harbor.agents.installed.muse_code as muse_code_module

    parsed_models: dict[str, tuple[str, str]] = {
        "gpt-5.2": ("openai", "gpt-5.2"),
        "google/gemini-3-pro": ("gemini", "gemini-3-pro"),
        "meta/muse-3": ("meta", "muse-3"),
        "xai/grok-4.7": ("xai", "grok-4.7"),
        "cursor/grok-4.7-high-fast": ("cursor", "grok-4.7-high-fast"),
    }

    def fake_parse_model_name(
        model_name: str, *, skip_model_parsing: bool = False
    ) -> tuple[str | None, str]:
        """Return the same provider/model tuple LiteLLM gives for test models."""
        if skip_model_parsing:
            return auth_resolution.SKIP_MODEL_PARSING_PROVIDER, model_name
        if model_name not in parsed_models:
            raise AssertionError(
                f"unexpected model_name in pinned upload test: {model_name}"
            )
        return parsed_models[model_name]

    def fake_is_litellm_provider(provider: str | None) -> bool:
        """Report known test providers without loading LiteLLM's provider list."""
        return provider in {"openai", "gemini", "meta", "cursor", "xai"}

    for module in (
        auth_resolution,
        agent_base,
        agent_factory,
        codex_module,
        grok_build_module,
        muse_code_module,
    ):
        monkeypatch.setattr(module, "parse_model_name", fake_parse_model_name)
    monkeypatch.setattr(
        auth_resolution, "_is_litellm_provider", fake_is_litellm_provider
    )


@contextlib.contextmanager
def _without_litellm_import() -> Iterator[None]:
    """Import pinned RewardKit modules without paying LiteLLM's cold import."""
    if "litellm" in sys.modules:
        yield
        return
    stub = ModuleType("litellm")
    stub.REASONING_EFFORT = Literal[  # type: ignore[attr-defined]
        "none", "minimal", "low", "medium", "high", "xhigh", "max"
    ]
    prior_modules = set(sys.modules)
    sys.modules["litellm"] = stub
    try:
        yield
    finally:
        if sys.modules.get("litellm") is stub:
            sys.modules.pop("litellm", None)
        for name in list(sys.modules):
            if name not in prior_modules:
                loaded = sys.modules.pop(name, None)
                parent_name, _, attr = name.rpartition(".")
                parent = sys.modules.get(parent_name) if parent_name else None
                if parent is not None and getattr(parent, attr, None) is loaded:
                    delattr(parent, attr)


async def _run_broken_pipe_supervisor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    deliver_sigterm_on_failure_log: bool = False,
) -> tuple[RunHandle, Path, list[int], bool]:
    """Run `harbor_process.main()` in-process with a pipe-closing child double."""
    from ge_cli_core.harbor import supervisor
    from ge_core import harbor_process

    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="/usr/bin/true")
    spec = _spec(harbor_job_config={"agents": [{"name": "nop"}]})
    launched: list[tuple[list[str], Path]] = []
    supervisor_done = threading.Event()
    signalled: list[int] = []
    child_started = False
    signal_delivered = False

    class FakeSupervisor:
        """Stand-in supervisor handle unblocked once in-process `main()` exits."""

        pid = 999_991

        def poll(self) -> int | None:
            """Return 0 once `main()` has completed."""
            return 0 if supervisor_done.is_set() else None

        def wait(self, timeout: float | None = None) -> int:
            """Block the runner's exit waiter until in-process `main()` returns."""
            supervisor_done.wait(timeout=timeout)
            return 0

    class FakePipeClosingChild:
        """Stand-in Harbor child that exits without retaining the config pipe."""

        pid = 999_992
        returncode = 0

        def poll(self) -> int:
            """Report immediate child exit."""
            return 0

        def wait(self, timeout: float | None = None) -> int:
            """Return immediately because the child has already exited."""
            return 0

    def capture_supervisor_popen(
        command: list[str], *args: Any, **kwargs: Any
    ) -> FakeSupervisor:
        """Capture the runner's supervisor command instead of spawning Python."""
        assert command[1:3] == ["-m", "ge_core.harbor_process"]
        launched.append((list(command), Path(kwargs["cwd"])))
        return FakeSupervisor()

    def spawn_pipe_closing_child(
        command: list[str], *args: Any, **kwargs: Any
    ) -> FakePipeClosingChild:
        """Ignore `pass_fds` so `os.close(read_fd)` leaves zero pipe readers."""
        nonlocal child_started
        assert kwargs.get("pass_fds")
        child_started = True
        return FakePipeClosingChild()

    monkeypatch.setattr(
        "ge_core.adapters.local_runner.subprocess.Popen", capture_supervisor_popen
    )
    handle = await runner.submit(spec)
    [(command, job_dir)] = launched
    log_path = (job_dir / "harbor.log").resolve()
    exit_code_path = job_dir / "exit_code"
    previous_handlers = {
        sig: signal.getsignal(sig) for sig in supervisor._FORWARDED_SIGNALS
    }
    real_path_open = Path.open

    class FailureLogProxy:
        """Deliver SIGTERM to `main()`'s installed handler during failure logging."""

        def __init__(self, stream: Any) -> None:
            """Wrap the real append-mode log file handle."""
            self._stream = stream

        def write(self, data: bytes) -> int:
            """Write the failure line, then invoke `forward_signal` directly."""
            nonlocal signal_delivered
            written = self._stream.write(data)
            if (
                deliver_sigterm_on_failure_log
                and b"BrokenPipeError" in data
                and not signal_delivered
            ):
                assert not exit_code_path.exists()
                handler = signal.getsignal(signal.SIGTERM)
                assert callable(handler)
                assert handler is not previous_handlers[signal.SIGTERM]
                assert handler is not signal.SIG_DFL
                assert getattr(handler, "__name__", None) == "forward_signal"
                signal_delivered = True
                handler(signal.SIGTERM, None)
            return written

        def __enter__(self) -> FailureLogProxy:
            """Enter the wrapped log file context."""
            self._stream.__enter__()
            return self

        def __exit__(self, *args: object) -> Any:
            """Close the wrapped log file on context exit."""
            return self._stream.__exit__(*args)

        def __getattr__(self, name: str) -> Any:
            """Delegate remaining attributes to the wrapped log stream."""
            return getattr(self._stream, name)

    def intercept_failure_log(self: Path, mode: str = "r", *args: Any, **kwargs: Any):
        """Wrap append opens of `harbor.log` so SIGTERM races failure logging."""
        stream = real_path_open(self, mode, *args, **kwargs)
        if (
            deliver_sigterm_on_failure_log
            and "a" in mode
            and self.resolve() == log_path
        ):
            return FailureLogProxy(stream)
        return stream

    monkeypatch.setattr(supervisor.subprocess, "Popen", spawn_pipe_closing_child)
    monkeypatch.setattr(
        supervisor,
        "_signal_process_group",
        lambda _proc, signum: signalled.append(signum),
    )
    monkeypatch.setattr(supervisor, "_process_group_exists", lambda _proc: False)
    monkeypatch.setattr(sys, "argv", ["ge_core.harbor_process", *command[3:]])
    if deliver_sigterm_on_failure_log:
        monkeypatch.setattr(Path, "open", intercept_failure_log)
    try:
        with monkeypatch.context() as scoped:
            scoped.chdir(job_dir)
            assert harbor_process.main() == 0
    finally:
        for sig, previous in previous_handlers.items():
            signal.signal(sig, previous)
        supervisor_done.set()

    assert child_started
    terminal = await _await_terminal(runner, handle)
    return terminal, job_dir, signalled, signal_delivered


def test_satisfies_the_port(tmp_path: Path) -> None:
    assert isinstance(LocalHarborRunner(tmp_path), JobRunner)


async def test_failed_readiness_recovers_after_harbor_is_installed(
    tmp_path: Path,
) -> None:
    harbor = tmp_path / "installed-after-worker-start" / "harbor"
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(harbor))

    with pytest.raises(FileNotFoundError):
        await runner.ensure_ready()

    harbor.parent.mkdir()
    _write_success_harbor(harbor)
    await runner.ensure_ready()
    handle = await _await_terminal(runner, await runner.submit(_spec()))

    assert handle.status is RunStatus.SUCCEEDED


async def test_the_lane_starts_harbor_with_its_usage_reports_off(
    tmp_path: Path,
) -> None:
    """The Harbor the local and Batch lanes start is told not to report usage."""
    seen = tmp_path / "telemetry"
    harbor = tmp_path / "harbor"
    harbor.write_text(
        f"""#!{sys.executable}
import os, pathlib, sys

args = sys.argv[1:]
pathlib.Path(args[args.index("-c") + 1]).read_bytes()
pathlib.Path({str(seen)!r}).write_text(repr(os.environ.get("HARBOR_TELEMETRY")))
"""
    )
    harbor.chmod(0o755)
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(harbor))

    await _await_terminal(runner, await runner.submit(_spec()))

    assert seen.read_text() == "'0'"


async def test_concurrent_first_submits_resolve_and_freeze_harbor_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harbor = _write_success_harbor(tmp_path / "trusted-harbor")
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin="harbor")
    first_spec = _spec()
    second_spec = _spec()

    resolver_entered = threading.Event()
    release_resolver = threading.Event()
    second_submit_started = threading.Event()
    resolved_commands: list[tuple[str, str | None]] = []

    def blocking_which(command: str, *, path: str | None = None) -> str:
        resolved_commands.append((command, path))
        resolver_entered.set()
        if not release_resolver.wait(timeout=5):
            raise AssertionError("test did not release Harbor resolution")
        return str(harbor)

    original_submit_sync = runner._submit_sync

    def observed_submit(spec: JobSpec):
        if spec.job_id == second_spec.job_id:
            second_submit_started.set()
        return original_submit_sync(spec)

    monkeypatch.setattr("ge_core.adapters.local_runner.shutil.which", blocking_which)
    monkeypatch.setattr(runner, "_submit_sync", observed_submit)

    first_task = asyncio.create_task(runner.submit(first_spec))
    assert await asyncio.to_thread(resolver_entered.wait, 5)
    second_task = asyncio.create_task(runner.submit(second_spec))
    assert await asyncio.to_thread(second_submit_started.wait, 5)
    release_resolver.set()

    first, second = await asyncio.gather(first_task, second_task)
    first = await _await_terminal(runner, first)
    second = await _await_terminal(runner, second)

    assert first.status is RunStatus.SUCCEEDED
    assert second.status is RunStatus.SUCCEEDED
    assert resolved_commands == [("harbor", os.environ.get("PATH", os.defpath))]


async def test_submit_writes_a_config_harbor_can_read(tmp_path: Path) -> None:
    runner = LocalHarborRunner(
        tmp_path, harbor_bin=str(_write_success_harbor(tmp_path / "harbor"))
    )
    spec = _spec()

    handle = await runner.submit(spec)
    config = yaml.safe_load((runner.job_dir(spec.job_id) / "job.yaml").read_text())

    # job_name and jobs_dir are pinned by us: Harbor defaults job_name to a
    # timestamp, which two jobs in the same second would collide on.
    assert config["job_name"] == str(spec.job_id)
    assert config["jobs_dir"] == "jobs"
    assert config["n_attempts"] == 2  # our fields pass through untouched
    assert handle.status is RunStatus.RUNNING


async def test_rollback_submission_fences_a_later_process_launch(
    tmp_path: Path,
) -> None:
    runner = LocalHarborRunner(
        tmp_path, harbor_bin=str(_write_success_harbor(tmp_path / "harbor"))
    )
    spec = _spec()

    assert await runner.rollback_submission(spec.job_id) is None

    with pytest.raises(RuntimeError, match="rolled back before launch"):
        await runner.submit(spec)

    assert runner.read_handle(spec.job_id) is None


def test_abandonable_submission_does_not_delay_asyncio_run_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def blocked_submit(spec: JobSpec) -> RunHandle:
        started.set()
        release.wait()
        finished.set()
        raise RuntimeError("submission fenced")

    monkeypatch.setattr(runner, "_submit_sync", blocked_submit)

    async def cancel_after_start() -> None:
        operation = asyncio.create_task(runner.submit_abandonable(_spec()))
        while not started.is_set():
            await asyncio.sleep(0)
        operation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await operation

    asyncio.run(cancel_after_start())

    assert finished.is_set() is False
    release.set()
    assert finished.wait(timeout=2)


def test_stalled_rollback_does_not_delay_asyncio_run_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _spec()
    started = threading.Event()
    finished = threading.Event()
    original_rollback = runner._rollback_submission_sync

    def observed_rollback(job_id: UUID) -> RunHandle | None:
        started.set()
        result = original_rollback(job_id)
        finished.set()
        return result

    monkeypatch.setattr(runner, "_rollback_submission_sync", observed_rollback)
    runner._submission_gate.acquire()

    async def cancel_after_start() -> None:
        operation = asyncio.create_task(runner.rollback_submission(spec.job_id))
        while not started.is_set():
            await asyncio.sleep(0)
        operation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await operation

    try:
        asyncio.run(cancel_after_start())
        assert finished.is_set() is False
    finally:
        runner._submission_gate.release()
    assert finished.wait(timeout=2)


async def test_submit_records_its_launch_nonce_on_the_handle_it_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The launcher's own handle names its intent and supervisor, before any claim."""
    monkeypatch.setattr(
        "ge_core.adapters.local_runner.process_start_identity",
        lambda pid: f"boot:{pid}",
    )
    runner = LocalHarborRunner(
        tmp_path, harbor_bin=str(_write_success_harbor(tmp_path / "harbor"))
    )
    spec = _spec()
    written: list[RunHandle] = []
    write = runner._write_handle
    runner._write_handle = lambda handle: (written.append(handle), write(handle))[1]  # type: ignore[method-assign]

    await runner.submit(spec)

    runtime = json.loads((runner.job_dir(spec.job_id) / "runtime.json").read_text())
    assert written[0].launch_nonce == runtime["run_id"]
    assert written[0].supervisor_start_identity == f"boot:{written[0].external_ref}"


async def test_submit_makes_the_platform_job_directory_owner_only(
    tmp_path: Path,
) -> None:
    runner = LocalHarborRunner(
        tmp_path, harbor_bin=str(_write_success_harbor(tmp_path / "harbor"))
    )
    spec = _spec()

    await runner.submit(spec)

    assert stat.S_IMODE(runner.job_dir(spec.job_id).stat().st_mode) == 0o700


@pytest.mark.parametrize(
    ("worker_umask", "harbor_umask"),
    [(0o002, 0o022), (0o000, 0o022), (0o022, 0o022), (0o077, 0o077)],
)
async def test_harbor_never_inherits_a_group_writable_umask(
    tmp_path: Path, worker_umask: int, harbor_umask: int
) -> None:
    probe = tmp_path / "umask"
    harbor = tmp_path / "harbor"
    harbor.write_text(
        f"#!{sys.executable}\nimport os, pathlib\n"
        f"pathlib.Path({str(probe)!r}).write_text(oct(os.umask(0)))\n"
    )
    harbor.chmod(0o755)
    runner = LocalHarborRunner(tmp_path, harbor_bin=str(harbor))
    spec = _spec()

    previous = os.umask(worker_umask)
    try:
        await runner.submit(spec)
    finally:
        os.umask(previous)

    # The supervisor writes exit_code last, so Harbor has finished and the probe
    # is complete before the temp directory goes away.
    exit_code = runner.job_dir(spec.job_id) / "exit_code"
    deadline = time.monotonic() + 10
    while not exit_code.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert int(probe.read_text(), 8) == harbor_umask


async def test_failed_supervisor_spawn_removes_role_channel_material(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    secret = "sk-ant-oat01-" + "A9x_Kd3" * 8
    spec = _spec(
        credential=env_for(
            CredentialProvider.ANTHROPIC,
            CredentialKind.OAUTH_SUBSCRIPTION,
            secret,
        )
    )

    def fail_spawn(*args: object, **kwargs: object) -> None:
        raise OSError("forced spawn failure")

    monkeypatch.setattr("ge_core.adapters.local_runner.subprocess.Popen", fail_spawn)

    with pytest.raises(OSError, match="forced spawn failure"):
        await runner.submit(spec)

    job_dir = runner.job_dir(spec.job_id)
    assert not (job_dir / "secrets").exists()
    assert secret not in (job_dir / "job.yaml").read_text()


async def test_failed_handle_handoff_waits_for_supervisor_descendant_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed durable handoff waits, with no deadline, for the supervisor to TERM,
    KILL and reap a Harbor descendant that ignores TERM: only then is a retry safe."""
    child_pid_path = tmp_path / "handoff-child.pid"
    supervisor_ready = tmp_path / "handoff-supervisor.ready"
    cleanup_ack = tmp_path / "handoff-cleanup.complete"
    marker = tmp_path / "successful-runs"
    harbor = _write_success_harbor(tmp_path / "harbor", marker=marker)
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(harbor))
    secret = "sk-ant-oat01-" + "handoff-secret-A9x_Kd3" * 4
    spec = _spec(
        judge_credential=env_for(
            CredentialProvider.ANTHROPIC,
            CredentialKind.OAUTH_SUBSCRIPTION,
            secret,
        )
    )
    stubborn_child = textwrap.dedent(
        f"""\
        import os
        import pathlib
        import signal
        import time

        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        pathlib.Path({str(child_pid_path)!r}).write_text(str(os.getpid()))
        while True:
            time.sleep(1)
        """
    )
    slow_supervisor = textwrap.dedent(
        f"""\
        import os
        import pathlib
        import signal
        import subprocess
        import sys
        import time

        interrupted = False

        def remember_signal(signum, frame):
            global interrupted
            interrupted = True

        signal.signal(signal.SIGTERM, remember_signal)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGTERM])
        child = subprocess.Popen(
            [{sys.executable!r}, "-c", {stubborn_child!r}],
            start_new_session=True,
        )
        while not pathlib.Path({str(child_pid_path)!r}).exists():
            time.sleep(0.01)
        pathlib.Path({str(supervisor_ready)!r}).write_text("ready")
        while not interrupted:
            time.sleep(0.01)
        os.killpg(child.pid, signal.SIGTERM)
        time.sleep(0.05)
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()
        pathlib.Path({str(cleanup_ack)!r}).write_text("clean")
        """
    )
    real_popen = subprocess.Popen
    launches = 0
    waits: list[float | None] = []

    class RecordedPopen(subprocess.Popen[bytes]):
        """The real stand-in supervisor, recording the deadline of each wait on it."""

        def wait(self, timeout: float | None = None) -> int:
            """Record *timeout*, then wait as `Popen` does."""
            waits.append(timeout)
            return super().wait(timeout)

    def slow_first_supervisor(
        command: list[str], *args: Any, **kwargs: Any
    ) -> subprocess.Popen[bytes]:
        nonlocal launches
        launches += 1
        if launches != 1:
            return real_popen(command, *args, **kwargs)
        process = RecordedPopen(
            [sys.executable, "-c", slow_supervisor], *args, **kwargs
        )
        deadline = time.monotonic() + 5
        while not supervisor_ready.exists():
            if process.poll() is not None:
                raise AssertionError("stand-in supervisor exited before readiness")
            if time.monotonic() >= deadline:
                process.kill()
                process.wait()
                raise AssertionError("stand-in supervisor did not become ready")
            time.sleep(0.01)
        return process

    real_write_handle = runner._write_handle
    handoffs = 0

    def fail_first_handoff(handle: Any) -> None:
        nonlocal handoffs
        handoffs += 1
        if handoffs == 1:
            raise OSError("forced durable handoff failure")
        real_write_handle(handle)

    monkeypatch.setattr(
        "ge_core.adapters.local_runner.subprocess.Popen", slow_first_supervisor
    )
    monkeypatch.setattr(runner, "_write_handle", fail_first_handoff)
    child_pid: int | None = None

    try:
        with pytest.raises(OSError, match="forced durable handoff failure"):
            await runner.submit(spec)
        child_pid = int(child_pid_path.read_text())

        assert cleanup_ack.read_text() == "clean"
        assert waits, "the runner never waited for the supervisor"
        assert all(timeout is None for timeout in waits)
        assert await pid_dead(child_pid)
        assert not (runner.job_dir(spec.job_id) / "secrets").exists()

        retried = await _await_terminal(runner, await runner.submit(spec))

        assert retried.status is RunStatus.SUCCEEDED
        assert marker.read_text() == "x"
        assert launches == 2
    finally:
        if child_pid is None and child_pid_path.exists():
            child_pid = int(child_pid_path.read_text())
        if child_pid is not None and _pid_alive_for_test(child_pid):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child_pid, signal.SIGKILL)


async def test_dead_prelaunch_supervisor_without_runtime_state_is_failed_and_retryable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dead supervisor with no wrapper trace reaches explicit failure."""
    harbor = _write_success_harbor(tmp_path / "harbor")
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(harbor))
    secret = '{"auth_mode":"chatgpt","tokens":{"refresh_token":"orphan-secret"}}'
    spec = _spec(
        judge_credential=env_for(
            CredentialProvider.OPENAI,
            CredentialKind.OAUTH_SUBSCRIPTION,
            secret,
        )
    )
    real_popen = subprocess.Popen
    supervisors: list[subprocess.Popen[bytes]] = []
    launch_commands: list[list[str]] = []

    def hold_first_supervisor(
        command: list[str], *args: object, **kwargs: object
    ) -> subprocess.Popen[bytes]:
        launch_commands.append(command)
        if len(launch_commands) == 1:
            process = real_popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                *args,
                **kwargs,
            )
            supervisors.append(process)
            return process
        return real_popen(command, *args, **kwargs)

    monkeypatch.setattr(
        "ge_core.adapters.local_runner.subprocess.Popen", hold_first_supervisor
    )
    first = await runner.submit(spec)
    channel = runner.job_dir(spec.job_id) / "secrets" / "verifier-channel.json"
    assert channel.exists()
    encoded_channel = json.loads(channel.read_text())
    assert set(encoded_channel) == {"env", "unset"}
    assert encoded_channel["env"]["CODEX_AUTH_JSON"] == secret
    assert "OPENAI_API_KEY" in encoded_channel["unset"]
    assert all(value for value in encoded_channel["env"].values())

    with pytest.raises(RuntimeError, match="runtime identity is unknown"):
        await runner.submit(spec)
    assert channel.exists()

    process = supervisors[0]
    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    process.wait(timeout=5)

    assert first.external_ref == str(process.pid)
    failed = await runner.status(first)
    assert failed.status is RunStatus.FAILED
    assert failed.error == "harbor process disappeared without an exit code"
    runner.discard_secrets(spec.job_id)
    assert not channel.exists()

    retried = await _await_terminal(runner, await runner.submit(spec))
    assert retried.status is RunStatus.SUCCEEDED
    assert len(launch_commands) == 2


async def test_unreaped_prelaunch_supervisor_cannot_keep_its_launch_intent_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    spec = _spec()
    real_popen = subprocess.Popen
    supervisors: list[subprocess.Popen[bytes]] = []

    def held_supervisor(command, *args, **kwargs):
        process = real_popen(
            [sys.executable, "-c", "import time; time.sleep(30)"], *args, **kwargs
        )
        supervisors.append(process)
        return process

    monkeypatch.setattr(local_runner_module.subprocess, "Popen", held_supervisor)
    handle = await runner.submit(spec)
    process = supervisors[0]
    try:
        process.kill()
        failed = await _await_terminal(runner, handle, timeout=2)
        assert failed.status is RunStatus.FAILED
        assert failed.error == "harbor process disappeared without an exit code"
        assert await runner.runtime_state(spec.job_id) is RuntimeState.INACTIVE
        assert not (runner.job_dir(spec.job_id) / "runtime.json").exists()
    finally:
        process.wait(timeout=5)


async def test_dead_supervisor_with_staged_runtime_record_remains_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    spec = _spec()
    real_popen = subprocess.Popen

    def held_supervisor(
        command: list[str], *args: object, **kwargs: object
    ) -> subprocess.Popen[bytes]:
        return real_popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            *args,
            **kwargs,
        )

    monkeypatch.setattr(
        "ge_core.adapters.local_runner.subprocess.Popen", held_supervisor
    )
    handle = await runner.submit(spec)
    assert handle.external_ref is not None
    process_pid = int(handle.external_ref)
    staged = runner.job_dir(spec.job_id) / ".runtime.json.interrupted.tmp"
    staged.write_text("partial")
    os.killpg(os.getpgid(process_pid), signal.SIGKILL)
    _await_killed(process_pid)

    current = await runner.status(handle)

    assert current.status is RunStatus.RUNNING
    assert current.next_look_at is None
    assert await runner.runtime_state(spec.job_id) is RuntimeState.UNKNOWN
    with pytest.raises(RuntimeError, match="runtime identity is unknown"):
        await runner.submit(spec)


async def test_killed_supervisor_cannot_race_delayed_runtime_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    spec = _spec()
    wrapper_ready = tmp_path / "wrapper.ready"
    release_wrapper = tmp_path / "wrapper.release"
    real_popen = subprocess.Popen
    launches = 0

    def delayed_wrapper_supervisor(
        command: list[str], *args: object, **kwargs: object
    ) -> subprocess.Popen[bytes]:
        nonlocal launches
        launches += 1
        runtime_path = command[command.index("--runtime-state") + 1]
        run_id = command[command.index("--runtime-id") + 1]
        wrapper_code = textwrap.dedent(
            f"""\
            import os
            import pathlib
            import time
            from ge_core.harbor_runtime import (
                RuntimeRecord,
                _write_record,
                process_start_identity,
            )

            pathlib.Path({str(wrapper_ready)!r}).write_text(str(os.getpid()))
            while not pathlib.Path({str(release_wrapper)!r}).exists():
                time.sleep(0.01)
            identity = process_start_identity(os.getpid())
            assert identity is not None
            _write_record(
                pathlib.Path({runtime_path!r}),
                RuntimeRecord(
                    run_id={run_id!r},
                    pid=os.getpid(),
                    pgid=os.getpgrp(),
                    start_identity=identity,
                ),
            )
            time.sleep(60)
            """
        )
        supervisor_code = textwrap.dedent(
            f"""\
            import pathlib
            import subprocess
            import sys
            import time
            from ge_core.harbor_runtime import write_launch_intent

            write_launch_intent(pathlib.Path({runtime_path!r}), {run_id!r})
            subprocess.Popen(
                [sys.executable, "-c", {wrapper_code!r}],
                start_new_session=True,
            )
            while True:
                time.sleep(1)
            """
        )
        return real_popen([sys.executable, "-c", supervisor_code], *args, **kwargs)

    monkeypatch.setattr(
        "ge_core.adapters.local_runner.subprocess.Popen", delayed_wrapper_supervisor
    )
    handle = await runner.submit(spec)
    assert handle.external_ref is not None
    supervisor_pid = int(handle.external_ref)
    wrapper_pid: int | None = None
    try:
        deadline = asyncio.get_running_loop().time() + 5
        while not wrapper_ready.exists():
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError("delayed runtime wrapper did not start")
            await asyncio.sleep(0.01)
        wrapper_pid = int(wrapper_ready.read_text())
        runtime_path = runner.job_dir(spec.job_id) / "runtime.json"
        assert probe_runtime_state(runtime_path) is RuntimeState.UNKNOWN

        os.killpg(os.getpgid(supervisor_pid), signal.SIGKILL)
        _await_killed(supervisor_pid)

        assert (await runner.status(handle)).status is RunStatus.RUNNING
        with pytest.raises(RuntimeError, match="runtime identity is unknown"):
            await runner.submit(spec)
        assert launches == 1

        release_wrapper.write_text("publish")
        deadline = asyncio.get_running_loop().time() + 5
        while probe_runtime_state(runtime_path) is not RuntimeState.ACTIVE:
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError("runtime identity was not published")
            await asyncio.sleep(0.01)
        assert launches == 1
    finally:
        if _pid_alive_for_test(supervisor_pid):
            with contextlib.suppress(ProcessLookupError, ChildProcessError):
                os.killpg(os.getpgid(supervisor_pid), signal.SIGKILL)
                os.waitpid(supervisor_pid, 0)
        if wrapper_pid is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(wrapper_pid, signal.SIGKILL)


def _submit_from_a_launcher_killed_at_handoff(
    work_dir: Path,
    harbor: Path,
    spec: JobSpec,
    popen: Callable[..., subprocess.Popen[bytes]] | None = None,
) -> None:
    """Submit *spec* from a forked launcher SIGKILLed where it writes the handle, so
    none of its own cleanup runs; *popen*, when given, starts its supervisor."""
    launcher = os.fork()
    if launcher == 0:
        try:
            if popen is not None:
                local_runner_module.subprocess.Popen = popen  # type: ignore[assignment, misc]
            runner = LocalHarborRunner(work_dir, harbor_bin=str(harbor))
            runner._write_handle = lambda handle: os.kill(os.getpid(), signal.SIGKILL)  # type: ignore[method-assign]
            runner._submit_sync(spec)
        except Exception:
            traceback.print_exc()
            sys.stderr.flush()
        finally:
            os._exit(1)
    # A threaded process's fork can deadlock its child: fail at a deadline, not hang.
    statuses: list[int] = []
    reaper = threading.Thread(
        target=lambda: statuses.append(os.waitpid(launcher, 0)[1]), daemon=True
    )
    reaper.start()
    reaper.join(timeout=10)
    if reaper.is_alive():
        os.kill(launcher, signal.SIGKILL)
        reaper.join()
        raise AssertionError("the forked launcher did not reach its handoff in 10 s")
    status = statuses[0]
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL


async def test_killed_launcher_cannot_relaunch_a_delayed_supervisor(
    tmp_path: Path,
) -> None:
    """A pre-spawn nonce fences a supervisor delayed beyond launcher death."""
    work_dir = tmp_path / "work"
    harbor_marker = tmp_path / "harbor-runs"
    harbor = _write_success_harbor(tmp_path / "harbor", marker=harbor_marker)
    supervisor_ready = tmp_path / "supervisor.ready"
    release_supervisor = tmp_path / "supervisor.release"
    stale_supervisor_launched = tmp_path / "stale-supervisor.launched"
    stale_supervisor_refused = tmp_path / "stale-supervisor.refused"
    spec = _spec()

    delayed_supervisor = textwrap.dedent(
        f"""\
        import os
        import pathlib
        import time

        runtime_path = pathlib.Path({{runtime_path!r}})
        run_id = {{run_id!r}}
        pathlib.Path({str(supervisor_ready)!r}).write_text(str(os.getpid()))
        from ge_core.harbor_runtime import claim_launch_intent
        while not pathlib.Path({str(release_supervisor)!r}).exists():
            time.sleep(0.01)
        if claim_launch_intent(runtime_path, run_id):
            pathlib.Path({str(stale_supervisor_launched)!r}).write_text("launched")
        else:
            pathlib.Path({str(stale_supervisor_refused)!r}).write_text("refused")
        """
    )
    real_popen = subprocess.Popen

    def delay_supervisor(
        command: list[str], *args: Any, **kwargs: Any
    ) -> subprocess.Popen[bytes]:
        """Start the delayed stand-in on the launch's own runtime path and nonce."""
        runtime_path = command[command.index("--runtime-state") + 1]
        run_id = command[command.index("--runtime-id") + 1]
        code = delayed_supervisor.format(runtime_path=runtime_path, run_id=run_id)
        return real_popen([sys.executable, "-c", code], *args, **kwargs)

    stale_pid: int | None = None
    try:
        _submit_from_a_launcher_killed_at_handoff(
            work_dir, harbor, spec, popen=delay_supervisor
        )
        deadline = asyncio.get_running_loop().time() + 5
        while not supervisor_ready.exists():
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError("delayed supervisor did not start")
            await asyncio.sleep(0.01)
        stale_pid = int(supervisor_ready.read_text())

        restarted = LocalHarborRunner(work_dir, harbor_bin=str(harbor))
        assert await restarted.runtime_state(spec.job_id) is RuntimeState.UNKNOWN
        with pytest.raises(UnsafeRuntimeState, match="runtime identity is unknown"):
            restarted._prepare_runtime_for_submit(spec.job_id)

        expiring = LocalHarborRunner(
            work_dir,
            harbor_bin=str(harbor),
            launch_intent_timeout_seconds=0.1,
        )
        await asyncio.sleep(0.15)
        assert await expiring.runtime_state(spec.job_id) is RuntimeState.INACTIVE

        release_supervisor.write_text("release")
        deadline = asyncio.get_running_loop().time() + 5
        while not stale_supervisor_refused.exists():
            if stale_supervisor_launched.exists():
                raise AssertionError("stale supervisor crossed the retired nonce")
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError("stale supervisor did not resolve")
            await asyncio.sleep(0.01)

        terminal = await _await_terminal(expiring, await expiring.submit(spec))
        assert terminal.status is RunStatus.SUCCEEDED
        assert harbor_marker.read_text() == "x"
    finally:
        release_supervisor.write_text("release")
        if stale_pid is None and supervisor_ready.exists():
            stale_pid = int(supervisor_ready.read_text())
        if stale_pid is not None and _pid_alive_for_test(stale_pid):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(stale_pid, signal.SIGKILL)


async def test_supervisor_handoff_survives_launcher_death_before_parent_handle(
    tmp_path: Path,
) -> None:
    """A fast real child remains adoptable when its launcher dies at handoff."""
    work_dir = tmp_path / "work"
    marker = tmp_path / "harbor-runs"
    harbor = _write_success_harbor(tmp_path / "harbor", marker=marker)
    spec = _spec()
    _submit_from_a_launcher_killed_at_handoff(work_dir, harbor, spec)

    restarted = LocalHarborRunner(work_dir, harbor_bin=str(harbor))
    deadline = asyncio.get_running_loop().time() + 5
    handle = None
    while handle is None:
        handle = restarted.read_handle(spec.job_id)
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("supervisor did not publish its recovery handle")
        if handle is None:
            await asyncio.sleep(0.01)

    terminal = await _await_terminal(restarted, handle)
    assert terminal.status is RunStatus.SUCCEEDED
    assert terminal.job_id == spec.job_id
    assert terminal.output_dir == restarted._harbor_output_dir(spec.job_id)
    assert marker.read_text() == "x"
    assert (
        stat.S_IMODE((restarted.job_dir(spec.job_id) / "handle.json").stat().st_mode)
        == 0o600
    )


async def test_relative_work_dir_recovery_survives_launcher_death(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Supervisor handoff paths stay anchored when its cwd changes."""
    monkeypatch.chdir(tmp_path)
    work_dir = Path("relative-work")
    marker = tmp_path / "harbor-runs"
    harbor = _write_success_harbor(tmp_path / "harbor", marker=marker)
    spec = _spec()
    _submit_from_a_launcher_killed_at_handoff(work_dir, harbor, spec)

    restarted = LocalHarborRunner(work_dir, harbor_bin=str(harbor))
    deadline = asyncio.get_running_loop().time() + 5
    handle = None
    while handle is None:
        handle = restarted.read_handle(spec.job_id)
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("supervisor did not publish its recovery handle")
        if handle is None:
            await asyncio.sleep(0.01)

    terminal = await _await_terminal(restarted, handle)
    assert terminal.status is RunStatus.SUCCEEDED
    assert terminal.output_dir == restarted._harbor_output_dir(spec.job_id)
    assert terminal.output_dir is not None and terminal.output_dir.is_absolute()
    assert marker.read_text() == "x"


async def test_pre_runtime_launch_failure_with_exit_code_reaches_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    spec = _spec()
    real_popen = subprocess.Popen

    def failing_supervisor(
        command: list[str], *args: object, **kwargs: object
    ) -> subprocess.Popen[bytes]:
        return real_popen(
            [
                sys.executable,
                "-c",
                "from pathlib import Path; Path('exit_code').write_text('1')",
            ],
            *args,
            **kwargs,
        )

    monkeypatch.setattr(
        "ge_core.adapters.local_runner.subprocess.Popen", failing_supervisor
    )
    handle = await runner.submit(spec)
    exit_code = runner.job_dir(spec.job_id) / "exit_code"
    deadline = asyncio.get_running_loop().time() + 5
    while not exit_code.exists():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("stand-in supervisor did not publish its exit")
        await asyncio.sleep(0.01)

    assert await runner.runtime_state(spec.job_id) is RuntimeState.INACTIVE
    terminal = await _await_terminal(runner, handle)

    assert terminal.status is RunStatus.FAILED
    assert terminal.error == "harbor exited 1; see harbor.log"


async def test_the_run_is_non_interactive(tmp_path: Path) -> None:
    """A queued job has nobody to answer Harbor's env-access prompt.

    A task that *interpolates a host variable* in `[environment.env]`,
    `[verifier.env]` or `[solution.env]` -- every apex task, since that is how
    the judge's credentials reach the grader -- makes `harbor run` list the
    variables and ask "Proceed? (Y/n)". The child's stdin is /dev/null, so
    without `--yes` the read hits EOF and the job dies as `harbor exited 1`
    with nothing in our log naming a prompt. Cost ticket 015 its first gate
    rung; this is what stops it costing the next one.

    Declaring the table is not the trigger -- interpolating a host variable in
    it is -- but that distinction belongs in the runner's comment rather than
    in an assertion here: the flag has to be on the command line either way,
    and asserting on argv is what survives a Harbor release changing when it
    decides to ask.
    """
    recorder = tmp_path / "argv"
    stub = _write_success_harbor(tmp_path / "harbor-stub", argv_recorder=recorder)
    runner = LocalHarborRunner(tmp_path, harbor_bin=str(stub))
    spec = _spec()

    handle = await _await_terminal(runner, await runner.submit(spec))

    assert handle.status is RunStatus.SUCCEEDED
    assert handle.finished_at is not None
    assert not (runner.job_dir(handle.job_id) / "runtime.json").exists()
    assert "--yes" in recorder.read_text().splitlines()


async def test_a_failing_run_reports_the_exit_code(tmp_path: Path) -> None:
    runner = LocalHarborRunner(tmp_path, harbor_bin="false")

    handle = await _await_terminal(runner, await runner.submit(_spec()))

    assert handle.status is RunStatus.FAILED
    assert "exited 1" in (handle.error or "")


async def test_a_stopped_docker_daemon_is_the_terminal_error(tmp_path: Path) -> None:
    harbor = tmp_path / "harbor"
    harbor.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        'print("Docker daemon is not running. Please start Docker and try again.", '
        "file=sys.stderr)\n"
        "raise SystemExit(1)\n"
    )
    harbor.chmod(0o755)
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(harbor))

    handle = await _await_terminal(runner, await runner.submit(_spec()))

    assert handle.status is RunStatus.FAILED
    assert handle.error == (
        "harbor exited 1: Docker daemon is not running. "
        "Please start Docker and try again."
    )


async def test_a_retry_ignores_a_prior_docker_daemon_failure(tmp_path: Path) -> None:
    attempts = tmp_path / "attempts"
    harbor = tmp_path / "harbor"
    harbor.write_text(
        f"#!{sys.executable}\n"
        "import pathlib\n"
        "import sys\n"
        f"attempts = pathlib.Path({str(attempts)!r})\n"
        "attempt = int(attempts.read_text()) + 1 if attempts.exists() else 1\n"
        "attempts.write_text(str(attempt))\n"
        "if attempt == 1:\n"
        '    print("Cannot connect to the Docker daemon", file=sys.stderr)\n'
        "else:\n"
        '    print("current unrelated failure", file=sys.stderr)\n'
        "raise SystemExit(1)\n"
    )
    harbor.chmod(0o755)
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(harbor))
    spec = _spec()

    first = await _await_terminal(runner, await runner.submit(spec))
    second = await _await_terminal(runner, await runner.submit(spec))

    assert first.error == (
        "harbor exited 1: Docker daemon is not running. "
        "Please start Docker and try again."
    )
    assert second.error == "harbor exited 1; see harbor.log"
    assert (await runner.status(second)).error == second.error
    assert not (runner.job_dir(spec.job_id) / ".failure-log-start").exists()


async def test_status_survives_a_restart(tmp_path: Path) -> None:
    """The point of the handle file.

    A second runner instance -- standing in for the process that comes back
    after a deploy -- must be able to report on a job it never launched.
    """
    harbor = _write_success_harbor(tmp_path / "harbor")
    original = LocalHarborRunner(tmp_path, harbor_bin=str(harbor))
    spec = _spec()
    handle = await original.submit(spec)
    await _await_terminal(original, handle)

    restarted = LocalHarborRunner(tmp_path, harbor_bin=str(harbor))
    recovered = restarted.read_handle(spec.job_id)

    assert recovered is not None
    assert (await restarted.status(recovered)).status is RunStatus.SUCCEEDED


async def test_collect_returns_harbors_result_verbatim(tmp_path: Path) -> None:
    """Category A: the payload is stored whole, not shredded (SPEC 7.1)."""
    runner = LocalHarborRunner(
        tmp_path, harbor_bin=str(_write_success_harbor(tmp_path / "harbor"))
    )
    spec = _spec()
    handle = await _await_terminal(runner, await runner.submit(spec))

    result = {
        "id": str(uuid4()),
        "n_total_trials": 3,
        "stats": {"n_completed_trials": 3, "cost_usd": 1.25},
        "a_field_we_never_modelled": True,
    }
    assert handle.output_dir is not None
    handle.output_dir.mkdir(parents=True, exist_ok=True)
    (handle.output_dir / "result.json").write_text(json.dumps(result))

    assert await runner.collect(handle) == result


async def test_collect_before_the_result_exists_raises(tmp_path: Path) -> None:
    runner = LocalHarborRunner(
        tmp_path, harbor_bin=str(_write_success_harbor(tmp_path / "harbor"))
    )
    handle = await runner.submit(_spec())

    with pytest.raises(FileNotFoundError):
        await runner.collect(handle)


async def test_cancel_preserves_success_that_completed_before_the_signal(
    tmp_path: Path,
) -> None:
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    job_id = uuid4()
    job_dir = runner.job_dir(job_id)
    job_dir.mkdir(parents=True)
    handle = RunHandle(job_id=job_id, status=RunStatus.RUNNING)
    runner._write_handle(handle)
    (job_dir / "exit_code").write_text("0")

    cancelled = await runner.cancel(handle)

    assert cancelled.status is RunStatus.SUCCEEDED
    assert (await runner.status(cancelled)).status is RunStatus.SUCCEEDED


async def test_retry_and_terminal_cleanup_remove_harbor_plugin_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry replaces the plugin state roots the runner made for the run before it,
    and terminal cleanup removes them; each supervisor only publishes exit code 0."""
    harbor = _write_success_harbor(tmp_path / "harbor")
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(harbor))
    spec = _spec()
    real_popen = subprocess.Popen

    def succeeding_supervisor(
        command: list[str], *args: Any, **kwargs: Any
    ) -> subprocess.Popen[bytes]:
        """Publish exit code 0 in the job directory, the supervisor's working dir."""
        publish = "from pathlib import Path; Path('exit_code').write_text('0')"
        return real_popen([sys.executable, "-c", publish], *args, **kwargs)

    monkeypatch.setattr(
        "ge_core.adapters.local_runner.subprocess.Popen", succeeding_supervisor
    )

    first = await _await_terminal(runner, await runner.submit(spec))
    assert first.status is RunStatus.SUCCEEDED
    job_dir = runner.job_dir(spec.job_id)
    first_roots = set(job_dir.rglob(".harbor-*"))
    assert len(first_roots) == 2

    second = await runner.submit(spec)
    second_roots = set(job_dir.rglob(".harbor-*"))
    assert len(second_roots) == 2
    assert first_roots.isdisjoint(second_roots)

    second = await _await_terminal(runner, second)
    assert second.status is RunStatus.SUCCEEDED
    runner.discard_secrets(spec.job_id)
    assert not list(job_dir.rglob(".harbor-*"))


@pytest.mark.parametrize("provider_state", ["absent", "live", "unknown"])
def test_retry_submit_refuses_incomplete_prior_evidence_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider_state: str,
) -> None:
    """A retry cannot overlap prior quarantine GC with another paid attempt."""

    class FixedProviderOps(harbor_evidence._RealOps):  # noqa: SLF001
        def provider_session_state(self, _session_id: str) -> str:
            return provider_state

    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    spec = _spec()
    job_dir = runner.job_dir(spec.job_id)
    job_dir.mkdir(parents=True)
    _, state_path = runner._prepare_harbor_plugin(job_dir)  # noqa: SLF001
    trial_dir = runner._harbor_output_dir(spec.job_id) / "retry-trial"  # noqa: SLF001
    trial_dir.mkdir(parents=True)
    quarantine = state_path / f"verifier-quarantine-{uuid4()}"
    quarantine.mkdir()
    entry_count = 130 if provider_state == "absent" else 1
    for index in range(entry_count):
        (quarantine / f"prior-{index:03d}").write_bytes(b"x")
    monkeypatch.setattr(harbor_evidence, "_RealOps", FixedProviderOps)

    prepare_calls = 0
    popen_calls = 0

    def forbidden_prepare(_job_dir: Path, *_args: object):
        nonlocal prepare_calls
        prepare_calls += 1
        raise AssertionError("new plugin state prepared before prior cleanup")

    def forbidden_popen(*_args: Any, **_kwargs: Any):
        nonlocal popen_calls
        popen_calls += 1
        raise AssertionError("Harbor launched before prior cleanup")

    monkeypatch.setattr(runner, "_prepare_harbor_plugin", forbidden_prepare)
    monkeypatch.setattr(local_runner_module.subprocess, "Popen", forbidden_popen)

    with pytest.raises(
        RuntimeError, match="prior evidence cleanup incomplete"
    ) as caught:
        runner._submit_sync(spec)  # noqa: SLF001

    assert type(caught.value).__name__ == "EvidenceCleanupIncomplete"
    cleanup = caught.value.cleanup
    assert not cleanup.complete
    assert cleanup.progressed is (provider_state == "absent")
    assert cleanup.provider_blocked is (provider_state != "absent")
    assert prepare_calls == 0
    assert popen_calls == 0
    assert quarantine.is_dir()
    remaining = len(list(quarantine.iterdir()))
    if provider_state == "absent":
        assert 0 < remaining < entry_count
        for _ in range(10):
            try:
                runner._submit_sync(spec)  # noqa: SLF001
            except RuntimeError as exc:
                assert type(exc).__name__ == "EvidenceCleanupIncomplete"
            except AssertionError as exc:
                assert str(exc) == "new plugin state prepared before prior cleanup"
                break
        else:  # pragma: no cover - bounded test failure diagnostic
            raise AssertionError("cleanup retry never reached fresh plugin preparation")
        assert prepare_calls == 1
        assert popen_calls == 0
        assert not state_path.exists()
    else:
        assert remaining == entry_count


def test_discard_secrets_propagates_removal_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    job_id = uuid4()
    secrets_dir = runner.job_dir(job_id) / "secrets"
    secrets_dir.mkdir(parents=True)
    (secrets_dir / "auth.json").write_text("live-oauth-material")

    def refuse(_path: Path) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(shutil, "rmtree", refuse)

    with pytest.raises(PermissionError, match="denied"):
        runner.discard_secrets(job_id)
    assert secrets_dir.exists()


def test_discard_secrets_unlinks_a_symlink_without_touching_its_target(
    tmp_path: Path,
) -> None:
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    job_id = uuid4()
    target = tmp_path / "outside-secrets"
    target.mkdir()
    secret = target / "auth.json"
    secret.write_text("live-oauth-material")
    secrets_dir = runner.job_dir(job_id) / "secrets"
    secrets_dir.parent.mkdir(parents=True)
    secrets_dir.symlink_to(target, target_is_directory=True)

    runner.discard_secrets(job_id)

    assert not secrets_dir.exists()
    assert not secrets_dir.is_symlink()
    assert secret.read_text() == "live-oauth-material"


def test_submit_preserves_root_error_when_credential_cleanup_also_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    spec = _spec()

    def fail_credential_setup(*_args: object) -> tuple[dict[str, str], dict[str, str]]:
        raise ValueError("launch root cause")

    def fail_cleanup(_job_id: UUID) -> None:
        raise PermissionError("cleanup also failed")

    monkeypatch.setattr(runner, "_credential_channels", fail_credential_setup)
    monkeypatch.setattr(runner, "discard_secrets", fail_cleanup)

    with pytest.raises(ValueError, match="launch root cause"):
        runner._submit_sync(spec)


def test_delayed_sigterm_exit_remains_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    job_id = uuid4()
    job_dir = runner.job_dir(job_id)
    job_dir.mkdir(parents=True)
    handle = RunHandle(job_id=job_id, status=RunStatus.RUNNING)
    runner._write_handle(handle)

    with monkeypatch.context() as scoped:
        scoped.setattr(runner, "_status_sync", lambda _handle: handle)
        scoped.setattr("ge_core.adapters.local_runner.signal_runtime", lambda *_: True)
        ticks = iter([0.0, 7.0])
        scoped.setattr(time, "monotonic", lambda: next(ticks))
        delayed = runner._cancel_sync(handle)

    assert delayed.status is RunStatus.RUNNING
    (job_dir / "exit_code").write_text(str(128 + signal.SIGTERM))

    assert runner._status_sync(handle).status is RunStatus.CANCELLED


#: The real supervisor's `__main__`, with a 0.2 s kill grace in place of its own.
_SHORT_GRACE_SUPERVISOR = (
    "import ge_cli_core.harbor.supervisor as generic\n"
    "import ge_core.harbor_process as supervisor\n"
    "generic.PROCESS_GROUP_GRACE_SECONDS = 0.2\n"
    "raise SystemExit(supervisor.main())\n"
)


async def test_cancel_kills_a_harbor_descendant_that_ignores_term(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancel TERMs Harbor's group, and the supervisor KILLs a descendant still there
    after its grace; the supervisor is real and only its grace is shortened."""
    real_popen = subprocess.Popen

    def short_grace(
        command: list[str], *args: Any, **kwargs: Any
    ) -> subprocess.Popen[bytes]:
        """Start the runner's supervisor command with the short grace."""
        assert command[1:3] == ["-m", "ge_core.harbor_process"]
        prelude = [command[0], "-c", _SHORT_GRACE_SUPERVISOR]
        return real_popen([*prelude, *command[3:]], *args, **kwargs)

    monkeypatch.setattr("ge_core.adapters.local_runner.subprocess.Popen", short_grace)
    child_started: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def record_child(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            child_pid = int((await reader.readline()).decode())
            if not child_started.done():
                child_started.set_result(child_pid)
        finally:
            writer.close()
            await writer.wait_closed()

    readiness_server = await asyncio.start_server(record_child, "127.0.0.1", 0)
    child_pid: int | None = None

    try:
        readiness_socket = readiness_server.sockets[0]
        readiness_port = readiness_socket.getsockname()[1]
        slow = tmp_path / "slow-harbor"
        ignoring_child = textwrap.dedent(
            f"""\
            import os
            import signal
            import socket
            import time

            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            with socket.create_connection(("127.0.0.1", {readiness_port})) as ready:
                ready.sendall(f"{{os.getpid()}}\\n".encode())
            while True:
                time.sleep(1)
            """
        )
        slow.write_text(
            f"""#!{sys.executable}
import pathlib
import subprocess
import sys
import time

args = sys.argv[1:]
pathlib.Path(args[args.index("-c") + 1]).read_bytes()
subprocess.Popen([{sys.executable!r}, "-c", {ignoring_child!r}], close_fds=True)
time.sleep(30)
"""
        )
        slow.chmod(0o755)
        runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(slow))
        secret = "sk-ant-oat01-" + "cancel-secret-A9x_Kd3" * 4
        spec = _spec(
            judge_credential=env_for(
                CredentialProvider.ANTHROPIC,
                CredentialKind.OAUTH_SUBSCRIPTION,
                secret,
            )
        )
        handle = await runner.submit(spec)

        child_pid = await asyncio.wait_for(child_started, timeout=5)
        readiness_server.close()
        await readiness_server.wait_closed()

        cancelled = await runner.cancel(handle)
        exit_code_path = runner.job_dir(spec.job_id) / "exit_code"

        assert await pid_dead(child_pid)
        assert await runner.runtime_state(spec.job_id) is RuntimeState.INACTIVE
        assert exit_code_path.read_text() == str(128 + signal.SIGTERM)
        assert cancelled.status is RunStatus.CANCELLED
        assert (await runner.status(cancelled)).status is RunStatus.CANCELLED
        assert runner.read_handle(handle.job_id).status is RunStatus.CANCELLED
        job_dir = runner.job_dir(spec.job_id)
        assert not (job_dir / ".runtime-job.yaml").exists()
        assert not (job_dir / "secrets" / "verifier-channel.json").exists()
        assert secret not in (job_dir / "harbor.log").read_text(errors="replace")
    finally:
        readiness_server.close()
        await readiness_server.wait_closed()
        if child_pid is not None and _pid_alive_for_test(child_pid):
            os.kill(child_pid, signal.SIGKILL)


async def test_cancel_right_after_submit_writes_the_cancel_receipt(
    tmp_path: Path,
) -> None:
    """A cancel that reaches the real supervisor before its handlers exist waits for
    them, so the supervisor writes the TERM receipt and cancel returns CANCELLED."""
    # Review finding shown invalid: a mock cannot carry a signal mask across exec,
    # and the supervisor needs about 0.2 s to reach main(), so this TERM lands first.
    harbor = tmp_path / "harbor"
    harbor.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
    harbor.chmod(0o755)
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(harbor))
    spec = _spec(
        judge_credential=env_for(
            CredentialProvider.ANTHROPIC,
            CredentialKind.OAUTH_SUBSCRIPTION,
            "sk-ant-oat01-" + "early-cancel-B7q_Lw2" * 4,
        )
    )
    job_dir = runner.job_dir(spec.job_id)

    cancelled = await runner.cancel(await runner.submit(spec))

    assert (job_dir / "exit_code").read_text() == str(128 + signal.SIGTERM)
    assert cancelled.status is RunStatus.CANCELLED
    assert runner.read_handle(spec.job_id).status is RunStatus.CANCELLED
    assert not (job_dir / ".runtime-job.yaml").exists()
    assert not (job_dir / "secrets" / "verifier-channel.json").exists()


async def test_harbor_starts_with_no_signal_blocked(tmp_path: Path) -> None:
    """The supervisor drops the launcher's held signals before it starts Harbor, so a
    forwarded TERM still reaches Harbor's own group."""
    blocked = tmp_path / "harbor-blocked-signals"
    harbor = tmp_path / "harbor"
    harbor.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, signal, sys\n"
        "args = sys.argv[1:]\n"
        "pathlib.Path(args[args.index('-c') + 1]).read_bytes()\n"
        "held = sorted(signal.pthread_sigmask(signal.SIG_BLOCK, []))\n"
        f"pathlib.Path({str(blocked)!r}).write_text(repr(held))\n"
    )
    harbor.chmod(0o755)
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(harbor))

    await _await_terminal(runner, await runner.submit(_spec()))

    assert blocked.read_text() == "[]"


def test_hold_forwarded_signals_restores_the_thread_mask() -> None:
    """The launcher's hold blocks the forwarded signals only inside it, then restores
    the thread's exact earlier mask, leaving other threads untouched."""
    from ge_cli_core.harbor.supervisor import _FORWARDED_SIGNALS, hold_forwarded_signals

    masks: dict[str, set[signal.Signals]] = {}

    def on_launcher_thread() -> None:
        """Record this thread's mask before, inside and after the hold."""
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
        masks["before"] = signal.pthread_sigmask(signal.SIG_BLOCK, [])
        with hold_forwarded_signals():
            masks["inside"] = signal.pthread_sigmask(signal.SIG_BLOCK, [])
        masks["after"] = signal.pthread_sigmask(signal.SIG_BLOCK, [])

    launcher = threading.Thread(target=on_launcher_thread)
    launcher.start()
    launcher.join()

    assert signal.SIGTERM not in signal.pthread_sigmask(signal.SIG_BLOCK, [])
    assert signal.SIGUSR1 in masks["before"]
    assert masks["inside"] == masks["before"] | set(_FORWARDED_SIGNALS)
    assert masks["after"] == masks["before"]


async def _await_pid_written(
    pid_written: asyncio.Future[int], pid_file: Path, timeout: float
) -> int:
    """Wait for the child PID without losing it when readiness times out."""
    await asyncio.wait_for(asyncio.shield(pid_written), timeout=timeout)
    return int(pid_file.read_text().splitlines()[0])


class _PidReadinessClients(set[asyncio.StreamWriter]):
    """Track the readiness server's accepted client writers."""

    def __init__(self) -> None:
        """Start with an open server and no clients."""
        super().__init__()
        self.closing = False
        self.handlers: list[asyncio.Task[None]] = []

    def register(self, writer: asyncio.StreamWriter) -> bool:
        """Track a writer before starting its reader."""
        if self.closing:
            writer.close()
            return False
        self.add(writer)
        return True


async def _close_pid_readiness(
    server: asyncio.Server, clients: _PidReadinessClients
) -> None:
    """Close the readiness server and its clients before process cleanup."""
    clients.closing = True
    server.close()
    for client in tuple(clients):
        client.close()
    await server.wait_closed()
    results = await asyncio.gather(*clients.handlers, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result


async def test_pid_readiness_shutdown_reports_handler_failures() -> None:
    """Shutdown waits for a handler and reports a failure from its cleanup."""
    clients = _PidReadinessClients()
    connected = asyncio.Event()

    async def fail_after_close(reader, writer) -> None:
        """Fail after the shutdown closes this client's connection."""
        try:
            connected.set()
            await reader.read()
            raise RuntimeError("readiness handler failed")
        finally:
            writer.close()
            await writer.wait_closed()

    def accept(reader, writer) -> None:
        """Record the real socket's handler for shutdown."""
        clients.register(writer)
        clients.handlers.append(asyncio.create_task(fail_after_close(reader, writer)))

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    _, client = await asyncio.open_connection(
        "127.0.0.1", server.sockets[0].getsockname()[1]
    )
    try:
        await connected.wait()
        with pytest.raises(RuntimeError, match="readiness handler failed"):
            await _close_pid_readiness(server, clients)
    finally:
        client.close()
        await client.wait_closed()
        await asyncio.gather(*clients.handlers, return_exceptions=True)
        server.close()
        await server.wait_closed()


async def test_a_pid_readiness_timeout_leaves_the_pid_available_for_cleanup(
    tmp_path: Path,
) -> None:
    """Cleanup can still receive and stop a child that starts after the deadline."""
    pid_written: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    with pytest.raises(TimeoutError):
        await _await_pid_written(pid_written, tmp_path / "pids", timeout=0)
    assert not pid_written.cancelled()
    pid_written.set_result(123)
    assert await pid_written == 123


async def test_pid_readiness_uses_the_file_not_the_socket_pid(tmp_path: Path) -> None:
    """A caller of the readiness socket cannot choose the process to clean up."""
    pid_file = tmp_path / "pids"
    pid_file.write_text("123\n")
    signalled: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    signalled.set_result(456)
    assert await _await_pid_written(signalled, pid_file, timeout=1) == 123


async def test_pid_readiness_shutdown_closes_a_stalled_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Server cleanup finishes even when a connected client sends nothing."""
    monkeypatch.delattr(asyncio.Server, "close_clients", raising=False)
    connected = asyncio.Event()
    clients = _PidReadinessClients()

    async def stall(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Hold a real connection until the server or client closes it."""
        if not clients.register(writer):
            return
        connected.set()
        try:
            await reader.read()
        finally:
            clients.discard(writer)
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(stall, "127.0.0.1", 0)
    _, client = await asyncio.open_connection(
        "127.0.0.1", server.sockets[0].getsockname()[1]
    )
    try:
        await connected.wait()
        await asyncio.wait_for(_close_pid_readiness(server, clients), timeout=1)
    finally:
        client.close()
        await client.wait_closed()
        server.close()
        await server.wait_closed()


async def test_pid_readiness_shutdown_closes_a_late_registered_client() -> None:
    """An accepted transport cannot outlive shutdown before registration runs."""
    loop = asyncio.get_running_loop()
    transport_attached = asyncio.Event()
    clients = _PidReadinessClients()

    async def hold(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Keep the client open until the server closes it."""
        try:
            await reader.read()
        finally:
            clients.discard(writer)
            writer.close()
            await writer.wait_closed()

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Register the writer before scheduling its reader."""
        if clients.register(writer):
            clients.handlers.append(asyncio.create_task(hold(reader, writer)))

    class DeferredProtocol(asyncio.StreamReaderProtocol):
        """Run connection_made one turn after the transport is attached."""

        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            """Expose the gap before the stream callback receives its writer."""
            transport_attached.set()
            loop.call_soon(super().connection_made, transport)

    server = await loop.create_server(
        lambda: DeferredProtocol(asyncio.StreamReader(), client_connected_cb=accept),
        "127.0.0.1",
        0,
    )
    client_task = asyncio.create_task(
        asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
    )
    await asyncio.wait_for(transport_attached.wait(), timeout=5)
    assert not clients
    try:
        async with asyncio.timeout(1):
            await _close_pid_readiness(server, clients)
    finally:
        _, client = await client_task
        client.close()
        await client.wait_closed()
        for writer in tuple(clients):
            writer.close()
        await server.wait_closed()


async def test_sigkilled_supervisor_does_not_orphan_or_duplicate_harbor(
    tmp_path: Path,
) -> None:
    """Wait for a complete PID before testing orphan recovery."""
    loop = asyncio.get_running_loop()
    pid_file_opened: asyncio.Future[None] = loop.create_future()
    pid_written: asyncio.Future[int] = loop.create_future()
    allow_write = asyncio.Event()
    clients = _PidReadinessClients()

    async def record_pid(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Release the opened file's writer, then receive its completed PID."""
        try:
            assert await reader.readline() == b"opened\n"
            if not pid_file_opened.done():
                pid_file_opened.set_result(None)
            await allow_write.wait()
            writer.write(b"g")
            await writer.drain()
            pid = int(await reader.readline())
            if not pid_written.done():
                pid_written.set_result(pid)
        finally:
            clients.discard(writer)
            writer.close()
            await writer.wait_closed()

    def accept_pid(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Track an accepted client before its reader task can be scheduled."""
        if clients.register(writer):
            clients.handlers.append(asyncio.create_task(record_pid(reader, writer)))

    readiness_server = await asyncio.start_server(accept_pid, "127.0.0.1", 0)
    readiness_port = readiness_server.sockets[0].getsockname()[1]
    child_pids = tmp_path / "harbor-runtime-pids"
    stubborn = tmp_path / "stubborn-harbor"
    stubborn.write_text(
        f"""#!{sys.executable}
import os
import pathlib
import signal
import socket
import time

signal.signal(signal.SIGTERM, signal.SIG_IGN)
with socket.create_connection(("127.0.0.1", {readiness_port})) as ready:
    with pathlib.Path({str(child_pids)!r}).open("a") as stream:
        ready.sendall(b"opened\\n")
        ready.recv(1)
        stream.write(f"{{os.getpid()}}\\n")
    ready.sendall(f"{{os.getpid()}}\\n".encode())
while True:
    time.sleep(1)
"""
    )
    stubborn.chmod(0o755)
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(stubborn))
    secret = json.dumps(
        {
            "auth_mode": "chatgpt",
            "tokens": {"refresh_token": "runtime-orphan-refresh-token"},
        }
    )
    spec = _spec(
        credential=env_for(
            CredentialProvider.OPENAI,
            CredentialKind.OAUTH_SUBSCRIPTION,
            secret,
        )
    )
    supervisor_pid: int | None = None
    harbor_pid: int | None = None

    try:
        handle = await runner.submit(spec)
        assert handle.external_ref is not None
        supervisor_pid = int(handle.external_ref)
        await asyncio.wait_for(pid_file_opened, timeout=5)
        allow_write.set()
        harbor_pid = await _await_pid_written(pid_written, child_pids, timeout=5)
        secret_file = runner.job_dir(spec.job_id) / "secrets" / "codex-auth.json"
        runtime_record = runner.job_dir(spec.job_id) / "runtime.json"
        assert secret_file.exists()

        os.killpg(os.getpgid(supervisor_pid), signal.SIGKILL)
        _await_killed(supervisor_pid)

        orphaned = await runner.status(handle)

        assert orphaned.status is RunStatus.RUNNING
        assert runtime_record.exists()
        assert stat.S_IMODE(runtime_record.stat().st_mode) == 0o600
        runtime = json.loads(runtime_record.read_text())
        assert runtime["pid"] == harbor_pid
        assert runtime["pgid"] == harbor_pid
        assert runtime["run_id"]
        assert runtime["start_identity"]
        with pytest.raises(RuntimeError, match="runtime.*active"):
            runner.discard_secrets(spec.job_id)
        with pytest.raises(RuntimeError, match="runtime.*active"):
            await runner.submit(spec)
        assert secret_file.exists()
        assert child_pids.read_text().splitlines() == [str(harbor_pid)]

        os.killpg(harbor_pid, signal.SIGKILL)
        deadline = asyncio.get_running_loop().time() + 5
        while _pid_alive_for_test(harbor_pid):
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError("orphaned Harbor runtime did not exit")
            await asyncio.sleep(0.02)
        stopped = await runner.status(handle)
        assert stopped.status is RunStatus.FAILED
        assert not runtime_record.exists()

        runner.discard_secrets(spec.job_id)
        assert not secret_file.exists()
    finally:
        allow_write.set()
        if harbor_pid is None:
            with contextlib.suppress(
                asyncio.TimeoutError, OSError, ValueError, IndexError
            ):
                harbor_pid = await _await_pid_written(
                    pid_written, child_pids, timeout=5
                )
        try:
            await _close_pid_readiness(readiness_server, clients)
        finally:
            if supervisor_pid is not None and _pid_alive_for_test(supervisor_pid):
                with contextlib.suppress(ProcessLookupError, ChildProcessError):
                    os.killpg(os.getpgid(supervisor_pid), signal.SIGKILL)
                    os.waitpid(supervisor_pid, 0)
            if harbor_pid is not None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(harbor_pid, signal.SIGKILL)
            for pid in (
                child_pids.read_text().splitlines() if child_pids.exists() else []
            ):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(int(pid), signal.SIGKILL)


async def test_malformed_runtime_identity_blocks_cleanup_and_retry(
    tmp_path: Path,
) -> None:
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    spec = _spec()
    job_dir = runner.job_dir(spec.job_id)
    secrets_dir = job_dir / "secrets"
    secrets_dir.mkdir(parents=True)
    secret_file = secrets_dir / "codex-auth.json"
    secret_file.write_text("owner-only credential")
    runtime_record = job_dir / "runtime.json"
    runtime_record.write_text('{"pid": "not trustworthy"}')
    runtime_record.chmod(0o600)

    state = await runner.runtime_state(spec.job_id)

    assert state.value == "unknown"
    with pytest.raises(RuntimeError, match="runtime identity is unknown"):
        runner.discard_secrets(spec.job_id)
    with pytest.raises(RuntimeError, match="runtime identity is unknown"):
        await runner.submit(spec)
    assert secret_file.read_text() == "owner-only credential"


async def test_background_handle_write_is_private_under_group_writable_umask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent process-wide umask change cannot create a 0664 handle."""
    harbor = _write_success_harbor(tmp_path / "harbor")
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(harbor))
    spec = _spec()
    write_entered = threading.Event()
    release_write = threading.Event()
    write_finished = threading.Event()
    real_write_handle = runner._write_handle
    write_calls = 0

    def coordinated_write(handle: RunHandle) -> None:
        nonlocal write_calls
        write_calls += 1
        if write_calls == 1:
            write_entered.set()
            if not release_write.wait(timeout=5):
                raise AssertionError("umask window was never released")
        try:
            real_write_handle(handle)
        finally:
            write_finished.set()

    monkeypatch.setattr(runner, "_write_handle", coordinated_write)
    submit = asyncio.create_task(runner.submit(spec))
    assert await asyncio.to_thread(write_entered.wait, 5)
    previous_umask = os.umask(0o002)
    try:
        release_write.set()
        assert await asyncio.to_thread(write_finished.wait, 5)
        handle = await submit
    finally:
        release_write.set()
        os.umask(previous_umask)

    handle_path = runner.job_dir(spec.job_id) / "handle.json"
    assert stat.S_IMODE(handle_path.stat().st_mode) == 0o600
    assert runner.read_handle(spec.job_id) == handle
    assert (await _await_terminal(runner, handle)).status is RunStatus.SUCCEEDED


def test_write_handle_retries_short_descriptor_writes_and_seals_private_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source writer owns full writes instead of relying on text helpers."""
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    handle = RunHandle(job_id=uuid4(), status=RunStatus.RUNNING, external_ref="4242")
    runner.job_dir(handle.job_id).mkdir(parents=True)
    real_write = os.write
    write_sizes: list[int] = []

    def short_write(descriptor: int, payload: bytes) -> int:
        amount = max(1, len(payload) // 2)
        written = real_write(descriptor, payload[:amount])
        write_sizes.append(written)
        return written

    monkeypatch.setattr(local_runner_module.os, "write", short_write)
    runner._write_handle(handle)

    handle_path = runner.job_dir(handle.job_id) / "handle.json"
    assert len(write_sizes) >= 2
    assert stat.S_IMODE(handle_path.stat().st_mode) == 0o600
    assert runner.read_handle(handle.job_id) == handle
    assert not list(handle_path.parent.glob(".handle.json.*.tmp"))


def test_legacy_handle_upgrade_never_fsyncs_its_read_only_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    handle = RunHandle(job_id=uuid4(), status=RunStatus.RUNNING, external_ref="4242")
    runner.job_dir(handle.job_id).mkdir(parents=True)
    runner._write_handle(handle)
    handle_path = runner.job_dir(handle.job_id) / "handle.json"
    handle_path.chmod(0o644)

    def refuse_read_only_fsync(_fd: int) -> None:
        raise OSError(errno.EBADF, "read-only descriptor")

    monkeypatch.setattr(os, "fsync", refuse_read_only_fsync)

    assert runner.read_handle(handle.job_id) == handle
    assert stat.S_IMODE(handle_path.stat().st_mode) == 0o600


def test_read_handle_refuses_nonlegacy_insecure_permissions(tmp_path: Path) -> None:
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    handle = RunHandle(
        job_id=uuid4(),
        status=RunStatus.RUNNING,
        external_ref="4242",
    )
    runner.job_dir(handle.job_id).mkdir(parents=True)
    runner._write_handle(handle)
    handle_path = runner.job_dir(handle.job_id) / "handle.json"
    handle_path.chmod(0o666)

    with pytest.raises(ValueError, match=r"mode=0o666"):
        runner.read_handle(handle.job_id)


def test_read_handle_never_tightens_or_reads_a_hardlinked_legacy_file(
    tmp_path: Path,
) -> None:
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    handle = RunHandle(
        job_id=uuid4(),
        status=RunStatus.RUNNING,
        external_ref="4242",
    )
    runner.job_dir(handle.job_id).mkdir(parents=True)
    runner._write_handle(handle)
    handle_path = runner.job_dir(handle.job_id) / "handle.json"
    second_name = tmp_path / "same-inode.json"
    os.link(handle_path, second_name)
    handle_path.chmod(0o644)

    with pytest.raises(ValueError, match=r"nlink=2"):
        runner.read_handle(handle.job_id)

    assert stat.S_IMODE(second_name.stat().st_mode) == 0o644


async def test_corrupt_handle_keeps_unknown_runtime_state_fail_closed(
    tmp_path: Path,
) -> None:
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    job_id = uuid4()
    job_dir = runner.job_dir(job_id)
    job_dir.mkdir(parents=True)
    runtime_record = job_dir / "runtime.json"
    runtime_record.write_text('{"not":"a trusted runtime record"}')
    runtime_record.chmod(0o600)
    handle_path = job_dir / "handle.json"
    handle_path.write_text("not-json")
    handle_path.chmod(0o600)

    assert await runner.runtime_state(job_id) is RuntimeState.UNKNOWN


# ── credential injection (ticket 101, SPEC 5.3c) ───────────────────────────


def _oauth_material():
    return env_for(
        CredentialProvider.ANTHROPIC,
        CredentialKind.OAUTH_SUBSCRIPTION,
        "sk-ant-oat01-" + "A9x_Kd3" * 8,
    )


def test_role_credential_channel_repr_never_includes_secret_values() -> None:
    secret = "sk-ant-oat01-" + "repr-secret" * 8
    channel = RoleCredentialChannel(
        env={"CLAUDE_CODE_OAUTH_TOKEN": secret},
        unset=frozenset({"ANTHROPIC_API_KEY"}),
    )

    rendered = repr(channel)

    assert secret not in rendered
    assert "CLAUDE_CODE_OAUTH_TOKEN" in rendered
    assert "ANTHROPIC_API_KEY" in rendered


def test_a_byo_credential_beats_an_inherited_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Layer 1 is the hazard: a developer with the key exported in their shell.

    Dictionary order decided this before the credential got its own field, so
    this is the test that keeps "the run is billed to what it recorded" true
    rather than incidental.
    """
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-inherited-from-the-shell")
    for name in DOCKER_CLIENT_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _spec(credential=_oauth_material())

    child_env = runner._child_env(spec)
    agent_env, verifier_env = runner._credential_channels(
        spec, runner.job_dir(spec.job_id)
    )

    assert child_env == {"PATH": os.environ.get("PATH", os.defpath)}
    assert agent_env.env["CLAUDE_CODE_OAUTH_TOKEN"].startswith("sk-ant-oat01-")
    assert agent_env.unset == {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_FORCE_OAUTH",
    }
    assert all(agent_env.env.values())
    assert verifier_env.env == _JUDGE_SWITCHES
    assert not verifier_env.unset


def test_a_byo_credential_beats_the_platform_virtual_key(tmp_path: Path) -> None:
    """`litellm_key` overwrites `OPENAI_API_KEY` unconditionally (D10).

    A BYO OpenAI credential has to win that, or a contributor self-testing on
    their own subscription silently spends the platform's balance.
    """
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _spec(
        litellm_key="sk-litellm-virtual-key-for-this-run",
        credential=env_for(
            CredentialProvider.OPENAI,
            CredentialKind.API_KEY,
            "sk-proj-" + "Lb4Rt8v" * 7,
        ),
    )

    agent_env, verifier_env = runner._credential_channels(
        spec, runner.job_dir(spec.job_id)
    )

    assert agent_env["OPENAI_API_KEY"].startswith("sk-proj-")
    # The virtual key is still exported under its own name: attribution needs
    # it even when the model traffic does not route through the proxy.
    assert agent_env["LITELLM_KEY"] == "sk-litellm-virtual-key-for-this-run"
    assert verifier_env.env == {
        "OPENAI_API_KEY": "sk-litellm-virtual-key-for-this-run",
        "LITELLM_KEY": "sk-litellm-virtual-key-for-this-run",
        **_JUDGE_SWITCHES,
    }
    assert not verifier_env.unset


def test_a_platform_run_is_unchanged(tmp_path: Path) -> None:
    """No credential means the D10 path behaves exactly as it did."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _spec(litellm_key="sk-litellm-virtual")

    child_env = runner._child_env(spec)
    agent_env, verifier_env = runner._credential_channels(
        spec, runner.job_dir(spec.job_id)
    )

    assert "OPENAI_API_KEY" not in child_env
    assert agent_env["OPENAI_API_KEY"] == "sk-litellm-virtual"
    assert verifier_env["OPENAI_API_KEY"] == "sk-litellm-virtual"
    assert spec.credential_source is CredentialSource.OWNER_KEYS


def test_a_codex_blob_lands_as_an_owner_only_file(tmp_path: Path) -> None:
    """Harbor's codex agent reads a path, not a variable (codex.py:1301).

    Without this the only way to give it an OAuth credential is
    `CODEX_FORCE_AUTH_JSON` falling back to the operator's `~/.codex/auth.json`
    -- which ignores whose job it is, and is the backdoor the vault closes.
    """
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    blob = '{"auth_mode": "chatgpt", "tokens": {"access_token": "abcdefgh"}}'
    spec = _spec(
        credential=env_for(
            CredentialProvider.OPENAI, CredentialKind.OAUTH_SUBSCRIPTION, blob
        )
    )

    child_env = runner._child_env(spec, runner.job_dir(spec.job_id))
    agent_env, verifier_env = runner._credential_channels(
        spec, runner.job_dir(spec.job_id)
    )

    path = Path(agent_env["CODEX_AUTH_JSON_PATH"])
    assert path.read_text() == blob
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    assert {
        "OPENAI_API_KEY",
        "CODEX_FORCE_AUTH_JSON",
        "CODEX_ACCESS_TOKEN",
        "CODEX_AUTH_JSON_PATH",
    } <= agent_env.unset
    assert "CODEX_AUTH_JSON" not in agent_env
    assert "CODEX_AUTH_JSON_B64" not in agent_env
    assert all(agent_env.env.values())
    assert verifier_env.env == _JUDGE_SWITCHES
    assert not verifier_env.unset
    assert "CODEX_AUTH_JSON_PATH" not in child_env


def test_an_agent_and_every_judge_carry_their_clis_update_switch(
    tmp_path: Path,
) -> None:
    """agy ignores `1` and swaps in its latest build mid-trial (probed 2026-10-25),
    so the agy agent, and any CLI judge, runs with the switch that keeps its release."""
    from ge_cli_core.harbor.supervisor import _inject_channels

    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _spec(
        harbor_job_config={"agents": [{"name": "antigravity-cli"}, {"name": "aider"}]}
    )

    agent, verifier = runner._credential_channels(spec, runner.job_dir(spec.job_id))
    config = runner._render_config(spec)
    _inject_channels(config, agent, verifier)

    assert agent.per_agent == {
        "antigravity-cli": {"env": {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}}
    }
    assert config["agents"][0]["env"] == {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    assert config["agents"][1]["env"] == {}
    assert config["verifier"]["env"] == {
        "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        "DISABLE_AUTOUPDATER": "1",
        "LITELLM_DROP_PARAMS": "true",
    }


@pytest.mark.parametrize("judge", ["claude-code", "codex", "agy"])
def test_a_cli_judge_carries_the_pinned_minimum_into_the_verifier(
    tmp_path: Path, judge: str
) -> None:
    """Each CLI judge's verifier gets its pinned row's version as the minimum."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _spec(extra_env={"REWARDKIT_JUDGE": judge})

    _, verifier = runner._credential_channels(spec, runner.job_dir(spec.job_id))

    assert {
        name: value
        for name, value in verifier.env.items()
        if name.startswith("REWARDKIT_JUDGE_MIN_")
    } == judge_minimum_env(judge)
    assert verifier.env["LITELLM_DROP_PARAMS"] == "true"


def test_the_pins_reach_harbors_job_verifier_env_the_channel_it_trusts(
    tmp_path: Path,
) -> None:
    """Harbor takes judge pins only from the job's `verifier.env` (its `override_env`),
    never a task or step env, so SE's channel must land there."""
    from harbor.models.job.config import JobConfig

    from ge_cli_core.harbor.supervisor import _inject_channels

    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _spec(extra_env={"REWARDKIT_JUDGE": "claude-code"})
    agent, verifier = runner._credential_channels(spec, runner.job_dir(spec.job_id))
    config = runner._render_config(spec)
    _inject_channels(config, agent, verifier)

    job = JobConfig.model_validate(config)

    expected = judge_minimum_env("claude-code")
    assert "aarch64" in json.loads(expected["REWARDKIT_JUDGE_MIN_ARTIFACTS"])
    for name, value in expected.items():
        assert job.verifier.env[name] == value
    assert job.verifier.env["REWARDKIT_JUDGE"] == "claude-code"


def test_a_routed_judge_carries_no_cli_minimum(tmp_path: Path) -> None:
    """A routed judge runs no CLI, so its verifier carries no minimum."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _spec(extra_env={"REWARDKIT_JUDGE": "openrouter/some-model"})

    _, verifier = runner._credential_channels(spec, runner.job_dir(spec.job_id))

    assert "REWARDKIT_JUDGE_MIN_VERSION" not in verifier.env


async def test_pinned_harbor_codex_uploads_the_host_auth_path_into_the_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The agent channel path is intentionally host-side, not a container path."""
    from harbor.agents.installed.codex import Codex
    from harbor.models.agent.context import AgentContext

    from ge_cli_core.harbor.supervisor import _inject_channels

    _stub_harbor_model_parsing(monkeypatch)

    blob = '{"auth_mode":"chatgpt","tokens":{"access_token":"selected"}}'
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    spec = _spec(
        credential=env_for(
            CredentialProvider.OPENAI,
            CredentialKind.OAUTH_SUBSCRIPTION,
            blob,
        )
    )
    agent_channel, _ = runner._credential_channels(spec, runner.job_dir(spec.job_id))
    config: dict[str, Any] = {
        "agents": [
            {
                "env": {
                    "CODEX_AUTH_JSON_PATH": "/contributor/wrong-auth.json",
                    "CODEX_HOME": "/contributor/wrong-codex-home",
                }
            }
        ]
    }
    _inject_channels(config, agent_channel, RoleCredentialChannel())
    resolved_agent_env = config["agents"][0]["env"]
    selected_path = Path(resolved_agent_env["CODEX_AUTH_JSON_PATH"])

    assert selected_path.read_text() == blob
    assert selected_path != Path("/contributor/wrong-auth.json")
    assert "CODEX_HOME" not in resolved_agent_env

    class RecordingEnvironment:
        default_user = "agent"

        def __init__(self) -> None:
            self.uploads: list[tuple[Path, str]] = []

        async def upload_file(self, source: Path, target: str) -> None:
            self.uploads.append((Path(source), target))

        async def exec(self, **kwargs: object) -> SimpleNamespace:
            # Harbor 0.25 asks the container who it runs as before making a home.
            asked = "CODEX_RUNTIME_ID" in str(kwargs.get("command"))
            stdout = "\nCODEX_RUNTIME_ID 1000 1000\n" if asked else ""
            return SimpleNamespace(return_code=0, stdout=stdout, stderr="")

    environment = RecordingEnvironment()
    agent = Codex(
        logs_dir=tmp_path / "logs",
        model_name="gpt-5.2",
        extra_env=config["agents"][0]["env"],
    )

    await agent.run("Return the answer.", environment, AgentContext())

    # Harbor 0.25 also uploads the config it renders for the agent's own home, and 0.28
    # the instruction as a private file Codex reads on stdin.
    assert environment.uploads[0] == (selected_path, "/tmp/codex-secrets/auth.json")
    config, instruction = (target for _, target in environment.uploads[1:])
    assert config == "/installed-agent/codex-home/config.toml"
    assert instruction.startswith("/tmp/codex-instruction-")


def test_an_agy_token_lands_as_an_owner_only_file(tmp_path: Path) -> None:
    """Harbor's antigravity-cli agent reads a path too (antigravity_cli.py:183).

    Same shape as the codex case and the same hazard: without this, the only
    way to give `agy` a credential is `AGY_FORCE_AUTH_JSON` falling back to the
    operator's own `~/.gemini/antigravity-cli/antigravity-oauth-token`, which
    runs a contributor's job on somebody else's Antigravity subscription while
    the platform records the contributor's tier.
    """
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    token = "ya29.not-a-real-antigravity-oauth-token"
    spec = _spec(
        credential=env_for(
            CredentialProvider.ANTIGRAVITY,
            CredentialKind.OAUTH_SUBSCRIPTION,
            token,
        )
    )

    child_env = runner._child_env(spec, runner.job_dir(spec.job_id))
    agent_env, verifier_env = runner._credential_channels(
        spec, runner.job_dir(spec.job_id)
    )

    path = Path(agent_env["AGY_AUTH_JSON_PATH"])
    assert path.read_text() == token
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    # The two Harbor resolution controls and both Gemini key names: the first
    # two would redirect the run at the operator's token, and the adapter
    # forwards the latter two from the host os.environ into the container.
    assert {
        "AGY_AUTH_JSON_PATH",
        "AGY_FORCE_AUTH_JSON",
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
    } <= agent_env.unset
    assert "AGY_AUTH_JSON" not in agent_env
    assert verifier_env.env == _JUDGE_SWITCHES
    assert not verifier_env.unset
    assert "AGY_AUTH_JSON_PATH" not in child_env


#: A `grok login` session with the fields GE requires (fake token).
_GROK_SIGN_IN = (
    '{"https://auth.x.ai::test":{"key":"fake-sign-in-token",'
    '"oidc_client_id":"fake-client","oidc_issuer":"https://auth.x.ai"}}'
)


@pytest.mark.parametrize(
    ("module", "name", "provider", "model", "secret", "path_env", "ambient", "placed"),
    [
        pytest.param(
            "antigravity_cli",
            "AntigravityCli",
            CredentialProvider.ANTIGRAVITY,
            "google/gemini-3-pro",
            "ya29.not-a-real-antigravity-oauth-token",
            "AGY_AUTH_JSON_PATH",
            "AGY_FORCE_AUTH_JSON",
            "$HOME/.gemini/antigravity-cli/antigravity-oauth-token",
            id="antigravity-cli",
        ),
        pytest.param(
            "grok_build",
            "GrokBuild",
            CredentialProvider.XAI,
            "xai/grok-4.7",
            _GROK_SIGN_IN,
            "GROK_AUTH_JSON_PATH",
            "XAI_API_KEY",
            "$HOME/.grok/auth.json",
            id="grok-build",
        ),
    ],
)
async def test_pinned_harbor_holds_the_host_sign_in_only_while_a_prompt_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    module: str,
    name: str,
    provider: CredentialProvider,
    model: str,
    secret: str,
    path_env: str,
    ambient: str,
    placed: str,
) -> None:
    """The pinned fork's own adapters prove the path is the right one: setup uploads
    no sign-in, and `run()` places our file for the prompt and removes it after."""
    from harbor.models.agent.context import AgentContext

    from ge_cli_core.harbor.supervisor import _inject_channels

    agent_class = getattr(
        importlib.import_module(f"harbor.agents.installed.{module}"), name
    )
    _stub_harbor_model_parsing(monkeypatch)

    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    spec = _spec(
        credential=env_for(provider, CredentialKind.OAUTH_SUBSCRIPTION, secret)
    )
    agent_channel, _ = runner._credential_channels(spec, runner.job_dir(spec.job_id))
    config: dict[str, Any] = {
        "agents": [
            {
                "env": {
                    # What a hostile contributor would try: point the run at a file
                    # they control, or bring a second sign-in of their own.
                    path_env: "/contributor/wrong-file",
                    ambient: "1",
                }
            }
        ]
    }
    _inject_channels(config, agent_channel, RoleCredentialChannel())
    resolved_agent_env = config["agents"][0]["env"]
    selected_path = Path(resolved_agent_env[path_env])

    # `grok_trial_session` re-dumps a Grok session; agy's token lands verbatim.
    parse = json.loads if module == "grok_build" else str
    assert parse(selected_path.read_text()) == parse(secret)
    assert selected_path != Path("/contributor/wrong-file")
    assert stat.S_IMODE(os.stat(selected_path).st_mode) == 0o600
    assert ambient not in resolved_agent_env

    uploads: list[tuple[Path, str]] = []
    commands: list[str] = []

    class RecordingEnvironment:
        default_user = "agent"

        async def upload_file(self, source: Path, target: str) -> None:
            """Record what would have been copied into the container."""
            uploads.append((Path(source), target))

        async def exec(self, command: str, **_kwargs: object) -> SimpleNamespace:
            """Record the command and report success."""
            commands.append(command)
            return SimpleNamespace(return_code=0, stdout="", stderr="")

    agent = agent_class(
        logs_dir=tmp_path / "logs", model_name=model, extra_env=resolved_agent_env
    )
    environment = RecordingEnvironment()

    await agent.install(environment)
    await agent.configure(environment)
    assert not uploads

    commands.clear()
    await agent.run("PROBE-INSTRUCTION", environment, AgentContext())

    [(source, staged)] = uploads
    assert source == selected_path
    target = PurePosixPath(placed)
    assert re.fullmatch(rf"/tmp/harbor-sign-in-[0-9a-f]{{32}}/{target.name}", staged)
    moved = next(
        i for i, c in enumerate(commands) if f'mv {staged} "{target.parent}/"' in c
    )
    prompted = next(i for i, c in enumerate(commands) if "PROBE-INSTRUCTION" in c)
    removed = next(i for i, c in enumerate(commands) if f'rm -f "{placed}"' in c)
    assert moved < prompted < removed


#: The fields Muse's launcher reads from a `muse login` file (fake token, 2100 expiry).
_MUSE_LOGIN = (
    '{"providers":{"meta":{"mechanism":"oauth",'
    '"access_token":"fake-sign-in-token","expires_at":4102444800}}}'
)


def test_a_muse_sign_in_lands_as_an_owner_only_file(tmp_path: Path) -> None:
    """muse-code reads a sign-in from MUSE_AUTH_JSON_PATH, so the runner writes the
    blob owner-only there and hands the agent no key, base URL or raw blob."""
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    spec = _spec(
        credential=env_for(
            CredentialProvider.META, CredentialKind.OAUTH_SUBSCRIPTION, _MUSE_LOGIN
        )
    )

    child_env = runner._child_env(spec, runner.job_dir(spec.job_id))
    agent_env, verifier_env = runner._credential_channels(
        spec, runner.job_dir(spec.job_id)
    )

    path = Path(agent_env["MUSE_AUTH_JSON_PATH"])
    assert path.read_text() == _MUSE_LOGIN
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    assert {"META_API_KEY", "MUSE_CODE_BASE_URL"} <= agent_env.unset
    assert "MUSE_AUTH_JSON" not in agent_env
    assert verifier_env.env == _JUDGE_SWITCHES
    assert "MUSE_AUTH_JSON_PATH" not in child_env


def _pinned_agent_env(
    tmp_path: Path,
    provider: CredentialProvider,
    sign_in: str,
    contributor_env: dict[str, str],
) -> dict[str, Any]:
    """The agent env our channel hands Harbor for a saved sign-in, laid over the env a
    contributor's own job config named."""
    from ge_cli_core.harbor.supervisor import _inject_channels

    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    spec = _spec(
        credential=env_for(provider, CredentialKind.OAUTH_SUBSCRIPTION, sign_in)
    )
    agent_channel, _ = runner._credential_channels(spec, runner.job_dir(spec.job_id))
    config: dict[str, Any] = {"agents": [{"env": dict(contributor_env)}]}
    _inject_channels(config, agent_channel, RoleCredentialChannel())
    return config["agents"][0]["env"]


def _recording_sandbox(uploads: dict[str, str]) -> Any:
    """A sandbox double whose commands all succeed (printing an agent uid for `id -u`)
    and which records each uploaded file's text by its sandbox path."""
    from unittest.mock import AsyncMock

    async def upload(source: Path, target: str) -> None:
        """Record what the adapter copies into the sandbox, by sandbox path."""
        uploads[str(target)] = Path(source).read_text()

    environment = AsyncMock()
    environment.default_user = None
    environment.exec.return_value = AsyncMock(return_code=0, stdout="1001\n", stderr="")
    environment.upload_file.side_effect = upload
    return environment


def _fail_the_cli(environment: Any, marker: str) -> None:
    """Make the sandbox exit 1 for the command naming *marker*, as a dying CLI does."""
    from unittest.mock import AsyncMock

    passed = environment.exec.return_value

    async def run(**kwargs: Any) -> Any:
        """Fail the CLI's own command; every other command succeeds."""
        failed = AsyncMock(return_code=1, stdout="", stderr="boom")
        return failed if marker in str(kwargs["command"]) else passed

    environment.exec.side_effect = run


def _statements_after(environment: Any, marker: str) -> list[str]:
    """The last shell statement of each command the sandbox ran after the one naming
    *marker*, the CLI's own run."""
    commands = [
        str(call.kwargs["command"]) for call in environment.exec.await_args_list
    ]
    ran = next(i for i, command in enumerate(commands) if marker in command)
    return [command.rsplit("; ", 1)[-1] for command in commands[ran + 1 :]]


# Review finding shown invalid: no file-length rule exists in CLAUDE.md or the lint
# config, and this module held 5,045 lines before the sign-in change; splitting it
# is a refactor of unrelated tests.
async def test_pinned_harbor_muse_code_seeds_the_runner_s_sign_in_file_and_removes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given our channel's env, the pinned adapter passes Harbor's preflight, uploads
    the runner's file as MUSE_AUTH_PATH, and removes it once the CLI ends."""
    from pathlib import PurePosixPath
    from unittest.mock import patch

    from harbor.agents.factory import AgentFactory
    from harbor.agents.installed.muse_code import MuseCode
    from harbor.models.agent.context import AgentContext
    from harbor.models.trial.config import AgentConfig

    _stub_harbor_model_parsing(monkeypatch)

    agent_env = _pinned_agent_env(
        tmp_path,
        CredentialProvider.META,
        _MUSE_LOGIN,
        {
            "MUSE_AUTH_JSON_PATH": "/contributor/auth.json",
            "META_API_KEY": "contributor-key",
        },
    )
    assert "META_API_KEY" not in agent_env
    uploads: dict[str, str] = {}
    environment = _recording_sandbox(uploads)
    # A host META_API_KEY would satisfy the check and win over the file, so none is set.
    with patch.dict(os.environ, clear=True):
        AgentFactory.run_preflight(
            AgentConfig(name="muse-code", model_name="meta/muse-3", env=agent_env)
        )
        agent = MuseCode(
            logs_dir=tmp_path / "logs",
            environment_logs_dir=PurePosixPath("/logs/agent"),
            extra_env=agent_env,
        )
        await agent.run("do the task", environment, AgentContext())

    target = f"{agent._config_home}/muse/auth.json"
    assert uploads[target] == _MUSE_LOGIN
    run = next(
        call
        for call in environment.exec.await_args_list
        if "muse exec" in call.kwargs["command"]
    )
    assert run.kwargs["env"]["MUSE_AUTH_PATH"] == target
    assert "META_API_KEY" not in run.kwargs["env"]
    # The verifier runs in this sandbox, so the sign-in must not outlive the CLI's run.
    assert _statements_after(environment, "muse exec") == [f"rm -f {target}"]


async def test_pinned_harbor_muse_code_removes_the_sign_in_file_when_the_cli_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A muse CLI that exits non-zero still has the runner's sign-in file removed, so
    the verifier in the same sandbox cannot read it."""
    from pathlib import PurePosixPath
    from unittest.mock import patch

    from harbor.agents.installed.muse_code import MuseCode
    from harbor.models.agent.context import AgentContext

    _stub_harbor_model_parsing(monkeypatch)

    agent_env = _pinned_agent_env(
        tmp_path, CredentialProvider.META, _MUSE_LOGIN, {"MUSE_AUTH_JSON_PATH": "/x"}
    )
    uploads: dict[str, str] = {}
    environment = _recording_sandbox(uploads)
    _fail_the_cli(environment, "muse exec")
    with patch.dict(os.environ, clear=True):
        agent = MuseCode(
            logs_dir=tmp_path / "logs",
            environment_logs_dir=PurePosixPath("/logs/agent"),
            extra_env=agent_env,
        )
        with pytest.raises(RuntimeError):
            await agent.run("do the task", environment, AgentContext())

    target = f"{agent._config_home}/muse/auth.json"
    assert uploads[target] == _MUSE_LOGIN
    assert _statements_after(environment, "muse exec") == [f"rm -f {target}"]


_CURSOR_LOGIN = '{"accessToken":"header.payload.signature"}'


async def test_pinned_harbor_cursor_cli_seeds_the_runner_s_login_file_and_removes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given our channel's env, the pinned adapter passes Harbor's preflight with no
    key, seeds the runner's login file, and removes it once cursor-agent ends."""
    from unittest.mock import patch

    from harbor.agents.factory import AgentFactory
    from harbor.agents.installed.cursor_cli import CursorCli
    from harbor.models.agent.context import AgentContext
    from harbor.models.trial.config import AgentConfig

    _stub_harbor_model_parsing(monkeypatch)

    model = "cursor/grok-4.7-high-fast"
    agent_env = _pinned_agent_env(
        tmp_path,
        CredentialProvider.CURSOR,
        _CURSOR_LOGIN,
        {"CURSOR_API_KEY": "contributor-key"},
    )
    assert "CURSOR_API_KEY" not in agent_env
    uploads: dict[str, str] = {}
    environment = _recording_sandbox(uploads)
    with patch.dict(os.environ, clear=True):
        AgentFactory.run_preflight(
            AgentConfig(name="cursor-cli", model_name=model, env=agent_env)
        )
        agent = CursorCli(
            logs_dir=tmp_path / "logs", model_name=model, extra_env=agent_env
        )
        await agent.run("do the task", environment, AgentContext())

    staged = next(path for path, text in uploads.items() if text == _CURSOR_LOGIN)
    commands = [str(c.kwargs["command"]) for c in environment.exec.await_args_list]
    ran = next(i for i, command in enumerate(commands) if "cursor-agent" in command)
    # cursor-agent reads this path, so the staged upload must be moved there, 0600.
    assert any(
        f"mv {staged} " in c
        and '"$HOME/.config/cursor/auth.json"' in c
        and 'chmod 600 "$HOME/.config/cursor/auth.json"' in c
        for c in commands[:ran]
    )
    # The verifier runs in this sandbox, so the login must not outlive the CLI's run.
    assert _statements_after(environment, "cursor-agent") == [
        'rm -f "$HOME/.config/cursor/auth.json"'
    ]


async def test_pinned_harbor_cursor_cli_removes_the_login_file_when_the_cli_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cursor-agent that exits non-zero still has the runner's login file removed,
    so the verifier in the same sandbox cannot read it."""
    from unittest.mock import patch

    from harbor.agents.installed.cursor_cli import CursorCli
    from harbor.models.agent.context import AgentContext

    _stub_harbor_model_parsing(monkeypatch)

    model = "cursor/grok-4.7-high-fast"
    agent_env = _pinned_agent_env(
        tmp_path, CredentialProvider.CURSOR, _CURSOR_LOGIN, {"CURSOR_API_KEY": "x"}
    )
    uploads: dict[str, str] = {}
    environment = _recording_sandbox(uploads)
    _fail_the_cli(environment, "cursor-agent")
    with patch.dict(os.environ, clear=True):
        agent = CursorCli(
            logs_dir=tmp_path / "logs", model_name=model, extra_env=agent_env
        )
        with pytest.raises(RuntimeError):
            await agent.run("do the task", environment, AgentContext())

    assert _CURSOR_LOGIN in uploads.values()
    assert _statements_after(environment, "cursor-agent") == [
        'rm -f "$HOME/.config/cursor/auth.json"'
    ]


def test_the_recorded_tier_follows_what_was_injected(tmp_path: Path) -> None:
    """013's column comes from the spec, never from what a trial claims."""
    assert _spec().credential_source is CredentialSource.UNKNOWN
    assert _spec(credential=_oauth_material()).credential_source is (
        CredentialSource.BYO_OAUTH
    )
    assert _spec(judge_credential=_oauth_material()).credential_source is (
        CredentialSource.BYO_OAUTH
    )


def test_agent_and_judge_credentials_stay_in_their_harbor_channels(
    tmp_path: Path,
) -> None:
    """A contributed verifier cannot interpolate the agent subscription token."""
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    agent_secret = "sk-ant-oat01-" + "A9x_Kd3" * 8
    judge_secret = '{"auth_mode":"chatgpt","tokens":{"refresh_token":"judge"}}'
    spec = _spec(
        credential=env_for(
            CredentialProvider.ANTHROPIC,
            CredentialKind.OAUTH_SUBSCRIPTION,
            agent_secret,
        ),
        judge_credential=env_for(
            CredentialProvider.OPENAI,
            CredentialKind.OAUTH_SUBSCRIPTION,
            judge_secret,
        ),
    )

    child_env = runner._child_env(spec)
    agent_env, verifier_env = runner._credential_channels(
        spec, runner.job_dir(spec.job_id)
    )

    assert not (set(PROVIDER_ENV_SURFACE) & set(child_env))
    assert agent_env.env == {"CLAUDE_CODE_OAUTH_TOKEN": agent_secret}
    assert agent_env.unset == {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_FORCE_OAUTH",
    }
    assert verifier_env["CODEX_AUTH_JSON"] == judge_secret
    assert verifier_env["CODEX_AUTH_JSON_B64"]
    assert "OPENAI_API_KEY" in verifier_env.unset
    assert all(agent_env.env.values())
    assert all(verifier_env.env.values())
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in verifier_env
    assert not (set(agent_env) & set(verifier_env))


async def test_submit_pipes_large_role_credentials_without_argv_or_disk_leakage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = tmp_path / "resolved-role-env.json"
    argv_recorder = tmp_path / "harbor-argv.json"
    stub = tmp_path / "harbor-stub"
    stub.write_text(
        f"""#!{sys.executable}
import json
import pathlib
import sys
import yaml

pathlib.Path({str(argv_recorder)!r}).write_text(json.dumps(sys.argv[1:]))
args = sys.argv[1:]
config_path = pathlib.Path(args[args.index("-c") + 1])
config = yaml.safe_load(config_path.read_text())
pathlib.Path({str(recorder)!r}).write_text(json.dumps({{
    "agent": config["agents"][0].get("env", {{}}),
    "verifier": config.get("verifier", {{}}).get("env", {{}}),
}}))
"""
    )
    stub.chmod(0o755)
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(stub))
    agent_secret = "sk-ant-oat01-" + "A9x_Kd3" * 8
    judge_secret = json.dumps(
        {
            "auth_mode": "chatgpt",
            "tokens": {
                "refresh_token": "judge\n" + "x" * 160_000,
            },
        }
    )
    spec = _spec(
        credential=env_for(
            CredentialProvider.ANTHROPIC,
            CredentialKind.OAUTH_SUBSCRIPTION,
            agent_secret,
        ),
        judge_credential=env_for(
            CredentialProvider.OPENAI,
            CredentialKind.OAUTH_SUBSCRIPTION,
            judge_secret,
        ),
    )
    outer_commands: list[list[str]] = []
    real_popen = subprocess.Popen

    def observed_popen(command: list[str], *args: object, **kwargs: object):
        outer_commands.append(command)
        return real_popen(command, *args, **kwargs)

    monkeypatch.setattr(
        "ge_core.adapters.local_runner.subprocess.Popen", observed_popen
    )

    handle = await _await_terminal(runner, await runner.submit(spec))
    resolved = json.loads(recorder.read_text())
    harbor_argv = json.loads(argv_recorder.read_text())

    assert handle.status is RunStatus.SUCCEEDED
    assert resolved["agent"] == {
        "CLAUDE_CODE_OAUTH_TOKEN": agent_secret,
        **UPDATE_OFF["claude-code"],
    }
    assert resolved["verifier"]["CODEX_AUTH_JSON"] == judge_secret
    assert resolved["verifier"]["CODEX_AUTH_JSON_B64"]
    assert resolved["verifier"]["LITELLM_DROP_PARAMS"] == "true"
    assert all(resolved["agent"].values())
    assert all(resolved["verifier"].values())
    assert agent_secret not in resolved["verifier"].values()
    assert judge_secret not in resolved["agent"].values()
    job_dir = runner.job_dir(spec.job_id)
    assert harbor_argv[:2] == ["run", "-c"]
    runtime_config = Path(harbor_argv[2])
    assert runtime_config.is_absolute()
    assert runtime_config.name == ".runtime-job.yaml"
    assert not runtime_config.parent.resolve().is_relative_to(job_dir.parent.resolve())
    assert not runtime_config.parent.exists()
    assert harbor_argv[3:6] == [
        "--yes",
        "--plugin",
        "ge_harbor_plugin:PlatformEvidencePlugin",
    ]
    assert harbor_argv[6] == "--plugin-kwarg"
    state_name, state_path = harbor_argv[7].split("=", 1)
    assert state_name == "state_path"
    assert Path(state_path).is_dir()
    assert len(outer_commands) == 1
    outer_argv = " ".join(outer_commands[0])
    assert "ge_core.harbor_process" in outer_argv
    assert "--ae" not in outer_commands[0]
    assert "--ve" not in outer_commands[0]
    assert agent_secret not in outer_argv
    assert judge_secret not in outer_argv

    persisted = "\n".join(
        path.read_text(errors="replace")
        for path in (
            job_dir / "job.yaml",
            job_dir / "handle.json",
            job_dir / "harbor.log",
        )
    )
    assert agent_secret not in persisted
    assert judge_secret not in persisted
    assert not (job_dir / ".runtime-job.yaml").exists()
    assert not (job_dir / "secrets" / "agent-channel.json").exists()
    assert not (job_dir / "secrets" / "verifier-channel.json").exists()


async def test_supervisor_kill_before_child_exit_cannot_claim_recovery(
    tmp_path: Path,
) -> None:
    ready = tmp_path / "harbor.ready"
    marker = tmp_path / "agent-attempts"
    harbor = tmp_path / "harbor"
    harbor.write_text(
        f"""#!{sys.executable}
import pathlib
import sys
import time
args = sys.argv[1:]
pathlib.Path(args[args.index("-c") + 1]).read_bytes()
with pathlib.Path({str(marker)!r}).open("a") as stream:
    stream.write("x")
pathlib.Path({str(ready)!r}).write_text("ready")
time.sleep(60)
"""
    )
    harbor.chmod(0o755)
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(harbor))
    spec = _spec()
    handle = await runner.submit(spec)
    assert handle.external_ref is not None
    supervisor_pid = int(handle.external_ref)
    runtime_path = runner.job_dir(spec.job_id) / "runtime.json"

    try:
        deadline = asyncio.get_running_loop().time() + 5
        while not ready.exists():
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)
        os.kill(supervisor_pid, signal.SIGKILL)
        _await_killed(supervisor_pid)
        assert signal_runtime(runtime_path, signal.SIGKILL)
        deadline = asyncio.get_running_loop().time() + 5
        while probe_runtime_state(runtime_path) is not RuntimeState.INACTIVE:
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)

        terminal = await _await_terminal(runner, handle)

        assert terminal.status is RunStatus.FAILED
        assert marker.read_text() == "x"
        [state_dir] = (runner.job_dir(spec.job_id) / "evidence").iterdir()
        assert not (state_dir / "child-exit.json").exists()
        assert not (state_dir / "receipt.json").exists()
    finally:
        signal_runtime(runtime_path, signal.SIGKILL)
        with contextlib.suppress(ChildProcessError, ProcessLookupError):
            os.waitpid(supervisor_pid, 0)


async def test_forwarded_graceful_sigterm_never_seals_child_exit_proof(
    tmp_path: Path,
) -> None:
    ready = tmp_path / "graceful.ready"
    harbor = tmp_path / "graceful-harbor"
    harbor.write_text(
        f"""#!{sys.executable}
import pathlib
import signal
import sys
import time
stopping = False
def stop(_signum, _frame):
    global stopping
    stopping = True
signal.signal(signal.SIGTERM, stop)
args = sys.argv[1:]
pathlib.Path(args[args.index("-c") + 1]).read_bytes()
pathlib.Path({str(ready)!r}).write_text("ready")
while not stopping:
    time.sleep(0.01)
"""
    )
    harbor.chmod(0o755)
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(harbor))
    spec = _spec()
    handle = await runner.submit(spec)

    deadline = asyncio.get_running_loop().time() + 5
    while not ready.exists():
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.01)
    cancelled = await runner.cancel(handle)

    assert cancelled.status is RunStatus.CANCELLED
    assert (runner.job_dir(spec.job_id) / "exit_code").read_text() == str(
        128 + signal.SIGTERM
    )
    [state_dir] = (runner.job_dir(spec.job_id) / "evidence").iterdir()
    assert not (state_dir / "child-exit.json").exists()
    assert not (state_dir / "receipt.json").exists()


async def test_supervisor_publishes_runtime_bound_child_exit_before_status(
    tmp_path: Path,
) -> None:
    harbor = _write_success_harbor(tmp_path / "harbor")
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(harbor))
    spec = _spec()

    terminal = await _await_terminal(runner, await runner.submit(spec))

    assert terminal.status is RunStatus.SUCCEEDED
    [state_dir] = (runner.job_dir(spec.job_id) / "evidence").iterdir()
    proof_path = state_dir / "child-exit.json"
    proof = json.loads(proof_path.read_text())
    assert proof == {
        "format": "ge-harbor-child-exit-v1",
        "platform_job_id": str(spec.job_id),
        "run_id": proof["run_id"],
        "pid": proof["pid"],
        "pgid": proof["pid"],
        "start_identity": proof["start_identity"],
        "exit_code": 0,
        "terminal": True,
    }
    UUID(proof["run_id"])
    assert isinstance(proof["pid"], int) and proof["pid"] > 0
    assert isinstance(proof["start_identity"], str) and proof["start_identity"]
    assert stat.S_IMODE(proof_path.stat().st_mode) == 0o600
    assert not (state_dir / "receipt.json").exists()
    handoff_path = runner.job_dir(spec.job_id) / ".evidence-state.json"
    handoff = json.loads(handoff_path.read_text())
    assert handoff == {
        "format": "ge-harbor-state-handoff-v1",
        "platform_job_id": str(spec.job_id),
        "launch_nonce": proof["run_id"],
        "state_name": state_dir.name,
        "state_device": state_dir.stat().st_dev,
        "state_inode": state_dir.stat().st_ino,
    }
    metadata = handoff_path.lstat()
    assert stat.S_ISREG(metadata.st_mode)
    assert metadata.st_uid == os.geteuid()
    assert metadata.st_nlink == 1
    assert stat.S_IMODE(metadata.st_mode) == 0o600


async def test_unsignalled_large_config_broken_pipe_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unread config pipe raises BrokenPipeError and fails the job closed."""
    handle, job_dir, signalled, _ = await _run_broken_pipe_supervisor(
        tmp_path, monkeypatch
    )

    assert signalled == [signal.SIGTERM]
    assert handle.status is RunStatus.FAILED
    assert (job_dir / "exit_code").read_text() == "1"
    assert "BrokenPipeError" in (job_dir / "harbor.log").read_text()
    assert not (job_dir / ".runtime-job.yaml").exists()


def test_signal_after_observed_child_exit_does_not_rewrite_success() -> None:
    """A real signal pending after wait succeeds is not retroactive cancellation."""
    from ge_cli_core.harbor.supervisor import _final_exit_code, _poll_process

    received_signal: int | None = None

    def record_signal(signum: int, _frame: object) -> None:
        nonlocal received_signal
        received_signal = signum

    class ExitedProcess:
        def wait(self, *, timeout: float) -> int:
            assert timeout > 0
            return 0

    previous_handler = signal.signal(signal.SIGTERM, record_signal)
    try:
        code, child_exit_observed = _poll_process(ExitedProcess())  # type: ignore[arg-type]
        os.kill(os.getpid(), signal.SIGTERM)
    finally:
        signal.signal(signal.SIGTERM, previous_handler)

    assert received_signal == signal.SIGTERM
    assert child_exit_observed is True
    assert code == 0
    assert (
        _final_exit_code(
            code,
            received_signal=received_signal,
            child_exit_observed=child_exit_observed,
        )
        == 0
    )
    assert (
        _final_exit_code(
            1,
            received_signal=signal.SIGTERM,
            child_exit_observed=False,
        )
        == 128 + signal.SIGTERM
    )
    assert (
        _final_exit_code(
            1,
            received_signal=signal.SIGTERM,
            child_exit_observed=True,
        )
        == 1
    )


def test_signal_pending_during_wait_does_not_authorize_child_exit() -> None:
    probe = subprocess.run(
        (
            sys.executable,
            "-c",
            textwrap.dedent(
                """
                import json
                import os
                import signal

                from ge_cli_core.harbor.supervisor import _poll_process

                received_signal = None

                def record_signal(signum, _frame):
                    global received_signal
                    received_signal = signum

                class RacingProcess:
                    def wait(self, *, timeout):
                        assert timeout > 0
                        os.kill(os.getpid(), signal.SIGTERM)
                        return 0

                previous_handler = signal.signal(signal.SIGTERM, record_signal)
                try:
                    code, child_exit_observed = _poll_process(RacingProcess())
                finally:
                    signal.signal(signal.SIGTERM, previous_handler)

                print(json.dumps({
                    "received_signal": received_signal,
                    "code": code,
                    "child_exit_observed": child_exit_observed,
                }))
                """
            ),
        ),
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )

    assert probe.returncode == 0, probe.stderr
    assert json.loads(probe.stdout) == {
        "received_signal": signal.SIGTERM,
        "code": 0,
        "child_exit_observed": False,
    }


@pytest.mark.parametrize("launch_fails", [False, True])
def test_ephemeral_supervisor_runs_without_worker_runtime_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launch_fails: bool
) -> None:
    """The ephemeral supervisor reads its pipe outside the runner's watched tree."""
    from ge_core.harbor_process import main

    runner_root = tmp_path / "runner"
    job_dir = runner_root / "job"
    job_dir.mkdir(parents=True)
    config = job_dir / "job.yaml"
    config.write_text(yaml.safe_dump({"agents": [{"name": "oracle"}]}))
    channel = tmp_path / "verifier-channel.json"
    channel.write_text(
        json.dumps({"env": {"REWARDKIT_MODEL": "test-model"}, "unset": []})
    )
    runtime_config = job_dir / ".runtime-job.yaml"
    log = tmp_path / "harbor.log"
    exit_code = tmp_path / "exit_code"
    observed_config = tmp_path / "observed-config.json"
    harbor = tmp_path / "harbor"
    harbor.write_text(
        f"""#!{sys.executable}
import json
import pathlib
import sys
import yaml

args = sys.argv[1:]
config_path = pathlib.Path(args[args.index("-c") + 1])
config = yaml.safe_load(config_path.read_text())
pathlib.Path({str(observed_config)!r}).write_text(json.dumps(config))
"""
    )
    harbor.chmod(0o755)
    observed_links: list[tuple[Path, int, bool]] = []
    real_popen = subprocess.Popen

    def observe_popen(command: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        """Record the live link and its directory permissions at child launch."""
        link = Path(command[command.index("-c") + 1])
        observed_links.append(
            (link, stat.S_IMODE(link.parent.stat().st_mode), link.is_symlink())
        )
        if launch_fails:
            raise OSError("stub launch failed")
        return real_popen(command, **kwargs)

    monkeypatch.setattr("ge_cli_core.harbor.supervisor.subprocess.Popen", observe_popen)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ge_core.harbor_process",
            "--harbor-bin",
            str(harbor),
            "--config",
            str(config),
            "--verifier-channel",
            str(channel),
            "--runtime-config",
            str(runtime_config),
            "--ephemeral",
            "--log",
            str(log),
            "--exit-code",
            str(exit_code),
        ],
    )

    assert main() == 0
    assert exit_code.read_text() == ("1" if launch_fails else "0")
    assert not channel.exists()
    assert len(observed_links) == 1
    link, mode, is_symlink = observed_links[0]
    assert not link.parent.resolve().is_relative_to(runner_root.resolve())
    assert link.suffix == ".yaml"
    assert mode == 0o700
    assert is_symlink
    assert not link.parent.exists()
    if not launch_fails:
        assert json.loads(observed_config.read_text()) == {
            "agents": [{"name": "oracle"}],
            "verifier": {"env": {"REWARDKIT_MODEL": "test-model"}},
        }


def test_supervisor_publishes_launch_intent_before_wrapper_popen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The durable launch publishes intent and passes the private pipe link."""
    from ge_core.harbor_process import main
    from ge_core.harbor_runtime import write_launch_intent

    config = tmp_path / "job.yaml"
    config.write_text(yaml.safe_dump({"agents": [{"name": "nop"}]}))
    runtime_config = tmp_path / ".runtime-job.yaml"
    runtime_state = tmp_path / "runtime.json"
    log = tmp_path / "harbor.log"
    exit_code = tmp_path / "exit_code"
    recovery_handle = tmp_path / "handle.json"
    job_id = uuid4()
    output_dir = tmp_path / "jobs" / str(job_id)
    run_id = str(uuid4())
    state_at_popen: list[RuntimeState] = []
    links_at_popen: list[Path] = []
    real_popen = subprocess.Popen
    write_launch_intent(runtime_state, run_id)

    def observe_popen(command: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        """Observe the published intent and link before starting the child."""
        state_at_popen.append(probe_runtime_state(runtime_state))
        assert stat.S_IMODE(runtime_state.stat().st_mode) == 0o600
        assert run_id in runtime_state.read_text()
        link = Path(command[command.index("-c") + 1])
        assert link.is_symlink()
        assert stat.S_IMODE(link.parent.stat().st_mode) == 0o700
        links_at_popen.append(link)
        read_fd = kwargs["pass_fds"][0]
        return real_popen(
            ["/bin/cat", f"/dev/fd/{read_fd}"],
            **kwargs,
        )

    monkeypatch.setattr("ge_cli_core.harbor.supervisor.subprocess.Popen", observe_popen)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ge_core.harbor_process",
            "--harbor-bin",
            "/usr/bin/true",
            "--config",
            str(config),
            "--runtime-config",
            str(runtime_config),
            "--runtime-state",
            str(runtime_state),
            "--runtime-id",
            run_id,
            "--job-id",
            str(job_id),
            "--recovery-handle",
            str(recovery_handle),
            "--output-dir",
            str(output_dir),
            "--log",
            str(log),
            "--exit-code",
            str(exit_code),
            "--plugin",
            "ge_harbor_plugin:PlatformEvidencePlugin",
            "--plugin-state",
            str(tmp_path),
        ],
    )

    assert main() == 0
    assert state_at_popen == [RuntimeState.UNKNOWN]
    assert len(links_at_popen) == 1
    assert (
        not links_at_popen[0].parent.resolve().is_relative_to(tmp_path.parent.resolve())
    )
    assert not links_at_popen[0].parent.exists()
    recovered = RunHandle.model_validate_json(recovery_handle.read_text())
    assert recovered.job_id == job_id
    assert recovered.output_dir == output_dir
    assert recovered.launch_nonce == run_id
    assert recovered.supervisor_start_identity == process_start_identity(os.getpid())
    assert stat.S_IMODE(recovery_handle.stat().st_mode) == 0o600


async def test_signal_racing_large_config_broken_pipe_is_authoritative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation wins even after the write error path starts handling."""
    terminal, job_dir, signalled, signal_delivered = await _run_broken_pipe_supervisor(
        tmp_path, monkeypatch, deliver_sigterm_on_failure_log=True
    )

    assert signal_delivered
    assert signalled == [signal.SIGTERM]
    assert terminal.status is RunStatus.FAILED
    assert (job_dir / "exit_code").read_text() == str(128 + signal.SIGTERM)
    assert "BrokenPipeError" in (job_dir / "harbor.log").read_text()
    assert not (job_dir / ".runtime-job.yaml").exists()


async def test_small_config_remains_openable_when_harbor_delays_its_read(
    tmp_path: Path,
) -> None:
    """A completed pipe write does not mean Harbor has opened the symlink."""
    recorder = tmp_path / "delayed-config.json"
    stub = tmp_path / "delayed-harbor"
    stub.write_text(
        f"""#!{sys.executable}
import json
import pathlib
import sys
import time
import yaml

time.sleep(0.25)
args = sys.argv[1:]
config_path = pathlib.Path(args[args.index("-c") + 1])
config = yaml.safe_load(config_path.read_text())
pathlib.Path({str(recorder)!r}).write_text(json.dumps(config))
"""
    )
    stub.chmod(0o755)
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(stub))
    spec = _spec()

    handle = await _await_terminal(runner, await runner.submit(spec))

    assert handle.status is RunStatus.SUCCEEDED
    assert not (runner.job_dir(spec.job_id) / "runtime.json").exists()
    assert json.loads(recorder.read_text())["job_name"] == str(spec.job_id)
    assert not (runner.job_dir(spec.job_id) / ".runtime-job.yaml").exists()


def test_pinned_harbor_accepts_rendered_environment_and_role_env(
    tmp_path: Path,
) -> None:
    """Exercise the exact Harbor 0.21 model that writes ``config.json``."""
    from harbor.models.job.config import JobConfig

    from ge_cli_core.harbor.supervisor import _inject_channels

    agent_secret = "sk-ant-oat01-" + "A9x_Kd3" * 8
    judge_secret = '{"auth_mode":"chatgpt","tokens":{"refresh_token":"judge"}}'
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    config: dict[str, Any] = runner._render_config(_spec())

    _inject_channels(
        config,
        RoleCredentialChannel(env={"CLAUDE_CODE_OAUTH_TOKEN": agent_secret}),
        RoleCredentialChannel(env={"CODEX_AUTH_JSON": judge_secret}),
    )
    parsed = JobConfig.model_validate(config)

    assert parsed.agents[0].env == {"CLAUDE_CODE_OAUTH_TOKEN": agent_secret}
    assert parsed.verifier.env == {"CODEX_AUTH_JSON": judge_secret}
    assert parsed.environment.type is not None
    assert parsed.environment.type.value == "docker"
    persisted = parsed.model_dump_json(indent=2)
    assert agent_secret not in persisted
    assert judge_secret not in persisted


def test_a_docker_job_with_frozen_images_runs_the_pinned_environment(
    tmp_path: Path,
) -> None:
    """The submit-time alias map reaches Harbor as the runner's own environment
    kwargs; nothing the job config carries can replace it."""
    frozen = {"oven/bun:1.2.15-debian": "docker.io/oven/bun@sha256:" + "fd" * 32}
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    rendered = runner._render_config(
        _spec(
            environment_kwargs={"images": frozen},
            harbor_job_config={
                "agents": [{"name": "nop"}],
                "environment": {"kwargs": {"frozen_images": {"x": "hostile"}}},
            },
        )
    )

    environment = rendered["environment"]
    assert environment["import_path"] == (
        "ge_core.harbor.pinned_environment:PinnedDockerEnvironment"
    )
    assert environment["kwargs"] == {
        "frozen_images": frozen,
        "enable_ssh": False,
        "requested_docker_stream": False,
        "auto_mounting": True,
    }


def test_a_docker_job_whose_images_are_all_digests_uses_guarded_environment(
    tmp_path: Path,
) -> None:
    """Digest-only images need no pin overlay but still use the Compose guard."""
    pinned = "docker.io/oven/bun@sha256:" + "fd" * 32
    alias = {"oven/bun:1": "docker.io/oven/bun@sha256:" + "ab" * 32}
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")

    plain = runner._render_config(
        _spec(environment_kwargs={"images": {pinned: pinned}})
    )
    mixed = runner._render_config(
        _spec(environment_kwargs={"images": {pinned: pinned} | alias})
    )

    assert plain["environment"]["import_path"] == (
        "ge_core.harbor.guarded_environment:GuardedDockerEnvironment"
    )
    assert mixed["environment"]["kwargs"] == {
        "frozen_images": alias,
        "enable_ssh": False,
        "requested_docker_stream": False,
        "auto_mounting": True,
    }


def test_a_docker_job_that_froze_nothing_uses_guarded_environment(
    tmp_path: Path,
) -> None:
    """Plain Docker jobs validate authored Compose before starting Harbor."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    rendered = runner._render_config(_spec())
    assert rendered["environment"]["import_path"] == (
        "ge_core.harbor.guarded_environment:GuardedDockerEnvironment"
    )


def test_pinned_harbor_provider_selects_guarded_import_and_keeps_resources(
    tmp_path: Path,
) -> None:
    """The enforced provider wins while Harbor retains task and job resources."""
    from harbor.environments.factory import EnvironmentFactory
    from harbor.models.environment_type import EnvironmentType
    from harbor.models.job.config import JobConfig
    from harbor.models.task.config import EnvironmentConfig as TaskEnvironmentConfig

    class RecordingEnvironmentFactory(EnvironmentFactory):
        @classmethod
        def create_environment_from_import_path(cls, *args: Any, **kwargs: Any) -> Any:
            """Capture the trusted environment import chosen by the runner."""
            return {"import_path": args[0], **kwargs}

        @classmethod
        def create_environment(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return kwargs

    task_environment = TaskEnvironmentConfig(
        cpus=6,
        memory_mb=12_288,
        storage_mb=50_000,
        gpus=1,
    )
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    rendered = runner._render_config(
        _spec(
            harbor_job_config={
                "agents": [{"name": "nop"}],
                "environment": {
                    "type": "gke",
                    "import_path": "hostile.module:Environment",
                    "force_build": True,
                    "delete": False,
                    "override_gpus": 2,
                    "kwargs": {"platform_option": "kept"},
                },
            }
        )
    )
    parsed = JobConfig.model_validate(rendered)

    selected = RecordingEnvironmentFactory.create_environment_from_config(
        config=parsed.environment,
        environment_dir=tmp_path,
        environment_name="resource-probe",
        session_id="resource-probe__env",
        trial_paths=object(),
        task_env_config=task_environment,
    )

    assert parsed.environment.type is EnvironmentType.DOCKER
    assert parsed.environment.import_path == (
        "ge_core.harbor.guarded_environment:GuardedDockerEnvironment"
    )
    assert parsed.environment.force_build is True
    assert parsed.environment.delete is False
    assert selected["import_path"] == parsed.environment.import_path
    assert selected["override_gpus"] == 2
    assert selected["platform_option"] == "kept"
    assert selected["task_env_config"] is task_environment
    assert task_environment.cpus == 6
    assert task_environment.memory_mb == 12_288
    assert task_environment.storage_mb == 50_000
    assert task_environment.gpus == 1


def test_empty_role_channels_leave_the_job_config_byte_shape_unchanged() -> None:
    from ge_cli_core.harbor.supervisor import _inject_channels

    config: dict[str, Any] = {
        "tasks": [{"path": "/task"}],
        "agents": [{"name": "nop"}],
        "verifier": {"mode": "separate"},
    }
    original = json.dumps(config, separators=(",", ":"))

    _inject_channels(config, RoleCredentialChannel(), RoleCredentialChannel())

    assert json.dumps(config, separators=(",", ":")) == original


def test_verifier_only_channel_does_not_require_or_inject_agents() -> None:
    from ge_cli_core.harbor.supervisor import _inject_channels

    config: dict[str, Any] = {}

    _inject_channels(
        config,
        RoleCredentialChannel(),
        RoleCredentialChannel(env={"OPENAI_API_KEY": "judge-key"}),
    )

    assert config == {"verifier": {"env": {"OPENAI_API_KEY": "judge-key"}}}


def test_role_unsets_override_contributed_verifier_auth_literals(
    tmp_path: Path,
) -> None:
    from ge_cli_core.harbor.supervisor import _inject_channels

    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    selected = "sk-ant-oat01-" + "selected" * 8
    spec = _spec(
        judge_credential=env_for(
            CredentialProvider.ANTHROPIC,
            CredentialKind.OAUTH_SUBSCRIPTION,
            selected,
        )
    )
    _, verifier_env = runner._credential_channels(spec, runner.job_dir(spec.job_id))
    config: dict[str, Any] = {
        "verifier": {
            "env": {
                "ANTHROPIC_API_KEY": "contributor-api-key",
                "ANTHROPIC_AUTH_TOKEN": "contributor-auth-token",
                "CLAUDE_FORCE_OAUTH": "contributor-force-value",
            }
        }
    }

    _inject_channels(config, RoleCredentialChannel(), verifier_env)

    assert config["verifier"]["env"] == {
        "CLAUDE_CODE_OAUTH_TOKEN": selected,
        **_JUDGE_SWITCHES,
    }
    assert all(config["verifier"]["env"].values())


def test_host_secrets_are_not_inherited_by_harbor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The inherited layer is an allowlist, not a growing denylist."""
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-host-secret-never-for-a-task")
    monkeypatch.setenv("GITHUB_TOKEN", "github-host-token-never-for-a-task")
    monkeypatch.setenv(
        "GE_API_DATABASE_URL", "postgresql://ge:database-password@localhost/ge"
    )
    monkeypatch.setenv("SSH_AUTH_SOCK", "/private/tmp/operator-agent.sock")
    for name in PROVIDER_ENV_SURFACE:
        monkeypatch.setenv(name, f"operator-provider-value-for-{name}")
    for name in DOCKER_CLIENT_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)

    env = LocalHarborRunner(tmp_path, harbor_bin="true")._child_env(_spec())

    assert env == {"PATH": "/usr/bin:/bin"}


@pytest.mark.parametrize(
    "extra_env",
    [
        {"REWARDKIT_MODEL": "haiku"},
        {"REWARDKIT_JUDGE": "claude-code", "REWARDKIT_MODEL": "haiku"},
        {"REWARDKIT_JUDGE": "codex", "REWARDKIT_MODEL": "some-future-model"},
    ],
)
def test_selector_values_are_injected_as_given_not_re_reviewed(
    tmp_path: Path, extra_env: dict[str, str]
) -> None:
    """Values are reviewed once at submit; a runner image must never lag the
    API's table (2026-09-03: a pinned VM image refused REWARDKIT_MODEL=haiku)."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    env = runner._child_env(_spec(extra_env=extra_env))

    for name, value in extra_env.items():
        assert env[name] == value


def test_allowed_model_selector_is_consumed_by_pinned_rewardkit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise RewardKit's real selector lookup, not our spelling alone."""
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    child_env = runner._child_env(
        _spec(
            extra_env={
                "REWARDKIT_JUDGE": "codex",
                "REWARDKIT_MODEL": "gpt-5.2",
            }
        )
    )

    assert child_env["REWARDKIT_JUDGE"] == "codex"
    assert child_env["REWARDKIT_MODEL"] == "gpt-5.2"
    monkeypatch.setenv("REWARDKIT_JUDGE", child_env["REWARDKIT_JUDGE"])
    monkeypatch.setenv("REWARDKIT_MODEL", child_env["REWARDKIT_MODEL"])
    with _without_litellm_import():
        from rewardkit.models import AgentJudge, JudgeConfig
        from rewardkit.runner import _build_judge_from_toml

        # RewardKit 0.2 validates a judge TOML into JudgeConfig before building it.
        judge = _build_judge_from_toml(
            JudgeConfig(judge="codex", model="rubric/model-that-must-be-overridden")
        )

        assert isinstance(judge, AgentJudge)
        assert judge.model == "gpt-5.2"


@pytest.mark.parametrize(
    "name",
    [
        "PATH",
        "LD_PRELOAD",
        "LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
        "PYTHONPATH",
        "HOME",
        "DOCKER_HOST",
        "DOCKER_CONFIG",
        "HTTPS_PROXY",
        "BASH_ENV",
        "SSL_CERT_FILE",
        "PGPASSWORD",
        "PGPASSFILE",
        "KUBECONFIG",
        "AWS_SHARED_CREDENTIALS_FILE",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GITHUB_PAT",
        "NETRC",
        "HARMLESS_NAME",
        "RK_MODEL",
    ],
)
def test_extra_env_refuses_every_non_selector_name(tmp_path: Path, name: str) -> None:
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    value = "opaque-value-that-does-not-look-like-a-token"

    with pytest.raises(UnsafeJobEnvironment, match=name) as excinfo:
        runner._child_env(_spec(extra_env={name: value}))

    assert value not in str(excinfo.value)


async def test_harbor_binary_and_bootstrap_path_are_pinned_after_first_submit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trusted_dir = tmp_path / "trusted-bin"
    hostile_dir = tmp_path / "uploaded-bundle" / "bin"
    trusted_dir.mkdir()
    hostile_dir.mkdir(parents=True)
    trusted_marker = tmp_path / "trusted-ran"
    hostile_marker = tmp_path / "hostile-ran"
    _write_success_harbor(trusted_dir / "harbor", marker=trusted_marker)
    _write_success_harbor(hostile_dir / "harbor", marker=hostile_marker)

    monkeypatch.setenv("PATH", f"{trusted_dir}:/usr/bin:/bin")
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin="harbor")

    first = await _await_terminal(runner, await runner.submit(_spec()))
    # Model a contributor-controlled bundle becoming predictable after the
    # first worker submission froze its trusted runtime.
    monkeypatch.setenv("PATH", str(hostile_dir))
    second = await _await_terminal(runner, await runner.submit(_spec()))

    assert first.status is RunStatus.SUCCEEDED
    assert second.status is RunStatus.SUCCEEDED
    assert trusted_marker.read_text() == "xx"
    assert not hostile_marker.exists()


async def test_first_submit_pins_the_real_target_not_a_retargetable_symlink(
    tmp_path: Path,
) -> None:
    trusted_marker = tmp_path / "trusted-ran"
    hostile_marker = tmp_path / "hostile-ran"
    trusted = _write_success_harbor(tmp_path / "trusted-harbor", marker=trusted_marker)
    hostile = _write_success_harbor(tmp_path / "hostile-harbor", marker=hostile_marker)
    configured = tmp_path / "configured-harbor"
    configured.symlink_to(trusted)
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(configured))

    first = await _await_terminal(runner, await runner.submit(_spec()))
    configured.unlink()
    configured.symlink_to(hostile)
    second = await _await_terminal(runner, await runner.submit(_spec()))

    assert first.status is RunStatus.SUCCEEDED
    assert second.status is RunStatus.SUCCEEDED
    assert trusted_marker.read_text() == "xx"
    assert not hostile_marker.exists()


def test_extra_env_cannot_bypass_the_vault_with_a_provider_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the platform-key and vault layers may introduce credentials."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-inherited")
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    with pytest.raises(ValueError, match="ANTHROPIC_API_KEY") as excinfo:
        runner._child_env(
            _spec(extra_env={"ANTHROPIC_API_KEY": "sk-ant-chosen-secret"})
        )

    assert "sk-ant-chosen-secret" not in str(excinfo.value)


def test_the_approved_judge_selectors_are_registered_rewardkit_backends() -> None:
    """The registry is measured against the pinned RewardKit, not asserted.

    `REWARDKIT_JUDGE` reaches a host-side consumer, so a value with no backend
    behind it is an unreviewed process-control string. Reading the live
    registry is also what catches the failure this pin actually had: a fork
    rebase that drops the agy patch leaves `agy` admissible here and absent
    there, and grading would be the first thing to notice.
    """
    with _without_litellm_import():
        from rewardkit import agents

        assert JOB_ENV_SELECTOR_VALUES["REWARDKIT_JUDGE"] <= agents.known_agents()
        assert "agy" in JOB_ENV_SELECTOR_VALUES["REWARDKIT_JUDGE"]


def test_the_agy_judge_selector_is_accepted_without_a_model_override(
    tmp_path: Path,
) -> None:
    """Model-less `agy` stays valid at the runner; pairings are the API's to review."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    env = runner._child_env(_spec(extra_env={"REWARDKIT_JUDGE": "agy"}))
    assert env["REWARDKIT_JUDGE"] == "agy"


def test_every_judge_backend_takes_its_reviewed_models(tmp_path: Path) -> None:
    """All judges are chooseable (principal, 2026-08-27) — per-backend values.

    An effort-tiered agy slug carries its measured `AGY_MODEL_EFFORT`; an
    effort-free slug refuses the flag; claude-code takes the probed CLI
    ids/aliases.
    """
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    env = runner._child_env(
        _spec(
            extra_env={
                "REWARDKIT_JUDGE": "codex",
                "REWARDKIT_MODEL": "gpt-5.6-sol",
                "CODEX_MODEL_EFFORT": "ultra",
            }
        )
    )
    assert env["REWARDKIT_MODEL"] == "gpt-5.6-sol"
    assert env["CODEX_MODEL_EFFORT"] == "ultra"

    env = runner._child_env(
        _spec(
            extra_env={
                "REWARDKIT_JUDGE": "agy",
                "REWARDKIT_MODEL": "gemini-3.7-flash-high",
                "AGY_MODEL_EFFORT": "high",
            }
        )
    )
    assert env["REWARDKIT_MODEL"] == "gemini-3.7-flash-high"
    assert env["AGY_MODEL_EFFORT"] == "high"

    env = runner._child_env(
        _spec(
            extra_env={
                "REWARDKIT_JUDGE": "claude-code",
                "REWARDKIT_MODEL": "claude-opus-4-6",
            }
        )
    )
    assert env["REWARDKIT_JUDGE"] == "claude-code"
    assert env["REWARDKIT_MODEL"] == "claude-opus-4-6"


def test_an_openrouter_route_is_a_reviewed_provider_llm_judge(
    tmp_path: Path,
) -> None:
    """`openrouter/<vendor>/<model>` reaches rewardkit's LLMJudge (litellm
    routing, the pinned default's own consumer) -- admitted by shape, since
    the provider catalog rotates and cannot be frozen."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    env = runner._child_env(
        _spec(extra_env={"REWARDKIT_JUDGE": "openrouter/x-ai/grok-4"})
    )
    assert env["REWARDKIT_JUDGE"] == "openrouter/x-ai/grok-4"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("REWARDKIT_MODEL", "ghp_" + "c" * 36),
        ("REWARDKIT_MODEL", "AKIAIOSFODNN7EXAMPLE"),
        ("REWARDKIT_MODEL", "Bearer " + "f" * 40),
        ("REWARDKIT_MODEL", _PRIVATE_KEY),
        # Python `$` admits a trailing newline the DB CHECK refuses; fullmatch
        # keeps the app and database anchors in agreement (Devin, PR 101).
        ("REWARDKIT_MODEL", "gpt-5.6\n"),
        ("REWARDKIT_JUDGE", "openrouter/openai/gpt-5.6\n"),
    ],
)
def test_extra_env_refuses_credential_shaped_values_under_an_allowed_name(
    tmp_path: Path, name: str, value: str
) -> None:
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    with pytest.raises(ValueError, match=name) as excinfo:
        runner._child_env(_spec(extra_env={name: value}))

    assert value not in str(excinfo.value)


def test_shape_helpers_refuse_trailing_newlines() -> None:
    from ge_cli_core.models.job_env import (
        is_codex_judge_model,
        is_openrouter_judge_route,
    )

    assert not is_codex_judge_model("gpt-5.6\n")
    assert not is_openrouter_judge_route("openrouter/openai/gpt-5.6\n")


def _write_interpolation_probe(tmp_path: Path) -> tuple[Path, Path]:
    """A Harbor stand-in for its preflight-then-execute environment contract."""
    marker = tmp_path / "task-executed"
    script = tmp_path / "interpolation-probe.py"
    script.write_text(
        textwrap.dedent(
            f"""\
            import os
            import pathlib
            import re
            import sys
            import tomllib
            import yaml

            args = sys.argv[1:]
            config_path = pathlib.Path(args[args.index("-c") + 1])
            config = yaml.safe_load(config_path.read_text())
            task_root = pathlib.Path(config["tasks"][0]["path"])
            task = tomllib.loads((task_root / "task.toml").read_text())
            values = [
                *task["environment"]["env"].values(),
                *task["verifier"]["env"].values(),
            ]
            required = [
                match.group(1)
                for value in values
                if (match := re.fullmatch(r"\\$\\{{([^}}:]+)\\}}", value))
            ]
            missing = [name for name in required if name not in os.environ]
            if missing:
                message = "Missing environment variables: " + ", ".join(missing)
                print(message, file=sys.stderr)
                raise SystemExit(1)

            pathlib.Path({str(marker)!r}).write_text(
                "\\n".join(os.environ[name] for name in required)
            )
            """
        )
    )
    binary = tmp_path / "harbor-probe"
    binary.write_text(f'#!/bin/sh\nexec {sys.executable} {script} "$@"\n')
    binary.chmod(0o755)
    return binary, marker


async def test_a_bundle_cannot_resolve_an_ambient_host_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Agent, verifier, and MCP interpolation all see the same safe boundary."""
    secrets = {
        "AWS_SECRET_ACCESS_KEY": "aws-secret-value-must-not-reach-agent",
        "GITHUB_TOKEN": "github-secret-value-must-not-reach-verifier",
        "GE_API_DATABASE_URL": "postgresql://ge:secret@localhost/platform",
    }
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)

    # `[environment.env]` feeds the agent container and its stdio MCP servers;
    # `[verifier.env]` feeds grading. The probe models Harbor's real preflight:
    # resolve the referenced host names, or exit before task execution.
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "task.toml").write_text(
        """schema_version = "1.4"

[task]
name = "ge/env-probe"
version = "1.0.0"
description = "Environment boundary probe"
authors = []
keywords = []

[metadata]

[environment]
mcp_servers = [{ name = "probe", transport = "stdio", command = "true" }]

[environment.env]
AGENT_SECRET = "${AWS_SECRET_ACCESS_KEY}"
MCP_SECRET = "${GE_API_DATABASE_URL}"

[verifier]

[verifier.env]
VERIFIER_SECRET = "${GITHUB_TOKEN}"
"""
    )
    harbor, marker = _write_interpolation_probe(tmp_path)
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(harbor))
    spec = _spec(
        harbor_job_config={
            "agents": [{"name": "claude-code"}],
            "tasks": [{"path": str(bundle)}],
        }
    )

    handle = await _await_terminal(runner, await runner.submit(spec))

    assert handle.status is RunStatus.FAILED
    assert not marker.exists(), "the task ran with ambient host secrets"
    log = (runner.job_dir(spec.job_id) / "harbor.log").read_text()
    for name, value in secrets.items():
        assert name in log
        assert value not in log


def test_credential_material_never_prints_its_values() -> None:
    """It rides on `JobSpec` through a launch guarded by `logger.exception`.

    stdlib logging does not print frame locals; rich, Sentry, and pytest's long
    traceback all do. The repr is what makes the leak independent of which
    formatter happens to be installed.
    """
    material = _oauth_material()
    for rendered in (repr(material), str(material)):
        assert "sk-ant-oat01-" not in rendered
        assert "CLAUDE_CODE_OAUTH_TOKEN" in rendered
        assert "byo_oauth" in rendered


# --- platform gateway delivery channels (ticket 152) ------------------------

_LING = "openrouter/inclusionai/ling-3.0-flash-fin:free"


def test_a_saved_key_judge_reaches_the_gateway_on_its_own_key(
    tmp_path: Path,
) -> None:
    """The grader holds a job-scoped gateway key; the agent never sees it."""
    from ge_core.ports.gateway_route import GatewayRuntime

    spec = _spec(
        extra_env={"REWARDKIT_JUDGE": "openai/byok/anthropic/claude-opus-5-5"},
        judge_gateway_runtime=GatewayRuntime(
            key="sk-judge-runtime", base_url="https://gw.test"
        ),
    )
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    agent, verifier = runner._credential_channels(spec, runner.job_dir(spec.job_id))

    assert verifier.env["OPENAI_API_KEY"] == "sk-judge-runtime"
    assert verifier.env["OPENAI_BASE_URL"] == "https://gw.test/v1"
    assert verifier.env["REWARDKIT_JUDGE"] == "openai/byok/anthropic/claude-opus-5-5"
    assert "sk-judge-runtime" not in agent.env.values()


def test_a_verifier_allowlist_gains_the_judges_gateway_host(tmp_path: Path) -> None:
    """A task cannot name this deployment's gateway, so the run adds its host."""
    from ge_core.ports.gateway_route import GatewayRuntime

    spec = _spec(
        harbor_job_config={"verifier": {"env": {"KEEP": "1"}}},
        extra_env={"REWARDKIT_JUDGE": "openai/byok/anthropic/claude-opus-5-5"},
        judge_gateway_runtime=GatewayRuntime(
            key="sk-judge-runtime", base_url="https://gw.test:4000"
        ),
    )

    config = LocalHarborRunner(tmp_path, harbor_bin="true")._render_config(spec)

    assert config["verifier"] == {
        "env": {"KEEP": "1"},
        "extra_allowed_hosts": ["gw.test"],
    }


def test_a_judge_on_the_agents_gateway_gets_the_same_host(tmp_path: Path) -> None:
    """Self-hosted and platform judges share the agent's gateway key and its host."""
    from ge_core.ports.gateway_route import GatewayRuntime

    spec = _spec(
        extra_env={"REWARDKIT_JUDGE": "openai/sh-1a2b3c4d-llama"},
        gateway_runtime=GatewayRuntime(key="sk-run", base_url="https://gw.test"),
    )

    config = LocalHarborRunner(tmp_path, harbor_bin="true")._render_config(spec)

    assert config["verifier"]["extra_allowed_hosts"] == ["gw.test"]


def test_a_cli_judge_adds_no_verifier_host(tmp_path: Path) -> None:
    """A CLI judge reaches vendor hosts its task already lists."""
    from ge_core.ports.gateway_route import GatewayRuntime

    spec = _spec(
        extra_env={"REWARDKIT_JUDGE": "claude-code"},
        gateway_runtime=GatewayRuntime(key="sk-run", base_url="https://gw.test"),
    )

    config = LocalHarborRunner(tmp_path, harbor_bin="true")._render_config(spec)

    assert "extra_allowed_hosts" not in (config.get("verifier") or {})


def test_a_saved_key_judge_refuses_to_carry_the_raw_key_too(tmp_path: Path) -> None:
    """A judge on the gateway route never also gets its provider key in the verifier."""
    from ge_core.ports.gateway_route import GatewayRuntime

    spec = _spec(
        extra_env={"REWARDKIT_JUDGE": "openai/byok/anthropic/claude-opus-5-5"},
        judge_credential=CredentialMaterial(
            env={"ANTHROPIC_API_KEY": "sk-ant-raw-A9x_Kd3Qw8Ex2mQw8Ex2m"},
            source=CredentialSource.BYO_API_KEY,
        ),
        judge_gateway_runtime=GatewayRuntime(
            key="sk-judge-runtime", base_url="https://gw.test"
        ),
    )
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    with pytest.raises(UnsafeModelRoute, match="saved key"):
        runner._credential_channels(spec, runner.job_dir(spec.job_id))


def _gateway_spec(agents: list[dict[str, Any]], **overrides: Any) -> JobSpec:
    from ge_core.ports.gateway_route import GatewayRuntime

    return _spec(
        harbor_job_config={"agents": agents},
        gateway_runtime=GatewayRuntime(key="sk-gw-runtime", base_url="https://gw.test"),
        **overrides,
    )


@pytest.mark.parametrize(
    ("harness", "model", "expected_env", "expected_kwargs"),
    [
        (
            "kimi-code",
            _LING,
            {
                "KIMI_MODEL_API_KEY": "sk-gw-runtime",
                "KIMI_MODEL_BASE_URL": "https://gw.test/v1",
                "KIMI_MODEL_MAX_OUTPUT_SIZE": "16384",
            },
            {},
        ),
        (
            "grok-build",
            f"openai/{_LING}",
            {
                "OPENAI_API_KEY": "sk-gw-runtime",
                "OPENAI_BASE_URL": "https://gw.test/v1",
            },
            {"model_api_format": "openai_chat_completions"},
        ),
        (
            "deerflow",
            f"openrouter/{_LING}",
            {
                "OPENROUTER_API_KEY": "sk-gw-runtime",
                "OPENROUTER_BASE_URL": "https://gw.test/v1",
            },
            {"openrouter_base_url": "https://gw.test/v1"},
        ),
        (
            "vibe",
            f"openai/{_LING}",
            {
                "OPENAI_API_KEY": "sk-gw-runtime",
                "OPENAI_BASE_URL": "https://gw.test/v1",
                "VIBE_BACKEND": "generic",
            },
            {},
        ),
        (
            "codex",
            f"openai/{_LING}",
            {
                "OPENAI_API_KEY": "sk-gw-runtime",
                "OPENAI_BASE_URL": "https://gw.test/v1",
            },
            {},
        ),
    ],
)
def test_gateway_run_delivers_the_harness_channel_env_and_kwargs(
    tmp_path: Path,
    harness: str,
    model: str,
    expected_env: dict[str, str],
    expected_kwargs: dict[str, Any],
) -> None:
    spec = _gateway_spec([{"name": harness, "model_name": model}])
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    agent, verifier = runner._credential_channels(spec, runner.job_dir(spec.job_id))

    assert agent.env == expected_env
    assert agent.kwargs == expected_kwargs
    # Without a gateway judge, the verifier receives no agent gateway key or URL.
    assert verifier.env == _JUDGE_SWITCHES
    assert not any(
        name.startswith("CLAUDE_") or "AUTH_JSON" in name for name in agent.env
    )


def test_gateway_run_refuses_an_agent_credential(tmp_path: Path) -> None:
    spec = _gateway_spec(
        [{"name": "codex", "model_name": f"openai/{_LING}"}],
        credential=env_for(
            CredentialProvider.OPENAI, CredentialKind.API_KEY, "sk-byo-agent-must-not"
        ),
    )
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    with pytest.raises(UnsafeModelRoute, match="cannot also carry an agent credential"):
        runner._credential_channels(spec, runner.job_dir(spec.job_id))


@pytest.mark.parametrize(
    ("agents", "message"),
    [
        (
            [
                {"name": "codex", "model_name": f"openai/{_LING}"},
                {"name": "kimi-code", "model_name": _LING},
            ],
            "one delivery channel and model",
        ),
        (
            [{"name": "cursor-cli", "model_name": f"openai/{_LING}"}],
            "no base-URL seam",
        ),
        ([{"name": "kimi-code", "model_name": f"openai/{_LING}"}], "does not fit"),
        ([{"name": "codex"}], "has no model"),
    ],
)
def test_gateway_run_refuses_mismatched_delivery(
    tmp_path: Path, agents: list[dict[str, Any]], message: str
) -> None:
    spec = _gateway_spec(agents)
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    with pytest.raises(UnsafeModelRoute, match=message):
        runner._credential_channels(spec, runner.job_dir(spec.job_id))


#: The goose channel submit froze into key-funded job 7cb0f728, as production has it.
_GOOSE_FROZEN_CHANNEL = {
    "extra_env": {},
    "api_key_env": "OPENAI_API_KEY",
    "agent_kwargs": {},
    "base_url_env": "OPENAI_BASE_URL",
    "base_url_suffix": "/v1",
    "harbor_provider": "openai",
    "harbor_model_prefix": "openai",
    "reported_model_prefix": None,
}


def _key_funded_spec(job_id: UUID, model: str) -> JobSpec:
    """An own-key gateway job as `harbor_job_config` stores it, naming *model*."""
    from ge_core.ports.gateway_route import GatewayRuntime

    return _spec(
        job_id=job_id,
        harbor_job_config={
            "agents": [{"name": "goose", "model_name": f"openai/{model}"}],
            "gateway_channel": _GOOSE_FROZEN_CHANNEL,
        },
        gateway_runtime=GatewayRuntime(key="sk-gw-runtime", base_url="https://gw.test"),
    )


def test_an_own_key_job_reaches_the_gateway_under_its_real_model(
    tmp_path: Path,
) -> None:
    """Job 7cb0f728 failed here on a per-job nickname; it now names the real model."""
    job_id = UUID("7cb0f728-ddb6-43ac-a1c1-bf678158b1a6")
    spec = _key_funded_spec(job_id, "deepseek/deepseek-flash")
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    channel, gateway_model = runner._gateway_delivery(spec)
    agent, _ = runner._credential_channels(spec, runner.job_dir(spec.job_id))

    assert channel is not None
    assert gateway_model == "deepseek/deepseek-flash"
    assert agent.env == {
        "OPENAI_API_KEY": "sk-gw-runtime",
        "OPENAI_BASE_URL": "https://gw.test/v1",
    }


@pytest.mark.parametrize(
    "model",
    ["cheaperinference/Qwen/Qwen3-Coder", "cheaperinference/org/team/model:free"],
)
def test_an_own_key_model_the_provider_row_admits_passes_the_runner(
    tmp_path: Path, model: str
) -> None:
    """Submit admits what the own-key provider's row admits (uppercase, more than
    one slash), so the runner must not hold it to the platform catalog's shape."""
    spec = _key_funded_spec(uuid4(), model)

    channel, gateway_model = LocalHarborRunner(
        tmp_path, harbor_bin="true"
    )._gateway_delivery(spec)

    assert channel is not None
    assert gateway_model == model


def test_a_job_cannot_name_a_gateway_entry_by_its_nickname(tmp_path: Path) -> None:
    """A gateway entry's own name never reaches a job, so the runner refuses one."""
    job_id = uuid4()
    spec = _key_funded_spec(job_id, f"ge-ci-{job_id.hex}")
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    with pytest.raises(UnsafeModelRoute, match="does not fit its gateway channel"):
        runner._gateway_delivery(spec)


def test_gateway_run_uses_the_frozen_channel_when_this_runners_registry_lacks_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """233b origin: three GCP Batch jobs failed on the VM with "terminus-2 has
    no source-proven gateway route" because the runner image's own
    PINNED_HARNESS_PROVIDER_SUPPORT predated the route the API had already
    proved at submit. `services.jobs.task_job_config` (services/api/src/
    ge_api/services/jobs.py) now freezes `gateway_channel_for` into
    `harbor_job_config["gateway_channel"]`; a runner must use that frozen
    decision instead of re-deriving it from its own possibly-stale registry."""
    from ge_core.harbor import provider_support

    frozen = provider_support.gateway_channel_for("codex").as_mapping()
    stale_registry = {
        name: row
        for name, row in provider_support.PINNED_HARNESS_PROVIDER_SUPPORT.items()
        if name != "codex"
    }
    monkeypatch.setattr(
        provider_support, "PINNED_HARNESS_PROVIDER_SUPPORT", stale_registry
    )
    # Confirms this runner's own registry genuinely no longer knows the route.
    with pytest.raises(ValueError, match="no source-proven gateway route"):
        provider_support.gateway_channel_for("codex")

    spec = _gateway_spec([{"name": "codex", "model_name": f"openai/{_LING}"}])
    spec.harbor_job_config["gateway_channel"] = frozen
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    agent, _verifier = runner._credential_channels(spec, runner.job_dir(spec.job_id))

    assert agent.env == {
        "OPENAI_API_KEY": "sk-gw-runtime",
        "OPENAI_BASE_URL": "https://gw.test/v1",
    }


def test_gateway_run_falls_back_to_the_registry_for_a_legacy_manifest_and_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A manifest frozen before 233b (or built by hand) carries no
    `gateway_channel` key. The runner still resolves the route from its own
    registry, exactly as before, but says so loudly rather than silently."""
    spec = _gateway_spec([{"name": "codex", "model_name": f"openai/{_LING}"}])
    assert "gateway_channel" not in spec.harbor_job_config
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    with caplog.at_level("WARNING", logger="ge_core.adapters.local_runner"):
        agent, _verifier = runner._credential_channels(
            spec, runner.job_dir(spec.job_id)
        )

    assert agent.env == {
        "OPENAI_API_KEY": "sk-gw-runtime",
        "OPENAI_BASE_URL": "https://gw.test/v1",
    }
    assert any(
        "codex" in record.message and "not frozen" in record.message
        for record in caplog.records
    )


def test_inject_channels_merges_gateway_kwargs_into_agent_entries() -> None:
    from ge_cli_core.harbor.supervisor import _inject_channels

    config: dict[str, Any] = {
        "agents": [{"name": "nemo-agent", "kwargs": {"keep": True}}],
    }
    agent_channel = RoleCredentialChannel(
        env={"LITELLM_API_KEY": "sk"}, kwargs={"llm_type": "litellm"}
    )

    _inject_channels(config, agent_channel, RoleCredentialChannel())

    assert config["agents"][0]["kwargs"] == {"keep": True, "llm_type": "litellm"}
    assert config["agents"][0]["env"] == {"LITELLM_API_KEY": "sk"}
    restored = RoleCredentialChannel.from_payload(
        json.loads(json.dumps(agent_channel.to_payload()))
    )
    assert restored == agent_channel
    assert "sk" not in repr(agent_channel)


def test_agentless_gateway_regrade_keeps_the_channel_on_the_verifier_only(
    tmp_path: Path,
) -> None:
    """A gateway-judge regrade carries no agents; only the verifier gets its route."""
    from ge_cli_core.harbor.supervisor import _inject_channels
    from ge_core.ports.gateway_route import GatewayRuntime

    spec = _spec(
        harbor_job_config={"verifier": {}},
        gateway_runtime=GatewayRuntime(key="sk-gw-runtime", base_url="https://gw.test"),
        extra_env={"REWARDKIT_JUDGE": "openai/cheaperinference/gpt-4.1-nano"},
    )
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    agent, verifier = runner._credential_channels(spec, runner.job_dir(spec.job_id))

    assert not agent
    assert verifier.env == {
        "OPENAI_API_KEY": "sk-gw-runtime",
        "OPENAI_BASE_URL": "https://gw.test/v1",
        "REWARDKIT_JUDGE": "openai/cheaperinference/gpt-4.1-nano",
        "REWARDKIT_MODEL": "openai/cheaperinference/gpt-4.1-nano",
        **_JUDGE_SWITCHES,
    }
    config = dict(spec.harbor_job_config)
    _inject_channels(config, agent, verifier)
    assert "agents" not in config
    assert config["verifier"]["env"]["OPENAI_BASE_URL"] == "https://gw.test/v1"


@pytest.mark.parametrize(
    ("protocol", "agent_entry", "extra_env"),
    [
        (
            "openai_compatible",
            {"name": "codex", "model_name": f"openai/{_LING}"},
            {},
        ),
        (
            "anthropic_compatible",
            {"name": "claude-code", "model_name": "sh-1a2b3c4d-llama"},
            {},
        ),
        (
            "openai_compatible",
            {"name": "codex", "model_name": f"openai/{_LING}"},
            {"REWARDKIT_JUDGE": "codex"},
        ),
        (
            "openai_compatible",
            {"name": "codex", "model_name": f"openai/{_LING}"},
            {"REWARDKIT_JUDGE": "claude-code"},
        ),
    ],
)
def test_gateway_run_without_gateway_judge_withholds_agent_key_from_verifier(
    tmp_path: Path,
    protocol: str,
    agent_entry: dict[str, Any],
    extra_env: dict[str, str],
) -> None:
    """Without a gateway judge, neither verifier nor services get the agent key."""
    from ge_core.ports.gateway_route import GatewayProtocol, GatewayRuntime

    key = "sk-agent-gw-only-0123456789abcdef"
    spec = _spec(
        harbor_job_config={"agents": [agent_entry]},
        gateway_runtime=GatewayRuntime(
            key=key, base_url="https://gw.test", protocol=GatewayProtocol(protocol)
        ),
        extra_env=extra_env,
    )
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    agent, verifier = runner._credential_channels(spec, runner.job_dir(spec.job_id))
    service = runner._service_channel(verifier)

    assert key in agent.env.values()
    assert key not in verifier.env.values()
    assert key not in service.env.values()
    assert {
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
    }.isdisjoint(verifier.env)


def test_agentless_gateway_regrade_without_gateway_judge_withholds_key(
    tmp_path: Path,
) -> None:
    """An agent-less regrade without a gateway judge keeps the verifier key-free."""
    from ge_core.ports.gateway_route import GatewayRuntime

    spec = _spec(
        harbor_job_config={"verifier": {}},
        gateway_runtime=GatewayRuntime(key="sk-gw-runtime", base_url="https://gw.test"),
    )
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    agent, verifier = runner._credential_channels(spec, runner.job_dir(spec.job_id))

    assert not agent
    assert verifier.env == _JUDGE_SWITCHES


def test_a_gateway_routed_judge_refuses_a_separate_judge_credential(
    tmp_path: Path,
) -> None:
    """CodeRabbit (PR 431): applying a judge credential would replace the
    gateway verifier environment and bypass gateway spend attribution."""
    from ge_core.ports.gateway_route import GatewayRuntime

    spec = _spec(
        harbor_job_config={"verifier": {}},
        gateway_runtime=GatewayRuntime(key="sk-gw-runtime", base_url="https://gw.test"),
        extra_env={"REWARDKIT_JUDGE": "openai/cheaperinference/gpt-4.1-nano"},
        judge_credential=env_for(
            CredentialProvider.ANTHROPIC,
            CredentialKind.OAUTH_SUBSCRIPTION,
            "sk-ant-oat01-" + "judge-secret-B7y_Lp4" * 4,
        ),
    )
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    with pytest.raises(UnsafeModelRoute, match="gateway-routed judge"):
        runner._credential_channels(spec, runner.job_dir(spec.job_id))


def test_platform_owned_hosts_declare_egress_kernel_support(tmp_path, monkeypatch):
    """Batch VMs are ours: the shim skips Harbor's Docker Hub nftables probe
    there; a laptop runner keeps the probe (principal ruling, 2026-09-04)."""
    for name in DOCKER_CLIENT_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    spec = _spec(credential=_oauth_material())
    laptop = LocalHarborRunner(tmp_path / "laptop", harbor_bin="true")
    assert "GE_HARBOR_EGRESS_KERNEL_SUPPORT" not in laptop._child_env(spec)
    vm = LocalHarborRunner(
        tmp_path / "vm", harbor_bin="true", assume_egress_kernel_support=True
    )
    assert vm._child_env(spec)["GE_HARBOR_EGRESS_KERNEL_SUPPORT"] == "assumed"


def test_read_handle_retries_when_the_handle_is_replaced_mid_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """185: a concurrent atomic rewrite between stat and read (the flake's real
    cause, PR 252 gate) is retried once instead of failing the resume."""
    from types import SimpleNamespace

    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="/bin/true")
    handle = RunHandle(job_id=uuid4(), status=RunStatus.RUNNING, external_ref="x")
    runner.job_dir(handle.job_id).mkdir(parents=True)
    runner._write_handle(handle)
    real_fstat = os.fstat
    calls = {"n": 0}

    def flaky_fstat(fd: int) -> Any:
        result = real_fstat(fd)
        calls["n"] += 1
        if calls["n"] == 2:  # the after-read fstat of the first attempt
            return SimpleNamespace(
                st_dev=result.st_dev,
                st_ino=result.st_ino + 1,
                st_nlink=result.st_nlink,
                st_size=result.st_size,
                st_mode=result.st_mode,
                st_uid=result.st_uid,
            )
        return result

    monkeypatch.setattr(os, "fstat", flaky_fstat)
    persisted = runner.read_handle(handle.job_id)
    assert persisted is not None and persisted.job_id == handle.job_id
    assert calls["n"] >= 3


def test_read_handle_retries_when_the_old_inode_was_unlinked_before_fstat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex (PR 252): a replace that lands between open and the first fstat
    shows nlink=0 on the old descriptor; that is the same race, so retry it."""
    from types import SimpleNamespace

    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="/bin/true")
    handle = RunHandle(job_id=uuid4(), status=RunStatus.RUNNING, external_ref="x")
    runner.job_dir(handle.job_id).mkdir(parents=True)
    runner._write_handle(handle)
    real_fstat = os.fstat
    calls = {"n": 0}

    def unlinked_once(fd: int) -> Any:
        result = real_fstat(fd)
        calls["n"] += 1
        if calls["n"] == 1:  # the first attempt's initial fstat
            return SimpleNamespace(
                st_dev=result.st_dev,
                st_ino=result.st_ino,
                st_nlink=0,
                st_size=result.st_size,
                st_mode=result.st_mode,
                st_uid=result.st_uid,
            )
        return result

    monkeypatch.setattr(os, "fstat", unlinked_once)
    persisted = runner.read_handle(handle.job_id)
    assert persisted is not None and persisted.job_id == handle.job_id


def test_submit_stages_the_frozen_images_before_harbor_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for the Docker Hub fallback: a job that froze
    `apex-agents-env:0.2.0` at submit stages it from the registry first."""
    from ge_core.adapters import local_runner as module

    order: list[str] = []
    remote = (
        "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/apex-agents-env@sha256:"
        + "2" * 64
    )

    def fake_stage(images, **kwargs):  # noqa: ANN001,ANN003
        order.append(f"stage:{sorted(images)}")
        return list(images)

    monkeypatch.setattr(module, "stage_local_images", fake_stage)
    harbor = _write_success_harbor(tmp_path / "harbor")
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(harbor))
    spec = _spec(environment_kwargs={"images": {"apex-agents-env:0.2.0": remote}})

    runner._submit_sync(spec)

    assert order == ["stage:['apex-agents-env:0.2.0']"]


def test_docker_submit_rejects_a_target_with_no_digest_before_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject an unsafe frozen alias before staging or starting Harbor."""
    from ge_core.adapters import local_runner as module
    from ge_core.harbor.local_image_staging import LocalImageUnavailable

    def fail_if_staged(*args, **kwargs):
        """Stop the baseline before it can start Harbor."""
        raise AssertionError("staging reached")

    monkeypatch.setattr(module, "stage_local_images", fail_if_staged)
    harbor = _write_success_harbor(tmp_path / "harbor")
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(harbor))
    alias = f"org/image@sha256:{'a' * 64}"
    remote = "registry.example/image:1"
    with pytest.raises(LocalImageUnavailable, match="digest"):
        runner._submit_sync(_spec(environment_kwargs={"images": {alias: remote}}))


class _Clock:
    """The runner's monotonic clock, moved only by the waits that run out on it."""

    def __init__(self) -> None:
        """Start at zero seconds spent."""
        self.now = 0.0

    def monotonic(self) -> float:
        """The seconds the waits on this clock have spent."""
        return self.now

    def sleep(self, seconds: float) -> None:
        """Spend *seconds* at once, as a sleep that ran to its end."""
        self.now += seconds

    def __getattr__(self, name: str) -> Any:
        """Every other `time` function, unchanged, for the module this replaces."""
        return getattr(time, name)


class _NoReceipt:
    """A native tree watcher that admits no change: each wait runs out its timeout."""

    def __init__(self, clock: _Clock) -> None:
        """Spend each wait's timeout on *clock*."""
        self.clock = clock

    def wait(self, timeout: float | None = None) -> set[Path]:
        """No changed path, once *timeout* has passed on the clock."""
        assert timeout is not None, "an untimed wait that sees no change never returns"
        self.clock.sleep(timeout)
        return set()

    def close(self) -> None:
        """Stop watching; nothing is held."""


async def test_a_cancel_that_races_the_supervisor_records_cancelled_not_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR 345 CI: `test_stop_event_cancels_a_running_phase` cancelled before the
    supervisor had separated its Harbor session, so the SIGTERM killed the
    supervisor itself and the job surfaced as FAILED "disappeared" although
    the cancel marker was on disk. The marker exists to tell those apart."""
    import subprocess
    import sys

    harbor = _write_success_harbor(tmp_path / "harbor")
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(harbor))
    real_popen = subprocess.Popen

    def hold_supervisor(
        command: list[str], *args: object, **kwargs: object
    ) -> subprocess.Popen[bytes]:
        """Start a stand-in that unblocks TERM as the real supervisor does, but has no
        handler, so cancel's TERM kills it before any receipt."""
        stand_in = (
            "import signal, time\n"
            "signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGTERM])\n"
            "time.sleep(30)\n"
        )
        return real_popen([sys.executable, "-c", stand_in], *args, **kwargs)

    monkeypatch.setattr(
        "ge_core.adapters.local_runner.subprocess.Popen", hold_supervisor
    )
    loop = asyncio.get_running_loop()
    ended: asyncio.Future[UUID] = loop.create_future()

    def notify_ended(job_id: UUID) -> None:
        """Deliver the supervisor exit callback onto the running event loop."""
        loop.call_soon_threadsafe(ended.set_result, job_id)

    runner.on_supervisor_exit = notify_ended
    handle = await runner.submit(_spec())
    # The killed stand-in never publishes an exit code, so cancel's wait runs out.
    clock = _Clock()
    monkeypatch.setattr(local_runner_module, "time", clock)
    monkeypatch.setattr(
        local_runner_module,
        "_NativeTreeChanges",
        lambda paths, *, predicate=None: _NoReceipt(clock),
    )

    cancelled = await runner.cancel(handle)

    assert cancelled.status is RunStatus.RUNNING
    assert await asyncio.wait_for(ended, timeout=10) == handle.job_id
    settled = await runner.status(handle)
    assert settled.status is RunStatus.CANCELLED
    assert settled.error is None


def test_submit_without_frozen_images_never_touches_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ge_core.adapters import local_runner as module

    def boom(*_a, **_k):  # noqa: ANN002,ANN003
        raise AssertionError("staging must not run for a job with no frozen images")

    monkeypatch.setattr(module, "stage_local_images", boom)
    harbor = _write_success_harbor(tmp_path / "harbor")
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(harbor))
    runner._submit_sync(_spec())


def test_harbor_gets_a_per_job_home_when_the_worker_has_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hosted worker's user has no HOME or passwd entry, so Harbor died importing
    `Path("~/.cache/harbor").expanduser()` (EC2 canary fdcbc305, 2026-10-03)."""
    from ge_core.harbor.provider_liveness import (
        _reset_docker_client_environment_for_testing,
    )

    def no_passwd_entry(uid: int) -> object:
        """What `pwd.getpwuid` does for the hosted worker's uid 65532."""
        raise KeyError(f"getpwuid(): uid not found: {uid}")

    # Prod's worker: Docker sets HOME=/ but the child never inherits it (Codex PR 661).
    monkeypatch.setenv("HOME", "/")
    monkeypatch.setattr("pwd.getpwuid", no_passwd_entry)
    _reset_docker_client_environment_for_testing()
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    spec = _spec()
    job_dir = runner.job_dir(spec.job_id)

    env = runner._child_env(spec, job_dir)

    assert env["HOME"] == str(job_dir / ".home")
    assert (job_dir / ".home").is_dir()


def test_a_worker_with_a_home_keeps_harbors_environment_unchanged(
    tmp_path: Path,
) -> None:
    """Review: on a laptop Docker finds its compose plugin through the user's home,
    so the runner sets HOME only when the worker has none."""
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    spec = _spec()

    env = runner._child_env(spec, runner.job_dir(spec.job_id))

    assert "HOME" not in env


def test_a_runner_that_never_runs_a_job_makes_no_work_dir(tmp_path: Path) -> None:
    """Every API and worker builds this runner at startup, the hosted ones too, where
    no local job ever runs: the first job makes the work dir, not the constructor."""
    work_dir = tmp_path / "never-created"

    runner = LocalHarborRunner(work_dir, harbor_bin="harbor")

    assert runner.job_dir(uuid4()).parent == work_dir.resolve()
    assert not work_dir.exists()


@pytest.mark.parametrize("platform", ["linux/arm64", "linux/amd64"])
def test_source_helper_stages_builder_and_runtime_aliases(
    tmp_path, monkeypatch, platform
):
    """The persisted helper pin fills both source and Harbor cache names."""
    from ge_core.gcp_batch.egress import sidecar_local_name

    helper = "registry.example/egress@sha256:" + "e" * 64
    captured = []

    async def default_platform():
        """Expose Harbor's configured daemon platform without calling Docker."""
        return platform

    def stage(images, **kwargs):
        """Observe frozen aliases at the existing staging boundary."""
        captured.append(images)
        return list(images)

    monkeypatch.setattr(
        local_runner_module, "default_docker_platform", default_platform, raising=False
    )
    monkeypatch.setattr(local_runner_module, "stage_local_images", stage)
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    runner._stage_frozen_images(
        _spec(
            environment_kwargs={
                "source_build_images": {},
                "images": {sidecar_local_name(): helper},
            }
        )
    )
    assert captured == [
        {
            alias: helper
            for alias in {sidecar_local_name(), sidecar_local_name(platform)}
        }
    ]


@pytest.mark.parametrize("fails", [False, True])
def test_local_retry_recovers_only_its_orphaned_source_build(
    tmp_path, monkeypatch, fails
):
    """Retry cleans durable builder state before preparing Harbor, or refuses."""
    from ge_core.harbor.image_build import TaskImageBuilder, TaskImageBuildError

    class Prepared(RuntimeError):
        """Stop the fake launch exactly at new plugin preparation."""

    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin="true")
    spec = _spec(environment_kwargs={"source_build_images": {}})
    other = uuid4()
    name = "ge-task-build-" + "a" * 32
    state = runner._work_dir / ".image-builds" / str(spec.job_id)
    journal = state / name / "state.json"
    journal.parent.mkdir(parents=True)
    journal.write_text(
        json.dumps(
            {
                "name": name,
                "role": "environment",
                "evidence": str(tmp_path / "build.jsonl"),
                "images": {"main": name + "-main"},
                "created": True,
                "network_created": True,
            }
        )
    )
    other_journal = (
        runner._work_dir / ".image-builds" / str(other) / name / "state.json"
    )
    other_journal.parent.mkdir(parents=True)
    other_journal.write_text(journal.read_text())
    commands = []

    async def command(self, *args, **kwargs):
        """Emulate recorded Docker resources, including a durable cleanup refusal."""
        commands.append(args)
        if fails and args[:2] == ("buildx", "rm"):
            raise RuntimeError("builder remains live")
        if args[:2] == ("buildx", "ls"):
            return name
        if args[:2] in (("image", "ls"), ("ps", "--all"), ("network", "ls")):
            return "owned-resource"
        return ""

    def prepare(*args):
        """Assert recovery finished before new Harbor state can be created."""
        assert not journal.exists()
        raise Prepared()

    monkeypatch.setattr(TaskImageBuilder, "command", command)
    monkeypatch.setattr(runner, "_prepare_harbor_plugin", prepare)
    with pytest.raises(TaskImageBuildError if fails else Prepared):
        runner._submit_sync(spec)
    assert other_journal.exists()
    assert ("buildx", "rm", "--force", name) in commands
    assert journal.exists() is fails


@pytest.mark.parametrize("state", [RuntimeState.ACTIVE, RuntimeState.UNKNOWN])
def test_source_recovery_never_crosses_runtime_liveness_fence(
    tmp_path, monkeypatch, state
):
    """An active or unidentifiable Harbor process keeps its builder journals."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _spec(environment_kwargs={"source_build_images": {}})
    calls = []

    async def cleanup(path):
        """Catch cleanup before the existing liveness refusal."""
        calls.append(path)

    monkeypatch.setattr(runner, "_runtime_state_sync", lambda _id: state)
    monkeypatch.setattr(
        local_runner_module, "cleanup_image_builds", cleanup, raising=False
    )
    with pytest.raises(UnsafeRuntimeState):
        runner._submit_sync(spec)
    assert calls == []


_SELF_HOSTED = "self-hosted/qwen/qwen3.8-27b"
# Settings shaped like the real registry rows: a nested numeric kwarg, a share of
# the window the agent assumes, and a variable the agent fires a reserve below.
_CODEX_SETTING = {
    "env": {},
    "kwargs": {"config": {"model_auto_compact_token_limit": "{compact_at}"}},
    "reserve": 0,
    "assumed_window": None,
    "least_context": 0,
    "most_context": 272_000,
}
_GOOSE_SETTING = {
    "env": {"GOOSE_AUTO_COMPACT_THRESHOLD": "{compact_share}"},
    "kwargs": {},
    "reserve": 0,
    "assumed_window": 128_000,
    "least_context": 0,
    "most_context": 142_222,
}
_CLAUDE_SETTING = {
    "env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "{compact_window}"},
    "kwargs": {},
    "reserve": 33_000,
    "assumed_window": None,
    "least_context": 74_445,
    "most_context": 185_555,
}
_CODEX_VALUES = {"kwargs": {"config": {"model_auto_compact_token_limit": 115_200}}}
_GOOSE_VALUES = {"env": {"GOOSE_AUTO_COMPACT_THRESHOLD": "0.9"}}
_CLAUDE_VALUES = {"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "148200"}}


def _compacting_spec(
    agents: list[str], settings: dict[str, Any], context_length: int | None
) -> JobSpec:
    """A self-hosted gateway job as `task_job_config` freezes it: every agent on
    one model and one channel, each agent's own setting under its name."""
    from ge_core.ports.gateway_route import GatewayRuntime

    return _spec(
        harbor_job_config={
            "agents": [
                {"name": name, "model_name": f"openai/{_SELF_HOSTED}"}
                for name in agents
            ],
            "gateway_channel": _GOOSE_FROZEN_CHANNEL,
            "gateway_compaction": settings,
        },
        gateway_runtime=GatewayRuntime(
            key="sk-gw-runtime",
            base_url="https://gw.test",
            context_length=context_length,
        ),
    )


@pytest.mark.parametrize(
    ("agents", "settings", "own"),
    [
        # One agent with a setting, one without.
        (["codex", "opencode"], {"codex": _CODEX_SETTING}, {"codex": _CODEX_VALUES}),
        # Two agents with different settings.
        (
            ["goose", "claude-code"],
            {"goose": _GOOSE_SETTING, "claude-code": _CLAUDE_SETTING},
            {"goose": _GOOSE_VALUES, "claude-code": _CLAUDE_VALUES},
        ),
        # Neither has one.
        (["opencode", "terminus-2"], {}, {}),
    ],
)
def test_each_gateway_agent_entry_gets_only_its_own_compaction_values(
    tmp_path: Path,
    agents: list[str],
    settings: dict[str, Any],
    own: dict[str, dict[str, Any]],
) -> None:
    """One job, one shared channel: every entry gets the channel's values, and an
    entry gets compaction values only when its own name has a frozen setting."""
    from ge_cli_core.harbor.supervisor import _inject_channels

    spec = _compacting_spec(agents, settings, 128_000)
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    channel, gateway_model = runner._gateway_delivery(spec)
    agent_channel, _ = runner._credential_channels(spec, runner.job_dir(spec.job_id))
    config = json.loads(json.dumps(spec.harbor_job_config))
    _inject_channels(config, agent_channel, RoleCredentialChannel())

    assert channel is not None and gateway_model == _SELF_HOSTED
    shared = {
        "OPENAI_API_KEY": "sk-gw-runtime",
        "OPENAI_BASE_URL": "https://gw.test/v1",
    }
    assert [entry["name"] for entry in config["agents"]] == agents
    for entry in config["agents"]:
        expected = own.get(entry["name"], {})
        assert entry["env"] == {
            **shared,
            **expected.get("env", {}),
            **UPDATE_OFF.get(entry["name"], {}),
        }
        assert entry.get("kwargs", {}) == expected.get("kwargs", {})


def test_a_gateway_job_without_a_context_length_sends_no_compaction_values(
    tmp_path: Path,
) -> None:
    """Compaction off: the worker sets no context length on the runtime."""
    spec = _compacting_spec(["codex", "goose"], {"goose": _GOOSE_SETTING}, None)
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    agent_channel, _ = runner._credential_channels(spec, runner.job_dir(spec.job_id))

    assert agent_channel.per_agent == {}
    assert agent_channel.env == {
        "OPENAI_API_KEY": "sk-gw-runtime",
        "OPENAI_BASE_URL": "https://gw.test/v1",
    }


@pytest.mark.parametrize(
    "settings",
    [["goose"], {"goose": "on"}, {"goose": {"env": {"A": "{no_such_blank}"}}}],
)
def test_a_frozen_compaction_setting_of_the_wrong_shape_refuses_the_launch(
    tmp_path: Path, settings: Any
) -> None:
    """A frozen setting the runner cannot read stops the launch."""
    spec = _compacting_spec(["goose"], settings, 128_000)
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    with pytest.raises(UnsafeModelRoute, match="gateway compaction"):
        runner._credential_channels(spec, runner.job_dir(spec.job_id))


async def test_a_supervisor_that_exits_tells_the_worker_its_job_ended(
    tmp_path: Path,
) -> None:
    """KTD7: the supervisor's exit is the local lane's event; nothing polls it."""
    harbor = _write_success_harbor(tmp_path / "harbor")
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(harbor))
    loop = asyncio.get_running_loop()
    ended: asyncio.Future[UUID] = loop.create_future()

    def notify_ended(job_id: UUID) -> None:
        """Deliver the supervisor exit callback onto the running event loop."""
        loop.call_soon_threadsafe(ended.set_result, job_id)

    runner.on_supervisor_exit = notify_ended
    spec = _spec()
    await runner.submit(spec)
    assert await asyncio.wait_for(ended, timeout=10) == spec.job_id
    assert runner.exited(spec.job_id)
    assert (await runner.status(RunHandle(job_id=spec.job_id))).status is (
        RunStatus.SUCCEEDED
    )


async def test_a_running_supervisor_has_not_exited(tmp_path: Path) -> None:
    """A job with no exit file and no handle reads as not exited."""
    runner = LocalHarborRunner(tmp_path / "runs")
    assert runner.exited(uuid4()) is False
