"""Retained harness-registry integrity coverage."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ge_core.harbor import harness_registry
from ge_core.harbor.harness_registry import (
    discover_harness_registry,
    refresh_harness_registry,
    write_harness_registry,
)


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
