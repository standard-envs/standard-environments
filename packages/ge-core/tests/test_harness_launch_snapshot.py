"""What each Harbor agent hands its CLI for the model names and env we send.

Rewrite the snapshot after reviewing a diff: `uv run python <this file>`.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from ge_core.harbor.custom_agent_loader import custom_agent_binding
from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.harbor.provider_support import (
    PINNED_HARNESS_PROVIDER_SUPPORT,
    gateway_channel_for,
    harness_accepts_provider,
)
from ge_core.ports.gateway_route import GatewayProtocol

# Pre-load Harbor's LiteLLM module at collection so the one-time import is not
# charged to the first snapshot test.
with local_litellm_model_cost_map():
    import harbor.llms.litellm_config as _harbor_litellm_config  # noqa: F401

SNAPSHOT = Path(__file__).parent / "fixtures" / "harness_launches.json"
_KEY = "KEY-SENTINEL"
_GATEWAY = "https://gateway.example"
#: The gateway model shapes routes carry: a slash-free alias and a provider-led name.
_ALIASES = {"gateway": "ge-alias-1", "gateway | routed": "openrouter/vendor/model-x-1"}
#: Our provider prefixes and the variables a key of each is delivered under.
_NATIVE = {
    "anthropic": ("anthropic/model-x-1", ("ANTHROPIC_API_KEY",)),
    "openai": ("openai/model-x-1", ("OPENAI_API_KEY",)),
    "google": ("google/model-x-1", ("GOOGLE_API_KEY", "GEMINI_API_KEY")),
    "openrouter": ("openrouter/vendor/model-x-1", ("OPENROUTER_API_KEY",)),
    "xai": ("xai/model-x-1", ("XAI_API_KEY",)),
    "deepseek": ("deepseek/model-x-1", ("DEEPSEEK_API_KEY",)),
}
_RUN_IDS = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-fA-F]{32}"
)


def _scrub(text: str, logs: Path) -> str:
    """Drop the ids and paths that differ between two runs of one launch."""
    return _RUN_IDS.sub("<ID>", text.replace(str(logs), "<LOGS>"))


def _environment(uploads: dict[str, str], logs: Path) -> AsyncMock:
    """A trial environment that succeeds at every command and keeps uploads."""
    environment = AsyncMock()
    environment.default_user = "agent"

    async def run(*args: Any, **kwargs: Any) -> AsyncMock:
        """Succeed at one command, answering the probes an agent parses."""
        command = str(kwargs.get("command") or (args[0] if args else ""))
        stdout = ""
        if "CODEX_RUNTIME_ID" in command:
            stdout = "\nCODEX_RUNTIME_ID 1000 1000\n"
        elif "pwd -P && id -u && id -g" in command:
            stdout = "/workspace\n1000\n1000\n"  # DeerFlow's workdir and user probe
        elif "command -v opencode2" in command and "opencode-v2" in command:
            stdout = (
                "/home/agent/.harbor/agents/opencode-v2/node_modules/.bin/opencode\n"
            )
        elif (
            "/.harbor/agents/opencode-v2/node_modules/.bin/opencode --version"
            in command
        ):
            stdout = "2.0.29\n"
        return AsyncMock(return_code=0, stdout=stdout, stderr="")

    async def upload(source_path: Any, target_path: Any, *_: Any, **__: Any) -> None:
        """Keep the uploaded file's text under its path in the trial."""
        uploads[_scrub(str(target_path), logs)] = _scrub(
            Path(source_path).read_text(), logs
        )

    environment.exec.side_effect = run
    environment.upload_file.side_effect = upload
    return environment


async def _launch(
    harness: str, model: str, env: dict[str, str], kwargs: dict[str, Any], logs: Path
) -> dict[str, Any]:
    """Build the agent as Harbor would and record every command and file its
    configure() and run() issue, in Harbor 0.28's order."""
    from harbor.agents.factory import AgentFactory
    from harbor.models.agent.context import AgentContext
    from harbor.models.agent.name import AgentName

    uploads: dict[str, str] = {}
    record: dict[str, Any] = {
        "model": model,
        "env_names": sorted(env),
        "kwargs": kwargs,
    }
    try:
        agent = AgentFactory.create_agent_from_name(
            AgentName(harness), logs_dir=logs, model_name=model, extra_env=env, **kwargs
        )
        environment = _environment(uploads, logs)

        async def configured_run() -> None:
            """Run configure, which writes the run's files (DeerFlow's config.yaml),
            then run."""
            await agent.configure(environment)
            await agent.run("PROBE-INSTRUCTION", environment, AgentContext())

        try:
            await asyncio.wait_for(configured_run(), timeout=30)
        except RuntimeError:
            # Its run reads what install prepares (DeerFlow's workdir and user), and
            # Harbor installs first: do that, then record configure and run alone.
            await agent.install(environment)
            environment.exec.reset_mock()
            await asyncio.wait_for(configured_run(), timeout=30)
    except Exception as error:
        record["error"] = f"{type(error).__name__}: {_scrub(str(error), logs)}"
        return record
    record["exec"] = [
        {
            "command": _scrub(str(call.kwargs.get("command", "")), logs),
            "env": {
                _scrub(name, logs): _scrub(str(value), logs)
                for name, value in sorted((call.kwargs.get("env") or {}).items())
            },
        }
        for call in environment.exec.call_args_list
    ]
    record["uploads"] = uploads
    return record


async def _launches(logs: Path) -> dict[str, Any]:
    """Each installed agent's gateway route and each of our providers it accepts."""
    cases: dict[str, Any] = {}
    for harness, row in sorted(PINNED_HARNESS_PROVIDER_SUPPORT.items()):
        if custom_agent_binding(harness) or ".installed." not in row.module:
            continue  # ours, or a host-side agent that needs a live environment
        if harness == "kiro-cli":
            cases["kiro-cli | kiro"] = await _launch(
                harness,
                "kiro/auto",
                {"KIRO_API_KEY": _KEY},
                {"reasoning_effort": "low"},
                logs,
            )
        routed = row.gateway_protocol is not GatewayProtocol.UNPROVEN
        aliases = _ALIASES if routed and not row.gateway_blocker else {}
        for label, alias in aliases.items():
            channel = gateway_channel_for(harness)  # its own, or its protocol's default
            cases[f"{harness} | {label}"] = await _launch(
                harness,
                channel.harbor_model(alias),
                channel.runtime_env(key=_KEY, base_url=_GATEWAY),
                channel.agent_kwargs_for(base_url=_GATEWAY, gateway_model=alias),
                logs,
            )
        for provider, (model, names) in _NATIVE.items():
            if harness_accepts_provider(harness, provider):
                cases[f"{harness} | {provider}"] = await _launch(
                    harness, model, dict.fromkeys(names, _KEY), {}, logs
                )
    return cases


def _derive(logs: Path) -> dict[str, Any]:
    """The launches with no host credential or setting in reach."""
    host = {name: os.environ[name] for name in ("PATH", "HOME") if name in os.environ}
    # LiteLLM loads the nearest `.env` when first imported unless told it is deployed.
    isolated = {"LITELLM_LOCAL_MODEL_COST_MAP": "true", "LITELLM_MODE": "PRODUCTION"}
    with patch.dict(os.environ, {**host, **isolated}, clear=True):
        return asyncio.run(_launches(logs))


@pytest.fixture(scope="module")
def derived_launches(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Derive every installed Harbor agent launch once for the snapshot tests."""
    return _derive(tmp_path_factory.mktemp("harness_launches"))


def test_each_agent_launch_matches_the_reviewed_snapshot(
    derived_launches: dict[str, Any],
) -> None:
    """A Harbor bump that changes a model name, key or endpoint a CLI gets is a diff."""
    derived = derived_launches
    failed = sorted(name for name, case in derived.items() if "error" in case)
    assert not failed, f"no launch was recorded for {failed}: {derived[failed[0]]}"
    expected = json.loads(SNAPSHOT.read_text()) if SNAPSHOT.exists() else None
    changed = sorted(
        name
        for name in {*derived, *(expected or {})}
        if derived.get(name) != (expected or {}).get(name)
    )
    assert not changed, (
        f"launches changed for {changed}; review the diff, then rewrite {SNAPSHOT.name}"
    )


def test_every_gateway_launch_names_its_model_whole(
    derived_launches: dict[str, Any],
) -> None:
    """A gateway key allows one exact model name, so no launch may shorten it."""
    shortened = []
    for name, case in derived_launches.items():
        alias = next(
            (a for label, a in _ALIASES.items() if name.endswith(f" | {label}")), ""
        )
        sent = json.dumps([case.get("exec"), case.get("uploads")])
        # The name minus its first segment must not stand alone anywhere.
        tail = alias.partition("/")[2]
        if alias and (alias not in sent or (tail and tail in sent.replace(alias, ""))):
            shortened.append(name)
    assert not shortened, f"the gateway model is not sent whole by {sorted(shortened)}"
    # An endpoint a launch gets (goose's host) is a snapshot row, reviewed as a diff;
    # the fork's own test holds the rule that builds it.


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory(dir=Path.home() / ".cache") as scratch:
        SNAPSHOT.write_text(
            json.dumps(_derive(Path(scratch)), indent=2, sort_keys=True) + "\n"
        )
