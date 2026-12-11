"""Public CLI coverage for retained Harbor harness discovery."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from click import unstyle
from rich.console import Console
from typer import rich_utils
from typer.testing import CliRunner

from ge_cli.main import app
from ge_cli_core.harbor.pin import (
    harbor_pin,
    installed_harbor_commit,
    pinned_harbor_version,
)
from ge_core.harbor import harness_registry
from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS
from ge_core.harbor.harness_registry import GatewaySmokeProof
from ge_core.ports.gateway_route import GatewayProtocol


def _expected_harness_names() -> set[str]:
    from harbor.agents.factory import AgentFactory

    return {name.value for name in AgentFactory._AGENT_MAP} | {
        binding.name for binding in CUSTOM_AGENT_BINDINGS
    }


def test_refresh_harnesses_writes_complete_versioned_snapshot(tmp_path: Path) -> None:
    output = tmp_path / "harnesses.json"

    result = CliRunner().invoke(
        app, ["registry", "refresh-harnesses", "--output", str(output)]
    )

    assert result.exit_code == 0, result.output
    expected = _expected_harness_names()
    assert f"refreshed {len(expected)} Harbor harnesses" in result.output
    snapshot = json.loads(output.read_text(encoding="utf-8"))
    assert snapshot["schema_version"] == harness_registry.SCHEMA_VERSION
    assert snapshot["source"] == {
        "command": "ge registry refresh-harnesses",
        "harbor_pin": harbor_pin().identity,
        "harbor_version": pinned_harbor_version(),
        "installed_harbor_commit": installed_harbor_commit(),
    }
    assert snapshot["generated_at"].endswith("Z")
    assert snapshot["digest"].startswith("sha256:")
    assert len(snapshot["harnesses"]) == len(expected)
    assert {row["name"] for row in snapshot["harnesses"]} == expected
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
    assert f"current {len(_expected_harness_names())} Harbor harnesses" in second.output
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
    assert (
        f"stale {len(_expected_harness_names())} Harbor harnesses retained"
        in result.output
    )
    retained = json.loads(output.read_text(encoding="utf-8"))
    assert retained["freshness"] == "stale"
    assert retained["refresh_error"] == "RuntimeError: factory unavailable"
    assert retained["harnesses"] == old["harnesses"]


def test_smoke_gateway_uses_the_sanitized_operator_runner(
    tmp_path: Path, monkeypatch
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.toml").write_text("schema_version = '1.4'\n", encoding="utf-8")
    observed = {}
    source_sha256 = harness_registry.installed_source_sha256("goose")
    proof = GatewaySmokeProof(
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

    smoke_args = ["registry", "smoke-gateway", "--task", str(task)]
    smoke_args += ["--model", proof.gateway_model]

    async def smoke(**kwargs):
        observed.update(kwargs)
        return proof

    monkeypatch.setattr("ge_cli._gateway_smoke.run_gateway_smoke", smoke)
    result = CliRunner().invoke(
        app,
        smoke_args,
        env={"GE_DATA_DIR": str(tmp_path / "data")},
    )

    assert result.exit_code == 0, result.output
    assert observed["task"] == task
    assert observed["harness"] == "goose"
    assert observed["gateway_model"] == proof.gateway_model
    assert observed["proof_path"] == tmp_path / "data/registry/gateway-smokes.json"
    assert observed["judge"] is None
    assert "proven goose" in result.output

    judged = CliRunner().invoke(
        app,
        [*smoke_args, "--judge", "sh-0123abcd-q"],
        env={"GE_DATA_DIR": str(tmp_path / "data")},
    )
    assert judged.exit_code == 0, judged.output
    assert observed["judge"] == "sh-0123abcd-q"


def test_smoke_gateway_names_no_model_of_its_own(tmp_path: Path, monkeypatch) -> None:
    """A default model outlives its listing, so the caller names a live one."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(Console, "_environ", {})
    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", True)
    task = tmp_path / "task"
    task.mkdir()

    async def smoke(**kwargs):
        """Fail if the runner is called without an explicit model."""
        raise AssertionError(f"smoke ran with {kwargs['gateway_model']}")

    monkeypatch.setattr("ge_cli._gateway_smoke.run_gateway_smoke", smoke)
    result = CliRunner().invoke(app, ["registry", "smoke-gateway", "--task", str(task)])

    assert result.exit_code == 2
    assert "--model" in unstyle(result.output)


def test_smoke_gateway_refuses_a_noncanonical_proof_ledger(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(Console, "_environ", {})
    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", True)
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.toml").write_text("schema_version = '1.4'\n")

    result = CliRunner().invoke(
        app,
        [
            "registry",
            "smoke-gateway",
            "--task",
            str(task),
            "--output",
            str(tmp_path / "other.json"),
        ],
    )

    assert result.exit_code == 2
    visible_output = unstyle(result.output)
    assert "No such option" in visible_output
    assert "--output" in visible_output
