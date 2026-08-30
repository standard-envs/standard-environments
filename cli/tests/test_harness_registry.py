"""Public CLI coverage for retained Harbor harness discovery."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from typer.testing import CliRunner

from ge_cli.main import app
from ge_core.harbor import harness_registry
from ge_core.harbor.pin import (
    harbor_pin,
    installed_harbor_commit,
    pinned_harbor_version,
)


def test_refresh_harnesses_writes_complete_versioned_snapshot(tmp_path: Path) -> None:
    output = tmp_path / "harnesses.json"

    result = CliRunner().invoke(
        app, ["registry", "refresh-harnesses", "--output", str(output)]
    )

    assert result.exit_code == 0, result.output
    assert "refreshed 40 Harbor harnesses" in result.output
    snapshot = json.loads(output.read_text(encoding="utf-8"))
    assert snapshot["schema_version"] == 3
    assert snapshot["source"] == {
        "command": "ge registry refresh-harnesses",
        "harbor_pin": harbor_pin().identity,
        "harbor_version": pinned_harbor_version(),
        "installed_harbor_commit": installed_harbor_commit(),
    }
    assert snapshot["generated_at"].endswith("Z")
    assert snapshot["digest"].startswith("sha256:")
    assert len(snapshot["harnesses"]) == 40
    assert [row["name"] for row in snapshot["harnesses"]][:2] == ["oracle", "nop"]
    assert all("load_error" in row for row in snapshot["harnesses"])
    assert all("classification" in row for row in snapshot["harnesses"])
    assert all("routing_mechanism" in row for row in snapshot["harnesses"])


def test_refresh_harnesses_reuses_current_snapshot(tmp_path: Path) -> None:
    output = tmp_path / "harnesses.json"
    runner = CliRunner()
    first = runner.invoke(
        app, ["registry", "refresh-harnesses", "--output", str(output)]
    )
    original = output.read_bytes()

    second = runner.invoke(
        app, ["registry", "refresh-harnesses", "--output", str(output)]
    )

    assert first.exit_code == 0, first.output
    assert second.exit_code == 0, second.output
    assert "current 40 Harbor harnesses" in second.output
    assert output.read_bytes() == original


def test_refresh_failure_retains_and_labels_last_good_snapshot(
    tmp_path: Path, monkeypatch
) -> None:
    output = tmp_path / "harnesses.json"
    old = harness_registry.discover_harness_registry(
        generated_at=datetime.now(UTC) - timedelta(days=2)
    )
    harness_registry.write_harness_registry(output, old)

    def fail_discovery(*, generated_at=None):
        raise RuntimeError("factory unavailable")

    monkeypatch.setattr(harness_registry, "discover_harness_registry", fail_discovery)
    result = CliRunner().invoke(
        app, ["registry", "refresh-harnesses", "--output", str(output)]
    )

    assert result.exit_code == 1
    assert "stale 40 Harbor harnesses retained" in result.output
    retained = json.loads(output.read_text(encoding="utf-8"))
    assert retained["freshness"] == "stale"
    assert retained["refresh_error"] == "RuntimeError: factory unavailable"
    assert retained["harnesses"] == old["harnesses"]
