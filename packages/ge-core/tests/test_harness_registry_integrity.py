"""Retained harness-registry integrity coverage."""

from __future__ import annotations

import json
import multiprocessing
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ge_core.harbor import harness_registry, import_environment
from ge_core.harbor.harness_registry import (
    discover_harness_registry,
    refresh_harness_registry,
    write_harness_registry,
)
from ge_core.harbor.import_environment import local_litellm_model_cost_map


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
    tmp_path: Path,
) -> None:
    path = tmp_path / "harnesses.json"
    snapshot = discover_harness_registry(
        generated_at=datetime(2026, 8, 29, 12, tzinfo=UTC)
    )
    snapshot["harnesses"][0]["name"] = "tampered"
    write_harness_registry(path, snapshot)

    result = refresh_harness_registry(path, now=datetime(2026, 8, 29, 13, tzinfo=UTC))

    assert result.refreshed is True
    retained = json.loads(path.read_text(encoding="utf-8"))
    assert retained["harnesses"][0]["name"] == "oracle"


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
    tmp_path: Path,
) -> None:
    path = tmp_path / "harnesses.json"
    now = datetime(2026, 8, 29, 12, tzinfo=UTC)
    snapshot = discover_harness_registry(generated_at=now - timedelta(days=2))
    snapshot["generated_at"] = now.isoformat().replace("+00:00", "Z")
    write_harness_registry(path, snapshot)

    result = refresh_harness_registry(path, now=now)

    assert result.refreshed is True


def test_concurrent_non_force_refresh_reuses_the_waited_for_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "harnesses.json"
    now = datetime(2026, 8, 29, 13, tzinfo=UTC)
    discovered = discover_harness_registry(generated_at=now)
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "harnesses.json"
    now = datetime(2026, 8, 29, 13, tzinfo=UTC)
    discovered = discover_harness_registry(generated_at=now)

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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "harnesses.json"
    now = datetime(2026, 8, 29, 13, tzinfo=UTC)
    retained = discover_harness_registry(generated_at=now - timedelta(days=2))
    write_harness_registry(path, retained)
    newer = discover_harness_registry(generated_at=now)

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


def test_discovery_refuses_provider_facts_that_drifted_from_installed_harbor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(harness_registry, "rederive_harness_provider_support", dict)

    with pytest.raises(RuntimeError, match="provider support drifted"):
        discover_harness_registry()


def test_discovery_retains_route_mechanism_separately_from_credential_channel() -> None:
    snapshot = discover_harness_registry(
        generated_at=datetime(2026, 8, 29, 12, tzinfo=UTC)
    )
    by_name = {row["name"]: row for row in snapshot["harnesses"]}

    assert by_name["nop"]["classification"] == "credentialless"
    assert by_name["nop"]["routing_mechanism"] == "credentialless"
    assert by_name["claude-code"]["classification"] == "subscription-cli"
    assert by_name["claude-code"]["routing_mechanism"] == "external_cli"
    assert by_name["aider"]["classification"] == "shared-routing"
    assert by_name["aider"]["routing_mechanism"] == "resolved_model_connection"
    assert by_name["grok-build"]["classification"] == "adapter-routing"
    assert by_name["grok-build"]["routing_mechanism"] == "agent_env"
    assert by_name["hermes"]["classification"] == "unproven"
    assert by_name["terminus-2"]["routing_mechanism"] == "direct_litellm"
    assert by_name["computer-1"]["routing_mechanism"] == "direct_litellm"


def test_discovery_retains_source_protocol_but_not_an_unrun_smoke() -> None:
    snapshot = discover_harness_registry(
        generated_at=datetime(2026, 8, 29, 12, tzinfo=UTC)
    )
    by_name = {row["name"]: row for row in snapshot["harnesses"]}

    assert by_name["goose"]["gateway_protocol"] == "openai_compatible"
    assert by_name["goose"]["gateway_smoke_proven"] is False
    assert by_name["aider"]["gateway_protocol"] == "unproven"
