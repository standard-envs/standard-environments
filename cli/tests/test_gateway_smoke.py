"""Operator gateway smoke coverage at the sanitized runner seam."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ge_cli import _gateway_smoke
from ge_core.config import Settings
from ge_core.harbor.evidence import EvidenceCleanupResult
from ge_core.ports.runner import RunHandle, RunStatus


def _trial_result() -> dict:
    return {
        "id": "72f348f9-0c98-4ee0-85df-70d84b31b6ab",
        "finished_at": "2026-08-30T15:00:00Z",
        "exception_info": None,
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
                "model_name": ("openai/openrouter/inclusionai/ling-3.0-flash-fin:free"),
            }
        },
    }


class _Runner:
    def __init__(self, output: Path, *, status: RunStatus = RunStatus.SUCCEEDED):
        self.output = output
        self.status = status
        self.spec = None
        self.cleaned = False

    async def submit(self, spec):
        self.spec = spec
        return RunHandle(
            job_id=spec.job_id,
            status=self.status,
            output_dir=self.output,
            error="agent failed" if self.status is RunStatus.FAILED else None,
        )

    async def status(self, handle):
        return handle

    async def cancel(self, handle):
        return handle

    async def collect(self, handle):
        return json.loads((self.output / "result.json").read_text())

    def discard_secrets(self, job_id):
        self.cleaned = True
        return EvidenceCleanupResult(complete=True, progressed=True)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        meter={
            "litellm_base_url": "http://127.0.0.1:4000",
            "litellm_master_key": "sk-test-gateway-secret",
        },
    )


@pytest.mark.asyncio
async def test_operator_smoke_records_only_a_successful_sanitized_trial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.toml").write_text("schema_version = '1.4'\n")
    output = tmp_path / "run"
    trial = output / "trial"
    trial.mkdir(parents=True)
    (output / "result.json").write_text("{}")
    (trial / "result.json").write_text(json.dumps(_trial_result()))
    runner = _Runner(output)
    monkeypatch.setattr(_gateway_smoke, "LocalHarborRunner", lambda *a, **k: runner)
    monkeypatch.setattr(
        _gateway_smoke, "refresh_harness_registry", lambda *a, **k: None
    )
    proof_path = tmp_path / "gateway-smokes.json"

    proof = await _gateway_smoke.run_gateway_smoke(
        settings=_settings(tmp_path),
        task=task,
        harness="goose",
        gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
        proof_path=proof_path,
        registry_path=tmp_path / "harnesses.json",
        timeout_seconds=10,
    )

    assert proof.harness == "goose"
    assert runner.cleaned is True
    assert runner.spec.harbor_job_config["agents"] == [
        {
            "name": "goose",
            "model_name": "openai/openrouter/inclusionai/ling-3.0-flash-fin:free",
        }
    ]
    retained = proof_path.read_text()
    assert "sk-test-gateway-secret" not in retained
    assert proof.trial_result_sha256 in retained


@pytest.mark.asyncio
async def test_failed_operator_smoke_cleans_up_without_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.toml").write_text("schema_version = '1.4'\n")
    runner = _Runner(tmp_path / "run", status=RunStatus.FAILED)
    monkeypatch.setattr(_gateway_smoke, "LocalHarborRunner", lambda *a, **k: runner)
    proof_path = tmp_path / "gateway-smokes.json"

    with pytest.raises(ValueError, match="agent failed"):
        await _gateway_smoke.run_gateway_smoke(
            settings=_settings(tmp_path),
            task=task,
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            proof_path=proof_path,
            registry_path=tmp_path / "harnesses.json",
            timeout_seconds=10,
        )

    assert runner.cleaned is True
    assert not proof_path.exists()
