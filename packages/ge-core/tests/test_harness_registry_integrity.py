"""Retained harness-registry integrity coverage."""

from __future__ import annotations

import json
import multiprocessing
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ge_core.harbor import harness_registry, import_environment, provider_support
from ge_core.harbor.harness_registry import (
    SMOKE_PROOF_SCHEMA_VERSION,
    GatewaySmokeProof,
    HarnessRegistryView,
    discover_harness_registry,
    gateway_smoke_proof_from_trial_result,
    record_gateway_smoke_proof,
    refresh_harness_registry,
    write_harness_registry,
)
from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.harbor.provider_support import PINNED_HARNESS_PROVIDER_SUPPORT
from ge_core.ports.gateway_route import GatewayProtocol

# Pre-load Harbor's LiteLLM module at collection so the one-time import is not
# charged to the first registry discovery test; skip in spawned lock-holder workers.
if multiprocessing.current_process().name == "MainProcess":
    with local_litellm_model_cost_map():
        import harbor.llms.litellm_config as _harbor_litellm_config  # noqa: F401


@pytest.fixture(scope="module")
def discovered_registry() -> dict[str, object]:
    """Discover the unchanged installed Harbor registry once for read-only callers."""
    return discover_harness_registry(generated_at=datetime(2026, 9, 2, 12, tzinfo=UTC))


def _snapshot_at(base: dict[str, object], generated_at: datetime) -> dict[str, object]:
    """Return a mutable copy of *base* stamped at *generated_at* with a valid digest."""
    copy = deepcopy(base)
    copy["generated_at"] = (
        generated_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
    )
    copy["digest"] = harness_registry._snapshot_digest(copy)
    return copy


@pytest.fixture
def fresh_registry_time(monkeypatch: pytest.MonkeyPatch) -> datetime:
    now = datetime(2026, 9, 2, 12, tzinfo=UTC)
    monkeypatch.setattr(harness_registry, "_utcnow", lambda: now)
    return now


def _hold_registry_refresh_lock(
    path: str,
    snapshot: dict[str, object],
    ready: multiprocessing.synchronize.Event,
    release: multiprocessing.synchronize.Event,
) -> None:
    snapshot_path = Path(path)
    with harness_registry._registry_refresh_lock(snapshot_path):
        ready.set()
        assert release.wait(timeout=5)
        write_harness_registry(snapshot_path, snapshot)


def test_refresh_rebuilds_snapshot_when_retained_payload_does_not_match_digest(
    tmp_path: Path, discovered_registry: dict[str, object]
) -> None:
    path = tmp_path / "harnesses.json"
    snapshot = _snapshot_at(discovered_registry, datetime(2026, 8, 29, 12, tzinfo=UTC))
    snapshot["harnesses"][0]["name"] = "tampered"
    write_harness_registry(path, snapshot)

    result = refresh_harness_registry(path, now=datetime(2026, 8, 29, 13, tzinfo=UTC))

    assert result.refreshed is True
    retained = json.loads(path.read_text(encoding="utf-8"))
    assert retained["harnesses"][0]["name"] == "oracle"


def test_refresh_rebuilds_v3_snapshot_before_gateway_preflight_reuses_it(
    tmp_path: Path,
    fresh_registry_time: datetime,
    discovered_registry: dict[str, object],
) -> None:
    path = tmp_path / "harnesses.json"
    now = fresh_registry_time
    snapshot = _snapshot_at(discovered_registry, now)
    snapshot["schema_version"] = 3
    for row in snapshot["harnesses"]:
        row.pop("gateway_blocker")
        row.pop("gateway_channel")
        row.pop("external_cli")
    snapshot["digest"] = harness_registry._snapshot_digest(snapshot)
    write_harness_registry(path, snapshot)

    result = refresh_harness_registry(path, now=now)

    assert result.refreshed is True
    plan = result.view().gateway_smoke_plan(
        "codex", "openrouter/inclusionai/ling-3.0-flash-fin:free"
    )
    assert plan.harbor_model == "openai/openrouter/inclusionai/ling-3.0-flash-fin:free"
    copilot = result.view().gateway_smoke_plan("copilot-cli", _LING)
    assert copilot.delivery().api_key_env == "COPILOT_PROVIDER_API_KEY"


@pytest.mark.parametrize("retained_payload", [[], "not-a-snapshot", 1])
def test_refresh_rebuilds_when_retained_json_is_not_an_object(
    tmp_path: Path,
    retained_payload: object,
) -> None:
    path = tmp_path / "harnesses.json"
    path.write_text(json.dumps(retained_payload), encoding="utf-8")

    result = refresh_harness_registry(path, now=datetime(2026, 8, 29, 13, tzinfo=UTC))

    assert result.refreshed is True
    retained = json.loads(path.read_text(encoding="utf-8"))
    assert retained["schema_version"] == harness_registry.SCHEMA_VERSION
    assert retained["harnesses"][0]["name"] == "oracle"


def test_refresh_rebuilds_when_retained_freshness_timestamp_is_tampered(
    tmp_path: Path, discovered_registry: dict[str, object]
) -> None:
    path = tmp_path / "harnesses.json"
    now = datetime(2026, 8, 29, 12, tzinfo=UTC)
    snapshot = _snapshot_at(discovered_registry, now - timedelta(days=2))
    snapshot["generated_at"] = now.isoformat().replace("+00:00", "Z")
    write_harness_registry(path, snapshot)

    result = refresh_harness_registry(path, now=now)

    assert result.refreshed is True


def test_concurrent_non_force_refresh_reuses_the_waited_for_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    discovered_registry: dict[str, object],
) -> None:
    path = tmp_path / "harnesses.json"
    now = datetime(2026, 8, 29, 13, tzinfo=UTC)
    discovered = _snapshot_at(discovered_registry, now)
    first_entered = threading.Event()
    release_first = threading.Event()
    calls: list[int] = []

    def blocking_discovery(
        *, generated_at: datetime | None = None
    ) -> dict[str, object]:
        calls.append(len(calls))
        if len(calls) == 1:
            first_entered.set()
            assert release_first.wait(timeout=2)
        return deepcopy(discovered)

    monkeypatch.setattr(
        harness_registry, "discover_harness_registry", blocking_discovery
    )
    original_refresh_lock = harness_registry._registry_refresh_lock
    lock_contenders = 0
    lock_contenders_guard = threading.Lock()
    second_waiting = threading.Event()

    @contextmanager
    def observed_refresh_lock(lock_path: Path) -> Iterator[None]:
        nonlocal lock_contenders
        with lock_contenders_guard:
            lock_contenders += 1
            if lock_contenders == 2:
                second_waiting.set()
        with original_refresh_lock(lock_path):
            yield

    monkeypatch.setattr(
        harness_registry, "_registry_refresh_lock", observed_refresh_lock
    )
    results: list[harness_registry.HarnessRegistryRefresh] = []
    errors: list[BaseException] = []

    def refresh() -> None:
        try:
            results.append(refresh_harness_registry(path, now=now))
        except BaseException as error:  # pragma: no cover - asserted below
            errors.append(error)

    first = threading.Thread(target=refresh)
    second = threading.Thread(target=refresh)
    first.start()
    assert first_entered.wait(timeout=2)
    second.start()
    assert second_waiting.wait(timeout=2)
    assert second.is_alive(), "waiting refresh bypassed process serialization"
    release_first.set()
    first.join(timeout=2)
    second.join(timeout=2)

    assert not first.is_alive() and not second.is_alive()
    assert errors == []
    assert calls == [0]
    assert {result.status for result in results} == {"refreshed", "current"}


def test_refresh_waits_for_another_process_holding_the_snapshot_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    discovered_registry: dict[str, object],
) -> None:
    path = tmp_path / "harnesses.json"
    now = datetime(2026, 8, 29, 13, tzinfo=UTC)
    discovered = _snapshot_at(discovered_registry, now)

    def discovery_must_not_run(
        *, generated_at: datetime | None = None
    ) -> dict[str, object]:
        raise AssertionError("waiter did not reuse the cross-process refresh")

    monkeypatch.setattr(
        harness_registry,
        "discover_harness_registry",
        discovery_must_not_run,
    )
    context = multiprocessing.get_context("spawn")
    ready = context.Event()
    release = context.Event()
    holder = context.Process(
        target=_hold_registry_refresh_lock,
        args=(str(path), discovered, ready, release),
    )
    holder.start()
    assert ready.wait(timeout=5)

    results: list[harness_registry.HarnessRegistryRefresh] = []
    original_refresh_lock = harness_registry._registry_refresh_lock
    waiter_entered = threading.Event()

    @contextmanager
    def observed_refresh_lock(lock_path: Path) -> Iterator[None]:
        waiter_entered.set()
        with original_refresh_lock(lock_path):
            yield

    monkeypatch.setattr(
        harness_registry, "_registry_refresh_lock", observed_refresh_lock
    )
    waiter = threading.Thread(
        target=lambda: results.append(refresh_harness_registry(path, now=now))
    )
    waiter.start()
    assert waiter_entered.wait(timeout=2)
    assert waiter.is_alive(), "refresh bypassed the cross-process snapshot lock"
    release.set()
    holder.join(timeout=5)
    waiter.join(timeout=5)

    assert holder.exitcode == 0
    assert not waiter.is_alive()
    assert results[0].status == "current"
    assert results[0].snapshot["digest"] == discovered["digest"]


def test_failed_refresh_does_not_overwrite_a_newer_successful_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    discovered_registry: dict[str, object],
) -> None:
    path = tmp_path / "harnesses.json"
    now = datetime(2026, 8, 29, 13, tzinfo=UTC)
    retained = _snapshot_at(discovered_registry, now - timedelta(days=2))
    write_harness_registry(path, retained)
    newer = _snapshot_at(discovered_registry, now)

    @contextmanager
    def newer_refresh_completes_before_lock_acquisition(
        lock_path: Path,
    ) -> Iterator[None]:
        assert lock_path == path
        write_harness_registry(path, deepcopy(newer))
        yield

    def failed_waiter_discovery(
        *, generated_at: datetime | None = None
    ) -> dict[str, object]:
        raise RuntimeError("stale refresh failed")

    monkeypatch.setattr(
        harness_registry,
        "_registry_refresh_lock",
        newer_refresh_completes_before_lock_acquisition,
    )
    monkeypatch.setattr(
        harness_registry, "discover_harness_registry", failed_waiter_discovery
    )

    result = refresh_harness_registry(path, force=True, now=now)

    assert result.status == "current"
    assert result.snapshot["digest"] == newer["digest"]
    assert json.loads(path.read_text(encoding="utf-8")) == newer


def test_litellm_environment_override_is_serialized_and_restored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setting = "LITELLM_LOCAL_MODEL_COST_MAP"
    monkeypatch.setenv(setting, "false")
    first_entered = threading.Event()
    release_first = threading.Event()
    second_waiting = threading.Event()
    observed: list[str | None] = []
    original_serialized_imports = import_environment.serialized_harbor_imports
    import_contenders = 0
    import_contenders_guard = threading.Lock()

    @contextmanager
    def observed_serialized_imports() -> Iterator[None]:
        nonlocal import_contenders
        with import_contenders_guard:
            import_contenders += 1
            if import_contenders == 2:
                second_waiting.set()
        with original_serialized_imports():
            yield

    monkeypatch.setattr(
        import_environment, "serialized_harbor_imports", observed_serialized_imports
    )

    def use_override(*, wait: bool) -> None:
        with local_litellm_model_cost_map():
            observed.append(os.environ.get(setting))
            if wait:
                first_entered.set()
                assert release_first.wait(timeout=2)

    first = threading.Thread(target=use_override, kwargs={"wait": True})
    second = threading.Thread(target=use_override, kwargs={"wait": False})
    first.start()
    assert first_entered.wait(timeout=2)
    second.start()
    assert second_waiting.wait(timeout=2)
    assert second.is_alive(), "environment override bypassed process serialization"
    assert observed == ["true"]
    release_first.set()
    first.join(timeout=2)
    second.join(timeout=2)

    assert not first.is_alive() and not second.is_alive()
    assert observed == ["true", "true"]
    assert os.environ[setting] == "false"


def test_discovery_survives_a_pin_bump_that_only_moves_agent_source(
    monkeypatch, fresh_registry_time
) -> None:
    """A new agent digest alone is provenance, not drift (ruling 2026-09-30)."""
    installed = provider_support.rederive_harness_provider_support()
    moved = {
        name: replace(row, source_sha256="e" * 64) for name, row in installed.items()
    }
    monkeypatch.setattr(
        harness_registry, "rederive_harness_provider_support", lambda: moved
    )

    snapshot = discover_harness_registry(generated_at=fresh_registry_time)

    codex = next(row for row in snapshot["harnesses"] if row["name"] == "codex")
    assert codex["source_sha256"] == "e" * 64


def test_discovery_refuses_provider_facts_that_drifted_from_installed_harbor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(harness_registry, "rederive_harness_provider_support", dict)

    with pytest.raises(RuntimeError, match="provider support drifted"):
        discover_harness_registry()


def test_direct_routing_declaration_is_rederived_from_its_entry_point(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS

    binding = CUSTOM_AGENT_BINDINGS[0]
    assert provider_support._custom_routing_symbol_is_called(binding)
    assert not provider_support._custom_routing_symbol_is_called(
        replace(binding, routing_symbol="removed_routing_symbol")
    )

    def scoped_model_kwargs() -> None:
        return None

    class UnusedRoutingHelper:
        def run(self) -> None:
            return None

        def unused(self) -> None:
            scoped_model_kwargs()

    monkeypatch.setattr(
        provider_support, "custom_agent_source_sha256", lambda *_args, **_kwargs: "a"
    )
    assert not provider_support._custom_routing_symbol_is_called(
        binding, agent_class=UnusedRoutingHelper
    )


def test_custom_agent_loader_owns_the_local_litellm_import_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ge_core.harbor import custom_agent_loader
    from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS

    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "false")
    original_import = custom_agent_loader.import_module

    def guarded_import(module_name: str):
        assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "true"
        return original_import(module_name)

    monkeypatch.setattr(custom_agent_loader, "import_module", guarded_import)
    custom_agent_loader.load_custom_agent_class(CUSTOM_AGENT_BINDINGS[0])

    assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "false"


def test_direct_admission_blocker_changes_its_source_identity() -> None:
    from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS
    from ge_core.harbor.source_identity import custom_agent_source_sha256

    binding = CUSTOM_AGENT_BINDINGS[0]
    blocked = replace(binding, admission_blocker="operator disabled this route")

    assert custom_agent_source_sha256(blocked) != custom_agent_source_sha256(binding)


def test_run_sampling_fields_change_a_direct_agents_source_identity() -> None:
    """The binding decides which request parameters the agent takes from a run."""
    from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS
    from ge_core.harbor.source_identity import custom_agent_source_sha256

    binding = next(b for b in CUSTOM_AGENT_BINDINGS if not b.run_sampling_fields)
    bound = replace(binding, run_sampling_fields=("temperature",))

    assert custom_agent_source_sha256(bound) != custom_agent_source_sha256(binding)


def test_direct_admission_plan_uses_the_local_litellm_import_map(
    monkeypatch: pytest.MonkeyPatch,
    fresh_registry_time: datetime,
    discovered_registry: dict[str, object],
) -> None:
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "false")
    snapshot = _snapshot_at(discovered_registry, fresh_registry_time)
    view = HarnessRegistryView.from_snapshot(snapshot)
    original_loader = harness_registry.load_custom_agent_class

    def guarded_loader(binding):
        assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "true"
        return original_loader(binding)

    monkeypatch.setattr(harness_registry, "load_custom_agent_class", guarded_loader)

    view.gateway_smoke_plan("archipelago-loop", _LING)

    assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "false"


def test_discovery_retains_route_mechanism_separately_from_credential_channel(
    discovered_registry: dict[str, object],
) -> None:
    snapshot = discovered_registry
    by_name = {row["name"]: row for row in snapshot["harnesses"]}

    assert by_name["nop"]["classification"] == "credentialless"
    assert by_name["nop"]["routing_mechanism"] == "credentialless"
    assert by_name["claude-code"]["classification"] == "subscription-cli"
    assert by_name["claude-code"]["routing_mechanism"] == "external_cli"
    assert by_name["aider"]["classification"] == "shared-routing"
    assert by_name["aider"]["routing_mechanism"] == "resolved_model_connection"
    assert by_name["grok-build"]["classification"] == "adapter-routing"
    assert by_name["grok-build"]["routing_mechanism"] == "agent_env"
    assert by_name["hermes"]["classification"] == "adapter-routing"
    assert by_name["terminus-2"]["routing_mechanism"] == "resolved_model_connection"
    assert by_name["computer-1"]["routing_mechanism"] == "resolved_model_connection"


def test_discovery_retains_source_protocol_but_not_an_unrun_smoke(
    discovered_registry: dict[str, object],
) -> None:
    snapshot = discovered_registry
    by_name = {row["name"]: row for row in snapshot["harnesses"]}

    assert by_name["goose"]["gateway_protocol"] == "openai_compatible"
    assert by_name["goose"]["gateway_smoke_proven"] is False
    assert by_name["aider"]["gateway_protocol"] == "openai_compatible"
    assert by_name["aider"]["gateway_smoke_proven"] is False


_LING = "openrouter/inclusionai/ling-3.0-flash-fin:free"
_NOT_EXTERNAL_CLIS = {"oracle", "nop", "terminus-2", "computer-1", "dspy-rlm"}


def test_every_external_cli_has_exactly_one_gateway_verdict(
    discovered_registry: dict[str, object],
) -> None:
    """Source-proven route or one precise blocker, never neither nor both."""
    from harbor.agents.factory import AgentFactory

    from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS

    snapshot = discovered_registry
    external = [row for row in snapshot["harnesses"] if row["external_cli"]]

    builtins = {name.value for name in AgentFactory._AGENT_MAP}
    direct = {binding.name for binding in CUSTOM_AGENT_BINDINGS}
    assert len(snapshot["harnesses"]) == len(builtins | direct)
    assert {row["name"] for row in snapshot["harnesses"]} == builtins | direct
    assert {row["name"] for row in external} == builtins - _NOT_EXTERNAL_CLIS
    for row in external:
        proven = row["gateway_protocol"] != "unproven"
        blocked = row["gateway_blocker"] is not None
        assert proven != blocked, row["name"]
        assert (row["gateway_channel"] is not None) is proven, row["name"]
        support = PINNED_HARNESS_PROVIDER_SUPPORT[row["name"]]
        assert support.gateway_evidence, row["name"]
    for row in snapshot["harnesses"]:
        if not row["external_cli"]:
            assert row["gateway_blocker"] is None, row["name"]
            assert row["name"] in _NOT_EXTERNAL_CLIS | direct
            if row["name"] in direct:
                assert row["gateway_protocol"] == "openai_compatible"
                assert row["gateway_channel"] is not None
                assert row["classification"] == "shared-routing"
                assert row["routing_mechanism"] == "resolved_model_connection"


def test_gateway_blockers_are_dropped_when_their_source_evidence_moves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = provider_support._module_source

    def moved(module: str) -> str:
        source = original(module)
        if module == "harbor.agents.installed.cursor_cli":
            return ""

        return source

    monkeypatch.setattr(provider_support, "_module_source", moved)
    with local_litellm_model_cost_map():
        rederived = provider_support.rederive_harness_provider_support()

    assert PINNED_HARNESS_PROVIDER_SUPPORT["cursor-cli"].gateway_blocker is not None
    assert rederived["cursor-cli"].gateway_blocker is None
    assert rederived["cursor-cli"] != PINNED_HARNESS_PROVIDER_SUPPORT["cursor-cli"]


def test_an_explicit_handoff_records_every_provider_its_source_configures() -> None:
    """Own-key plan 2026-10-22: opencode configures anthropic and google besides
    openai, so its row accepts all three instead of OpenAI alone."""
    with local_litellm_model_cost_map():
        rederived = provider_support.rederive_harness_provider_support()

    assert rederived["opencode"].accepted_providers == {"anthropic", "google", "openai"}
    assert rederived["mini-swe-agent"].accepted_providers == {"openai"}


def test_rederive_parses_each_module_once_per_call_without_cross_call_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each rederive call parses a module once and never reuses ASTs across calls."""
    import ast

    real_parse = ast.parse
    parsed_this_call: list[str] = []

    def spy_parse(source: str, *args: object, **kwargs: object) -> ast.AST:
        """Record each parsed source string and delegate to real `ast.parse`."""
        parsed_this_call.append(source)
        return real_parse(source, *args, **kwargs)  # type: ignore[arg-type]

    row = PINNED_HARNESS_PROVIDER_SUPPORT["codex"]
    monkeypatch.setattr(
        provider_support, "PINNED_HARNESS_PROVIDER_SUPPORT", {"codex": row}
    )
    monkeypatch.setattr(provider_support.ast, "parse", spy_parse)

    first = provider_support.rederive_harness_provider_support()
    assert len(parsed_this_call) == 1
    assert first["codex"].accepted_providers == row.accepted_providers

    second = provider_support.rederive_harness_provider_support()
    assert len(parsed_this_call) == 2
    assert second["codex"].accepted_providers == row.accepted_providers


def test_codex_leaves_the_gateway_workflow_if_its_provider_turns_openai(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex review, PR 1063: a pin that names the built-in OpenAI provider again
    brings back server-side compaction, so codex's gateway route is unproven."""
    original = provider_support._module_source

    def openai_again(module: str) -> str:
        """The pinned codex source with its gateway provider renamed to openai."""
        source = original(module)
        if module == "harbor.agents.installed.codex":
            return source.replace(
                '_GATEWAY_PROVIDER = "harbor_gateway"', '_GATEWAY_PROVIDER = "openai"'
            )
        return source

    monkeypatch.setattr(provider_support, "_module_source", openai_again)
    with local_litellm_model_cost_map():
        rederived = provider_support.rederive_harness_provider_support()

    assert rederived["codex"].gateway_protocol is GatewayProtocol.UNPROVEN


def test_codex_enters_the_gateway_workflow_on_the_forked_pin(
    fresh_registry_time: datetime,
    discovered_registry: dict[str, object],
) -> None:
    snapshot = _snapshot_at(discovered_registry, fresh_registry_time)
    view = HarnessRegistryView.from_snapshot(snapshot)
    codex = view.row_for("codex")

    assert codex.classification.value == "subscription-cli"
    assert codex.gateway_blocker is None
    assert codex.gateway_protocol is GatewayProtocol.OPENAI_COMPATIBLE
    plan = view.gateway_smoke_plan("codex", _LING)
    assert plan.harbor_model == f"openai/{_LING}"
    assert plan.delivery().api_key_env == "OPENAI_API_KEY"
    with pytest.raises(ValueError, match="awaiting a retained LiteLLM smoke run"):
        view.platform_litellm_plan(("codex",), _LING)


@pytest.mark.parametrize(
    ("harness", "api_key_env", "harbor_model", "kwargs_keys"),
    [
        ("kimi-code", "KIMI_MODEL_API_KEY", _LING, set()),
        (
            "deerflow",
            "OPENROUTER_API_KEY",
            f"openrouter/{_LING}",
            {"openrouter_base_url"},
        ),
        ("nemo-agent", "LITELLM_API_KEY", f"openai/{_LING}", {"llm_type"}),
        ("grok-build", "OPENAI_API_KEY", f"openai/{_LING}", {"model_api_format"}),
        ("vibe", "OPENAI_API_KEY", f"openai/{_LING}", set()),
        ("openhands-sdk", "LLM_API_KEY", f"openai/{_LING}", set()),
    ],
)
def test_registry_rows_carry_each_harness_delivery_channel(
    harness: str,
    api_key_env: str,
    harbor_model: str,
    kwargs_keys: set[str],
    fresh_registry_time: datetime,
    discovered_registry: dict[str, object],
) -> None:
    view = HarnessRegistryView.from_snapshot(
        _snapshot_at(discovered_registry, fresh_registry_time)
    )
    plan = view.gateway_smoke_plan(harness, _LING)
    channel = plan.delivery()

    assert plan.harbor_model == harbor_model
    assert channel.api_key_env == api_key_env
    assert set(channel.agent_kwargs) == kwargs_keys
    env = channel.runtime_env(key="k", base_url="http://gateway:4000")
    assert env[api_key_env] == "k"
    assert env[channel.base_url_env] == "http://gateway:4000/v1"
    kwargs = channel.agent_kwargs_for(
        base_url="http://gateway:4000", gateway_model=_LING
    )
    assert "{base_url}" not in json.dumps(kwargs)


def test_mixed_delivery_channels_cannot_share_one_gateway_job(
    fresh_registry_time: datetime,
    discovered_registry: dict[str, object],
) -> None:
    view = HarnessRegistryView.from_snapshot(
        _snapshot_at(discovered_registry, fresh_registry_time)
    )
    with pytest.raises(ValueError, match="one delivery channel"):
        # The operator seam plans one harness; the ordered-run seam is the
        # same private planner with the smoke requirement switched on.
        view._litellm_plan(("codex", "kimi-code"), _LING, require_smoke=False)


def _goose_smoke_proof(*, source_sha256: str) -> GatewaySmokeProof:
    return GatewaySmokeProof(
        recorded_at=datetime(2026, 8, 30, 15, tzinfo=UTC),
        harness="goose",
        harness_source_sha256=source_sha256,
        provider="openrouter",
        gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
        harbor_model="openai/openrouter/inclusionai/ling-3.0-flash-fin:free",
        protocol=GatewayProtocol.OPENAI_COMPATIBLE,
        harbor_source=harness_registry._current_source(),
        trial_id="72f348f9-0c98-4ee0-85df-70d84b31b6ab",
        trial_result_sha256="sha256:" + "a" * 64,
    )


def test_refresh_consumes_a_matching_retained_gateway_smoke(tmp_path: Path) -> None:
    path = tmp_path / "harnesses.json"
    proof_path = tmp_path / "gateway-smokes.json"
    source_sha256 = harness_registry.installed_source_sha256("goose")
    record_gateway_smoke_proof(
        proof_path, _goose_smoke_proof(source_sha256=source_sha256)
    )

    result = refresh_harness_registry(path, smoke_proof_path=proof_path, force=True)

    goose = next(row for row in result.snapshot["harnesses"] if row["name"] == "goose")
    assert goose["gateway_smoke_proven"] is True
    assert goose["gateway_smoke_model"] == (
        "openrouter/inclusionai/ling-3.0-flash-fin:free"
    )
    view = HarnessRegistryView.from_snapshot(result.snapshot)
    assert (
        view.platform_litellm_plan(
            ("goose",), "openrouter/inclusionai/ling-3.0-flash-fin:free"
        ).gateway_model
        == "openrouter/inclusionai/ling-3.0-flash-fin:free"
    )
    expanded = view.platform_litellm_plan(("goose",), "openrouter/openai/gpt-4.1")
    assert expanded.gateway_model == "openrouter/openai/gpt-4.1"
    other_proven = {
        row["name"]
        for row in result.snapshot["harnesses"]
        if row["gateway_smoke_proven"] is True and row["name"] != "goose"
    }
    assert other_proven == set()
    with pytest.raises(ValueError, match="awaiting a retained LiteLLM smoke run"):
        view.platform_litellm_plan(
            ("grok-build",), "openrouter/inclusionai/ling-3.0-flash-fin:free"
        )


@pytest.mark.parametrize(
    "mutate",
    [
        lambda proof: replace(proof, harness_source_sha256="0" * 64),
        lambda proof: replace(
            proof, harbor_source={**proof.harbor_source, "harbor_version": "0.21.0"}
        ),
        lambda proof: replace(
            proof,
            harness_source_sha256="0" * 64,
            harbor_source={
                **proof.harbor_source,
                "harbor_pin": "https://github.com/davidbzyk/harbor-patches@" + "a" * 40,
                "installed_harbor_commit": "a" * 40,
            },
        ),
    ],
)
def test_pin_bump_keeps_a_retained_gateway_smoke_proven_and_launchable(
    tmp_path: Path, mutate
) -> None:
    """A proof from another pin or digest stays admissible (ruling 2026-09-30)."""
    path = tmp_path / "harnesses.json"
    proof_path = tmp_path / "gateway-smokes.json"
    source_sha256 = harness_registry.installed_source_sha256("goose")
    record_gateway_smoke_proof(
        proof_path, mutate(_goose_smoke_proof(source_sha256=source_sha256))
    )

    result = refresh_harness_registry(path, smoke_proof_path=proof_path, force=True)

    goose = next(row for row in result.snapshot["harnesses"] if row["name"] == "goose")
    assert goose["gateway_smoke_proven"] is True
    assert goose["gateway_smoke_model"] == _LING
    view = HarnessRegistryView.from_snapshot(result.snapshot)
    assert view.platform_litellm_plan(("goose",), _LING).gateway_model == _LING


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"provider": "openai"}, "provider is not registered"),
        ({"gateway_model": "openai/gpt-5.4"}, "match its platform provider"),
        ({"protocol": GatewayProtocol.UNPROVEN}, "protocol unproven is not executable"),
    ],
)
def test_gateway_smoke_refuses_an_invalid_route_identity(change, message) -> None:
    source_sha256 = harness_registry.installed_source_sha256("goose")

    with pytest.raises(ValueError, match=message):
        replace(_goose_smoke_proof(source_sha256=source_sha256), **change)


@pytest.mark.parametrize("corruption", ["json", "digest", "schema", "row"])
def test_record_gateway_smoke_refuses_to_replace_an_invalid_ledger(
    tmp_path: Path, corruption: str
) -> None:
    path = tmp_path / "gateway-smokes.json"
    if corruption == "json":
        path.write_text("{")
    else:
        ledger = {
            "schema_version": SMOKE_PROOF_SCHEMA_VERSION,
            "proofs": [],
        }
        if corruption == "schema":
            ledger["schema_version"] = 999
        if corruption == "row":
            ledger["proofs"] = [{"harness": "goose"}]
        ledger["digest"] = harness_registry._proof_ledger_digest(ledger)
        if corruption == "digest":
            ledger["digest"] = "sha256:" + "0" * 64
        path.write_text(json.dumps(ledger))
    original = path.read_bytes()
    source_sha256 = harness_registry.installed_source_sha256("goose")

    with pytest.raises(ValueError, match="existing gateway smoke ledger is invalid"):
        record_gateway_smoke_proof(
            path, _goose_smoke_proof(source_sha256=source_sha256)
        )

    assert path.read_bytes() == original


def _successful_goose_trial() -> bytes:
    return json.dumps(
        {
            "id": "72f348f9-0c98-4ee0-85df-70d84b31b6ab",
            "finished_at": "2026-08-30T15:00:00Z",
            "exception_info": None,
            "verifier_result": {"rewards": {"reward": 1.0}},
            "agent_info": {
                "name": "goose",
                "model_info": {
                    "provider": "openai",
                    "name": "openrouter/inclusionai/ling-3.0-flash-fin:free",
                },
            },
            "agent_result": {"n_input_tokens": 12, "n_output_tokens": 3},
            "config": {
                "agent": {
                    "name": "goose",
                    "model_name": (
                        "openai/openrouter/inclusionai/ling-3.0-flash-fin:free"
                    ),
                }
            },
        }
    ).encode()


def test_successful_trial_result_becomes_digest_bound_smoke_proof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_at = datetime(2026, 8, 30, 16, tzinfo=UTC)
    monkeypatch.setattr(harness_registry, "_utcnow", lambda: recorded_at)
    proof = gateway_smoke_proof_from_trial_result(
        _successful_goose_trial(),
        harness="goose",
        gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
        protocol=GatewayProtocol.OPENAI_COMPATIBLE,
    )

    assert proof.trial_id == "72f348f9-0c98-4ee0-85df-70d84b31b6ab"
    assert proof.recorded_at == recorded_at
    assert proof.trial_result_sha256.startswith("sha256:")
    assert proof.harbor_source == harness_registry._current_source()


def test_claude_trial_result_preserves_exact_gateway_identity() -> None:
    payload = json.dumps(
        {
            "id": "1424e193-46c1-4d22-9722-90176ee07ae8",
            "finished_at": "2026-09-02T00:15:38Z",
            "exception_info": None,
            "verifier_result": {"rewards": {"reward": 1.0}},
            "agent_info": {
                "name": "claude-code",
                "model_info": {
                    "provider": "anthropic",
                    "name": "inclusionai/ling-3.0-flash-fin:free",
                },
            },
            "agent_result": {"n_input_tokens": 48635, "n_output_tokens": 251},
            "config": {
                "agent": {
                    "name": "claude-code",
                    "model_name": "openrouter/inclusionai/ling-3.0-flash-fin:free",
                }
            },
        }
    ).encode()

    proof = gateway_smoke_proof_from_trial_result(
        payload,
        harness="claude-code",
        gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
        protocol=GatewayProtocol.ANTHROPIC_COMPATIBLE,
    )

    assert proof.harbor_model == "openrouter/inclusionai/ling-3.0-flash-fin:free"
    assert proof.trial_id == "1424e193-46c1-4d22-9722-90176ee07ae8"


def test_a_verbatim_model_harness_reports_no_provider_for_a_self_hosted_alias() -> None:
    """Recorded from the live kimi-code smoke (2026-09-15): the CLI receives the
    slash-free alias verbatim and Harbor records `provider: null`."""
    alias = "sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66"
    payload = json.dumps(
        {
            "id": "b4f9d2c1-6b1e-4d64-9f0a-1d2e3f4a5b6c",
            "finished_at": "2026-09-15T21:20:11Z",
            "exception_info": None,
            "verifier_result": {"rewards": {"reward": 1.0}},
            "agent_info": {
                "name": "kimi-code",
                "version": "0.43.1",
                "model_info": {"name": alias, "provider": None},
            },
            "agent_result": {"n_input_tokens": None, "n_output_tokens": None},
            "config": {"agent": {"name": "kimi-code", "model_name": alias}},
        }
    ).encode()

    proof = gateway_smoke_proof_from_trial_result(
        payload,
        harness="kimi-code",
        gateway_model=alias,
        protocol=GatewayProtocol.OPENAI_COMPATIBLE,
    )

    assert proof.harbor_model == alias and proof.provider == "self-hosted"


def test_refresh_reloads_proofs_after_acquiring_registry_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "harnesses.json"
    source_sha256 = harness_registry.installed_source_sha256("goose")
    proof = _goose_smoke_proof(source_sha256=source_sha256)
    reads = iter([((), None), ((proof,), "sha256:new"), ((proof,), "sha256:new")])
    monkeypatch.setattr(
        harness_registry, "_read_gateway_smoke_proofs", lambda _path: next(reads)
    )

    result = refresh_harness_registry(path, force=True)

    goose = next(row for row in result.snapshot["harnesses"] if row["name"] == "goose")
    assert goose["gateway_smoke_proven"] is True
    assert result.snapshot["smoke_proofs_digest"] == "sha256:new"


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        (("exception_info",), {"type": "RuntimeError"}, "exception=RuntimeError"),
        (("agent_result",), None, "did not succeed"),
        (("agent_info", "name"), "codex", "harness identity"),
        (("agent_info", "model_info", "provider"), "openrouter", "model identity"),
        (("config", "agent", "model_name"), "openai/wrong", "model identity"),
    ],
)
def test_gateway_smoke_refuses_trial_result_that_does_not_prove_route(
    path, value, message
) -> None:
    trial = json.loads(_successful_goose_trial())
    target = trial
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value

    with pytest.raises(ValueError, match=message):
        gateway_smoke_proof_from_trial_result(
            json.dumps(trial).encode(),
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            protocol=GatewayProtocol.OPENAI_COMPATIBLE,
        )


@pytest.mark.parametrize(
    ("verifier_result", "trial_extra", "expected_fragment"),
    [
        ({"rewards": {"reward": 0.0}}, {}, "reward=0.0"),
        ({"rewards": {"reward": 0.25}}, {}, "reward=0.25"),
        ({"rewards": {"reward": None}}, {}, "reward=None"),
        ({"rewards": {"reward": True}}, {}, "reward=True"),
        ({"rewards": {"reward": "sk-secret-value"}}, {}, "reward=<str>"),
        (None, {}, "reward=None"),
        ({"rewards": {"reward": 1.0}, "reward_valid": False}, {}, "reward_valid=False"),
        ({"rewards": {"reward": 1.0}}, {"reward_valid": False}, "reward_valid=False"),
    ],
)
def test_gateway_smoke_refuses_non_passing_reward_and_names_value(
    verifier_result, trial_extra, expected_fragment
) -> None:
    """Only an explicitly valid reward of 1.0 may produce a smoke proof."""
    trial = json.loads(_successful_goose_trial())
    trial["verifier_result"] = verifier_result
    trial.update(trial_extra)

    with pytest.raises(ValueError) as exc_info:
        gateway_smoke_proof_from_trial_result(
            json.dumps(trial).encode(),
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            protocol=GatewayProtocol.OPENAI_COMPATIBLE,
        )

    assert "reward" in str(exc_info.value)
    assert expected_fragment in str(exc_info.value)
    assert "sk-secret-value" not in str(exc_info.value)


def test_gateway_smoke_refuses_exception_without_leaking_secret_message() -> None:
    """Exception errors name the exception type without echoing raw messages."""
    trial = json.loads(_successful_goose_trial())
    trial["exception_info"] = {
        "exception_type": "AgentTimeoutError",
        "exception_message": "Authorization: Bearer sk-secret-leak",
    }

    with pytest.raises(ValueError) as exc_info:
        gateway_smoke_proof_from_trial_result(
            json.dumps(trial).encode(),
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            protocol=GatewayProtocol.OPENAI_COMPATIBLE,
        )

    assert "exception=AgentTimeoutError" in str(exc_info.value)
    assert "sk-secret-leak" not in str(exc_info.value)


def test_gateway_smoke_preserves_long_exception_type_name() -> None:
    """Long exception class names are kept verbatim rather than dropped by a cap."""
    long_type = "CustomHarborAdapterTransportVerificationTimeoutException" * 2
    trial = json.loads(_successful_goose_trial())
    trial["exception_info"] = {"exception_type": long_type}

    with pytest.raises(ValueError) as exc_info:
        gateway_smoke_proof_from_trial_result(
            json.dumps(trial).encode(),
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            protocol=GatewayProtocol.OPENAI_COMPATIBLE,
        )

    assert f"exception={long_type}" in str(exc_info.value)


@pytest.mark.parametrize(
    ("agent_result", "expected"),
    [
        ({"n_input_tokens": 12, "n_output_tokens": 3}, 15),
        ({"n_input_tokens": 0, "n_output_tokens": 0}, 0),
        ({"n_input_tokens": None, "n_output_tokens": None}, 0),
        ({"n_input_tokens": True, "n_output_tokens": False}, 0),
        (
            {
                "n_input_tokens": 0,
                "n_output_tokens": 0,
                "model_usage": {"m": {"prompt_tokens": 40, "completion_tokens": 7}},
            },
            47,
        ),
        (
            {
                "n_input_tokens": None,
                "n_output_tokens": None,
                "model_usage": {"m": {"n_input_tokens": 10, "n_output_tokens": 5}},
            },
            15,
        ),
    ],
)
def test_trial_agent_tokens_counts_top_level_and_model_usage(
    agent_result, expected
) -> None:
    """Token counting sums positive non-bool top-level or per-model usage."""
    trial = json.loads(_successful_goose_trial())
    trial["agent_result"] = agent_result
    assert harness_registry.trial_agent_tokens(json.dumps(trial).encode()) == expected


def test_refresh_seeds_proofs_from_a_committed_ledger_beneath_the_data_dir(
    tmp_path: Path,
) -> None:
    """A checkout-committed ledger promotes routes; the data-dir ledger wins."""
    path = tmp_path / "harnesses.json"
    proof_path = tmp_path / "gateway-smokes.json"
    seed_path = tmp_path / "okf" / "gateway-smokes.json"
    source_sha256 = harness_registry.installed_source_sha256("goose")
    record_gateway_smoke_proof(
        seed_path, _goose_smoke_proof(source_sha256=source_sha256)
    )

    seeded = refresh_harness_registry(path, seed_proof_path=seed_path, force=True)
    goose = seeded.view().by_name()["goose"]
    assert goose.gateway_smoke_proven is True
    assert goose.gateway_smoke_model == _LING
    assert str(seeded.snapshot["smoke_proofs_digest"]).startswith("seed:")

    # Without the seed the same data dir proves nothing.
    bare = refresh_harness_registry(path, force=True)
    assert bare.view().by_name()["goose"].gateway_smoke_proven is False

    # A newer data-dir proof for the same route key replaces the seeded one.
    newer = replace(
        _goose_smoke_proof(source_sha256=source_sha256),
        trial_id="trial-from-data-dir",
        recorded_at=_goose_smoke_proof(source_sha256=source_sha256).recorded_at
        + timedelta(minutes=1),
    )
    record_gateway_smoke_proof(proof_path, newer)
    merged = refresh_harness_registry(
        path, smoke_proof_path=proof_path, seed_proof_path=seed_path, force=True
    )
    assert merged.view().by_name()["goose"].gateway_smoke_proven is True
    assert "+seed:" in str(merged.snapshot["smoke_proofs_digest"])
    ledger = json.loads(proof_path.read_text())
    assert [row["trial_id"] for row in ledger["proofs"]] == ["trial-from-data-dir"]


def test_a_newer_proof_from_another_pin_wins_over_an_older_seed_proof(
    tmp_path: Path,
) -> None:
    """Route keys collide across pins; the newest admissible proof sets the model."""
    path = tmp_path / "harnesses.json"
    proof_path = tmp_path / "gateway-smokes.json"
    seed_path = tmp_path / "okf" / "gateway-smokes.json"
    source_sha256 = harness_registry.installed_source_sha256("goose")
    current = _goose_smoke_proof(source_sha256=source_sha256)
    record_gateway_smoke_proof(seed_path, current)
    other_pin = replace(
        current,
        harbor_source={**current.harbor_source, "installed_harbor_commit": "0" * 40},
        harness_source_sha256="f" * 64,
        gateway_model="openrouter/openai/gpt-4.1",
        harbor_model="openai/openrouter/openai/gpt-4.1",
        trial_id="trial-from-previous-pin",
        recorded_at=current.recorded_at + timedelta(days=1),
    )
    record_gateway_smoke_proof(proof_path, other_pin)

    result = refresh_harness_registry(
        path, smoke_proof_path=proof_path, seed_proof_path=seed_path, force=True
    )

    goose = result.view().by_name()["goose"]
    assert goose.gateway_smoke_proven is True
    assert goose.gateway_smoke_model == "openrouter/openai/gpt-4.1"


@pytest.mark.parametrize(
    "name", ["hermes", "kimi-cli", "cline-cli", "terminus-2", "computer-1", "dspy-rlm"]
)
def test_scoped_routes_bootstrap_but_require_runtime_proof(
    name, fresh_registry_time, discovered_registry: dict[str, object]
):
    snapshot = _snapshot_at(discovered_registry, fresh_registry_time)
    view = HarnessRegistryView.from_snapshot(snapshot)
    plan = view.gateway_smoke_plan(name, _LING)
    assert plan.harbor_model == f"openai/{_LING}"
    with pytest.raises(ValueError, match="awaiting a retained"):
        view.platform_litellm_plan((name,), _LING)


@pytest.mark.parametrize("name", ["terminus-2", "computer-1", "dspy-rlm"])
def test_host_client_credential_handoff_drift_rejects_route(name, monkeypatch):
    row = PINNED_HARNESS_PROVIDER_SUPPORT[name]
    original = provider_support._module_source

    def moved(module):
        source = original(module)
        if module == row.module:
            return source.replace("litellm_client_kwargs(", "unscoped_kwargs(")
        return source

    monkeypatch.setattr(provider_support, "_module_source", moved)
    with local_litellm_model_cost_map():
        derived = provider_support.rederive_harness_provider_support()[name]
    assert derived.gateway_protocol is GatewayProtocol.UNPROVEN
    assert derived.accepted_providers == frozenset()


def test_historical_model_mapping_does_not_poison_new_proofs(tmp_path: Path):
    path = tmp_path / "gateway-smokes.json"
    goose = _goose_smoke_proof(
        source_sha256=harness_registry.installed_source_sha256("goose")
    )
    historical = replace(
        goose,
        harness="nemo-agent",
        harbor_source={
            **goose.harbor_source,
            "installed_harbor_commit": "a" * 40,
            "harbor_pin": "https://github.com/davidbzyk/harbor-patches@" + "a" * 40,
        },
        # nemo-agent's route at that pin, when Harbor dropped one model segment.
        harbor_model=f"openai/openai/{_LING}",
    )
    record_gateway_smoke_proof(path, historical)
    record_gateway_smoke_proof(path, goose)
    proofs, digest = harness_registry._read_gateway_smoke_proofs(path)
    assert digest is not None
    assert historical in proofs
    result = refresh_harness_registry(
        tmp_path / "harnesses.json", smoke_proof_path=path, force=True
    )
    rows = {row["name"]: row for row in result.snapshot["harnesses"]}
    assert rows["goose"]["gateway_smoke_proven"] is True
    # A retained proof from an earlier pin keeps its harness proven (ruling 2026-09-30).
    assert rows["nemo-agent"]["gateway_smoke_proven"] is True
    with pytest.raises(ValueError, match="model mapping is incoherent"):
        replace(historical, harbor_source=goose.harbor_source)


@pytest.mark.parametrize("harness", ["terminus-2", "computer-1", "dspy-rlm"])
def test_litellm_scoped_resolver_is_required(harness: str) -> None:
    row = PINNED_HARNESS_PROVIDER_SUPPORT[harness]
    source = provider_support._module_source(row.module)
    assert (
        provider_support._derive_key_resolution(row, source)
        is provider_support.KeyResolution.MODEL_CONNECTION
    )
    altered = source.replace(
        "explicit_env=self._extra_env,", "explicit_env=os.environ,"
    )
    assert (
        provider_support._derive_key_resolution(row, altered)
        is provider_support.KeyResolution.UNDETERMINED
    )


def test_copilot_gateway_preserves_namespaced_model_and_scoped_credentials(
    discovered_registry: dict[str, object],
) -> None:
    view = HarnessRegistryView.from_snapshot(
        _snapshot_at(discovered_registry, datetime.now(UTC))
    )
    plan = view.gateway_smoke_plan("copilot-cli", _LING)
    assert plan.harbor_model == f"openai/{_LING}"
    delivery = plan.delivery()
    assert delivery.api_key_env == "COPILOT_PROVIDER_API_KEY"
    assert delivery.base_url_env == "COPILOT_PROVIDER_BASE_URL"
    assert delivery.runtime_env(
        key="trial-key", base_url="https://gateway.example"
    ) == {
        "COPILOT_PROVIDER_API_KEY": "trial-key",
        "COPILOT_PROVIDER_BASE_URL": "https://gateway.example/v1",
        "COPILOT_PROVIDER_TYPE": "openai",
        "COPILOT_OFFLINE": "true",
    }
    with pytest.raises(ValueError, match="smoke"):
        view.platform_litellm_plan(("copilot-cli",), _LING)


def test_a_schema_six_snapshot_is_rebuilt_so_inherited_self_hosted_proofs_apply(
    tmp_path: Path,
    fresh_registry_time: datetime,
    discovered_registry: dict[str, object],
) -> None:
    """PR 398 review: a fresh v6 snapshot must not outlive the derivation change."""
    path = tmp_path / "harnesses.json"
    proof_path = tmp_path / "gateway-smokes.json"
    source_sha256 = harness_registry.installed_source_sha256("goose")
    record_gateway_smoke_proof(
        proof_path, _goose_smoke_proof(source_sha256=source_sha256)
    )
    ledger_digest = json.loads(proof_path.read_text(encoding="utf-8"))["digest"]
    now = fresh_registry_time
    snapshot = _snapshot_at(discovered_registry, now)
    snapshot["schema_version"] = 6
    snapshot["smoke_proofs_digest"] = ledger_digest
    for row in snapshot["harnesses"]:
        if row["name"] == "goose":
            row["gateway_smoke_proven"] = True
            row["gateway_smoke_model"] = _LING
    snapshot["digest"] = harness_registry._snapshot_digest(snapshot)
    write_harness_registry(path, snapshot)

    result = refresh_harness_registry(path, smoke_proof_path=proof_path, now=now)

    assert result.refreshed is True
    goose = next(row for row in result.snapshot["harnesses"] if row["name"] == "goose")
    assert goose["self_hosted_smoke_proven"] is True
    assert result.snapshot["schema_version"] == harness_registry.SCHEMA_VERSION


_COMMITTED_SEED = (
    Path(__file__).resolve().parents[3] / "okf/research/gateway-smokes.json"
)


def _proven_rows(path: Path) -> dict[str, str | None]:
    """Refresh against the committed seed; map each proven harness to its model."""
    result = refresh_harness_registry(path, seed_proof_path=_COMMITTED_SEED, force=True)
    view = result.view()
    return {
        row.name: view.retained_platform_litellm_model(row.name)
        for row in view.rows
        if row.gateway_smoke_proven
    }


@pytest.fixture(scope="module")
def git_proven_rows(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str | None]:
    """Committed-seed proven rows from the unchanged git install, computed once."""
    return _proven_rows(tmp_path_factory.mktemp("git_registry") / "harnesses.json")


def test_a_wheel_install_at_the_pin_admits_what_the_git_install_admits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_proven_rows: dict[str, str | None],
) -> None:
    """R1: the committed proofs hold for the pinned commit however it was installed."""
    from harbor_wheel_fakes import (
        archive_record,
        install_harbor,
        keep_manifest,
        staged_wheel,
    )

    from ge_core.harbor.pin import harbor_pin

    assert git_proven_rows, "the committed seed admits nothing at this pin"

    wheel = staged_wheel(tmp_path)
    install_harbor(monkeypatch, archive_record(wheel))
    keep_manifest(monkeypatch, tmp_path, str(harbor_pin().commit), [wheel])

    assert _proven_rows(tmp_path / "wheel" / "harnesses.json") == git_proven_rows


def test_an_unproven_wheel_install_still_admits_the_committed_proofs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_proven_rows: dict[str, str | None],
) -> None:
    """R2 since 2026-09-30: admission no longer depends on the installed commit."""
    from harbor_wheel_fakes import (
        archive_record,
        install_harbor,
        no_manifest,
        staged_wheel,
    )

    install_harbor(monkeypatch, archive_record(staged_wheel(tmp_path)))
    no_manifest(monkeypatch, tmp_path)

    assert git_proven_rows
    assert _proven_rows(tmp_path / "wheel" / "harnesses.json") == git_proven_rows


def test_a_proven_wheel_install_passes_the_direct_port_source_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The batch runner installs a wheel; direct ports must still capture source."""
    from harbor.models.agent.context import AgentContext
    from harbor_wheel_fakes import (
        archive_record,
        install_harbor,
        keep_manifest,
        no_manifest,
        staged_wheel,
    )

    from ge_core.harbor.custom_agent_loader import load_custom_agent_class
    from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS
    from ge_core.harbor.pin import harbor_pin
    from ge_core.harbor.source_identity import (
        DirectPortSourceError,
        begin_direct_port_source,
        current_harbor_source,
        finish_direct_port_source,
    )

    from_git = current_harbor_source()
    agent_class = load_custom_agent_class(CUSTOM_AGENT_BINDINGS[0])
    wheel = staged_wheel(tmp_path)
    install_harbor(monkeypatch, archive_record(wheel))

    no_manifest(monkeypatch, tmp_path)
    with pytest.raises(DirectPortSourceError):
        begin_direct_port_source(agent_class, AgentContext())

    keep_manifest(monkeypatch, tmp_path, str(harbor_pin().commit), [wheel])
    context = AgentContext()
    capture = begin_direct_port_source(agent_class, context)
    finish_direct_port_source(capture, context)

    recorded = (context.metadata or {})["direct_port_source"]
    assert recorded["harbor_source"] == from_git
    assert recorded["finalized"] is True


@pytest.mark.parametrize(
    ("harness", "env", "kwargs"),
    [
        ("claude-code", {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "148200"}, {}),
        ("codex", {}, {"config": {"model_auto_compact_token_limit": 115200}}),
        ("terminus-2", {}, {"proactive_summarization_threshold": 884800}),
        ("goose", {"GOOSE_AUTO_COMPACT_THRESHOLD": "0.9"}, {}),
        ("vibe", {"VIBE_AUTO_COMPACT_THRESHOLD": "115200"}, {}),
        ("aider", {"AIDER_MAX_CHAT_HISTORY_TOKENS": "115200"}, {}),
        ("mimo", {"MIMOCODE_COMPACTION_TRIGGER_RATIO": "0.1152"}, {}),
        ("copilot-cli", {"COPILOT_BACKGROUND_COMPACTION_THRESHOLD": "0.9"}, {}),
        ("grok-build", {"GROK_AUTO_COMPACT_THRESHOLD_PERCENT": "57"}, {}),
        (
            "kimi-cli",
            {},
            {
                "agent_settings": {
                    "loop_control": {
                        "compaction_trigger_ratio": 0.99,
                        "reserved_context_size": 15872,
                    }
                }
            },
        ),
        (
            "kimi-code",
            {},
            {
                "agent_settings": {
                    "loop_control": {
                        "compaction_trigger_ratio": 0.99,
                        "reserved_context_size": 146944,
                    }
                }
            },
        ),
        (
            "hermes",
            {},
            {
                "agent_settings": {
                    "compression": {"threshold_tokens": 115200, "threshold": 0.95}
                }
            },
        ),
        ("pi", {}, {"agent_settings": {"compaction": {"reserveTokens": 12800}}}),
        (
            "qwen-coder",
            {},
            {"agent_settings": {"context": {"autoCompactThreshold": 0.576}}},
        ),
        (
            "deerflow",
            {},
            {
                "agent_settings": {
                    "summarization": {
                        "enabled": True,
                        "trigger": [{"type": "tokens", "value": 115200}],
                    }
                }
            },
        ),
        (
            "openhands-sdk",
            {},
            {"agent_settings": {"condenser": {"max_tokens": 115200}}},
        ),
    ],
)
def test_row_tells_its_agent_when_to_compact(
    harness: str, env: dict[str, str], kwargs: dict[str, object]
) -> None:
    """What each row sends for a 128,000-token model, where N is 115,200: the
    agent's own compaction setting and nothing else."""
    setting = provider_support.compaction_setting_for(harness)

    assert setting is not None
    assert setting.lands(128_000)
    assert setting.filled(
        128_000, base_url="https://gw.test/v1", gateway_model="self-hosted/lab/model"
    ) == (env, kwargs)


@pytest.mark.parametrize(
    "harness", ["opencode", "cline-cli", "mcode", "computer-1", "openclaw"]
)
def test_an_agent_whose_only_lever_is_a_context_size_states_no_setting(
    harness: str,
) -> None:
    """No row tells an agent a context size to make it compact: these agents need
    one, or fix their trigger themselves, so their rows state nothing."""
    assert provider_support.compaction_setting_for(harness) is None


def test_every_agent_settings_row_names_an_adapter_that_takes_them() -> None:
    """A row that sends `agent_settings` needs a pinned Harbor adapter that merges
    them into the agent's settings file; any other adapter refuses the argument."""
    import importlib
    import inspect

    from harbor.agents.installed.base import BaseInstalledAgent

    sending = {
        harness: row
        for harness, row in PINNED_HARNESS_PROVIDER_SUPPORT.items()
        if row.compaction is not None and "agent_settings" in row.compaction.kwargs
    }
    assert len(sending) == 7
    for harness, row in sending.items():
        adapters = [
            member
            for _, member in inspect.getmembers(importlib.import_module(row.module))
            if inspect.isclass(member)
            and issubclass(member, BaseInstalledAgent)
            and member.__module__ == row.module
        ]
        accepts = [
            "agent_settings" in adapter.options_model.model_fields
            for adapter in adapters
        ]
        assert accepts == [True], harness


def test_no_compaction_setting_names_a_context_size() -> None:
    """A model's max context is not a compaction setting, so no row sends one."""
    context_names = (
        "CONTEXT_TOKENS",
        "CONTEXT_LIMIT",
        "CONTEXT_SIZE",
        "context_window",
    )
    for harness, row in PINNED_HARNESS_PROVIDER_SUPPORT.items():
        if row.compaction is None:
            continue
        sent = json.dumps([row.compaction.env, row.compaction.kwargs])
        assert not any(name in sent for name in context_names), harness
        assert "max_input_tokens" not in sent and "limit" not in sent.replace(
            "token_limit", ""
        ), harness


def test_no_compaction_setting_collides_with_its_rows_channel() -> None:
    """An entry's own values are applied after the shared channel's, so a shared
    name would silently replace the route; every row with a setting has a route."""
    for harness, row in PINNED_HARNESS_PROVIDER_SUPPORT.items():
        if row.compaction is None:
            continue
        channel = provider_support.gateway_channel_for(harness)
        route_env = {channel.api_key_env, channel.base_url_env, *channel.extra_env}
        assert not set(row.compaction.env) & route_env, harness
        assert not set(row.compaction.kwargs) & set(channel.agent_kwargs), harness


@pytest.mark.parametrize("harness", ["gemini-cli", "antigravity-sdk", "code-puppy"])
def test_our_google_provider_is_the_one_harbor_calls_gemini(harness: str) -> None:
    """Harbor 0.25 names Google's API `gemini`; our credential provider is `google`."""
    assert "gemini" in PINNED_HARNESS_PROVIDER_SUPPORT[harness].accepted_providers
    assert provider_support.harness_accepts_provider(harness, "google")
    assert provider_support.harness_accepts_provider(harness, "gemini")
    assert not provider_support.harness_accepts_provider(harness, "deepseek")


def test_the_pinned_provider_aliases_are_the_installed_harbors() -> None:
    """A pin move that changes Harbor's alias map must move the pinned copy with it."""
    from harbor.agents.agent_auth_resolution import provider_aliases

    assert dict(provider_support.PINNED_PROVIDER_ALIASES) == provider_aliases()
