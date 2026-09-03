"""Operator gateway smoke coverage at the sanitized runner seam."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest

from ge_cli import _gateway_smoke
from ge_core.config import MeterSettings, Settings
from ge_core.harbor.evidence import EvidenceCleanupResult
from ge_core.harbor.scaffold import DEFAULT_VERIFIER_IMAGE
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
        self.initial_status = status
        self.spec = None
        self.cleaned = False
        self.cleanup_complete = True
        self.cancelled = False
        self.cancel_calls = 0

    async def submit(self, spec):
        self.spec = spec
        return RunHandle(
            job_id=spec.job_id,
            status=self.initial_status,
            output_dir=self.output,
            error=("agent failed" if self.initial_status is RunStatus.FAILED else None),
        )

    async def status(self, handle):
        return handle

    async def cancel(self, handle):
        self.cancel_calls += 1
        self.cancelled = True
        return handle.model_copy(update={"status": RunStatus.CANCELLED})

    async def collect(self, handle):
        return json.loads((self.output / "result.json").read_text())

    def discard_secrets(self, job_id):
        self.cleaned = True
        return EvidenceCleanupResult(
            complete=self.cleanup_complete, progressed=self.cleanup_complete
        )


def _settings(
    tmp_path: Path,
    runtime_base_url: str | None = None,
    base_url: str = "http://127.0.0.1:4000",
) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        meter=MeterSettings(
            litellm_base_url=base_url,
            litellm_master_key="sk-test-gateway-secret",
            litellm_runtime_base_url=runtime_base_url,
        ),
    )


def test_designated_gateway_smoke_task_uses_current_platform_verifier() -> None:
    task = Path(__file__).parents[1] / "example" / "demo-sheet"

    dockerfile = (task / "tests" / "Dockerfile").read_text()
    assert f"FROM {DEFAULT_VERIFIER_IMAGE}\n" in dockerfile


@pytest.mark.asyncio
async def test_operator_smoke_requires_an_explicit_task_bundle(tmp_path: Path) -> None:
    proof_path = tmp_path / "gateway-smokes.json"

    with pytest.raises(ValueError, match="gateway smoke task has no task.toml"):
        await _gateway_smoke.run_gateway_smoke(
            settings=_settings(tmp_path),
            task=tmp_path / "not-designated",
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            proof_path=proof_path,
            registry_path=tmp_path / "harnesses.json",
            timeout_seconds=10,
        )

    assert not proof_path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "meter",
    [
        MeterSettings(),
        MeterSettings(litellm_base_url="http://127.0.0.1:4000"),
        MeterSettings(litellm_master_key="sk-test-gateway-secret"),
    ],
    ids=("neither", "url-only", "master-key-only"),
)
async def test_operator_smoke_requires_both_litellm_settings(
    tmp_path: Path, meter: MeterSettings
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.toml").write_text("schema_version = '1.4'\n")
    proof_path = tmp_path / "gateway-smokes.json"
    registry_path = tmp_path / "harnesses.json"

    with pytest.raises(
        ValueError,
        match=(
            "gateway smoke requires GE_METER__LITELLM_BASE_URL and "
            "GE_METER__LITELLM_MASTER_KEY"
        ),
    ):
        await _gateway_smoke.run_gateway_smoke(
            settings=Settings(data_dir=tmp_path / "data", meter=meter),
            task=task,
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            proof_path=proof_path,
            registry_path=registry_path,
            timeout_seconds=10,
        )

    assert not proof_path.exists()
    assert not registry_path.exists()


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
    step = trial / "steps" / "1"
    step.mkdir(parents=True)
    (step / "result.json").write_text(json.dumps(_trial_result()))
    verifier = trial / "verifier"
    verifier.mkdir()
    (verifier / "result.json").write_text(json.dumps(_trial_result()))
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


@pytest.mark.asyncio
async def test_polling_failure_cancels_running_smoke_before_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.toml").write_text("schema_version = '1.4'\n")
    runner = _Runner(tmp_path / "run", status=RunStatus.RUNNING)
    runner.cleanup_complete = False

    async def broken_status(handle):
        raise RuntimeError("poll failed")

    runner.status = broken_status
    monkeypatch.setattr(_gateway_smoke, "LocalHarborRunner", lambda *a, **k: runner)

    with pytest.raises(RuntimeError, match="poll failed"):
        await _gateway_smoke.run_gateway_smoke(
            settings=_settings(tmp_path),
            task=task,
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            proof_path=tmp_path / "gateway-smokes.json",
            registry_path=tmp_path / "harnesses.json",
            timeout_seconds=10,
        )

    assert runner.cancelled is True
    assert runner.cleaned is True


@pytest.mark.asyncio
async def test_termination_retries_until_cancel_is_acknowledged(tmp_path: Path) -> None:
    runner = _Runner(tmp_path / "run", status=RunStatus.RUNNING)
    handle = RunHandle(job_id=uuid4(), status=RunStatus.RUNNING)

    async def delayed_cancel(current):
        runner.cancel_calls += 1
        if runner.cancel_calls == 1:
            return current
        return current.model_copy(update={"status": RunStatus.CANCELLED})

    runner.cancel = delayed_cancel

    await _gateway_smoke._terminate_active_smoke(runner, handle)

    assert runner.cancel_calls == 2


@pytest.mark.asyncio
async def test_task_cancellation_terminates_running_smoke_before_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.toml").write_text("schema_version = '1.4'\n")
    runner = _Runner(tmp_path / "run", status=RunStatus.RUNNING)
    polling = asyncio.Event()

    async def waiting_status(handle):
        polling.set()
        await asyncio.Event().wait()

    runner.status = waiting_status
    monkeypatch.setattr(_gateway_smoke, "LocalHarborRunner", lambda *a, **k: runner)
    execution = asyncio.create_task(
        _gateway_smoke.run_gateway_smoke(
            settings=_settings(tmp_path),
            task=task,
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            proof_path=tmp_path / "gateway-smokes.json",
            registry_path=tmp_path / "harnesses.json",
            timeout_seconds=10,
        )
    )
    await polling.wait()
    execution.cancel()

    with pytest.raises(asyncio.CancelledError):
        await execution

    assert runner.cancelled is True
    assert runner.cleaned is True


@pytest.mark.asyncio
async def test_submit_cancellation_waits_for_handle_then_terminates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.toml").write_text("schema_version = '1.4'\n")
    runner = _Runner(tmp_path / "run", status=RunStatus.RUNNING)
    started = asyncio.Event()
    release = asyncio.Event()

    async def delayed_submit(spec):
        runner.spec = spec
        started.set()
        await release.wait()
        return RunHandle(
            job_id=spec.job_id,
            status=RunStatus.RUNNING,
            output_dir=runner.output,
        )

    runner.submit = delayed_submit
    monkeypatch.setattr(_gateway_smoke, "LocalHarborRunner", lambda *a, **k: runner)
    execution = asyncio.create_task(
        _gateway_smoke.run_gateway_smoke(
            settings=_settings(tmp_path),
            task=task,
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            proof_path=tmp_path / "gateway-smokes.json",
            registry_path=tmp_path / "harnesses.json",
            timeout_seconds=10,
        )
    )
    await started.wait()
    execution.cancel()
    await asyncio.sleep(0)
    assert execution.done() is False
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await execution

    assert runner.cancelled is True
    assert runner.cleaned is True


@pytest.mark.asyncio
async def test_operator_smoke_routes_a_self_hosted_judge_through_the_gateway(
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

    with pytest.raises(ValueError, match="self-hosted gateway alias"):
        await _gateway_smoke.run_gateway_smoke(
            settings=_settings(tmp_path),
            task=task,
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            proof_path=tmp_path / "gateway-smokes.json",
            registry_path=tmp_path / "harnesses.json",
            timeout_seconds=10,
            judge="openrouter/anything",
        )
    await _gateway_smoke.run_gateway_smoke(
        settings=_settings(tmp_path),
        task=task,
        harness="goose",
        gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
        proof_path=tmp_path / "gateway-smokes.json",
        registry_path=tmp_path / "harnesses.json",
        timeout_seconds=10,
        judge="sh-0123abcd-qwen",
    )
    assert runner.spec.extra_env == {"REWARDKIT_JUDGE": "openai/sh-0123abcd-qwen"}


@pytest.mark.asyncio
async def test_operator_smoke_records_the_job_in_a_dated_jobs_folder(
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
    key = "sk-test-gateway-secret"
    channels = output / "secrets"
    channels.mkdir()
    (channels / "agent-channel.json").write_text(json.dumps({"OPENAI_API_KEY": key}))
    (trial / "agent").mkdir()
    (trial / "agent" / "log.txt").write_text(f"Authorization: Bearer {key}\nok\n")
    (trial / "agent" / "state.db").write_bytes(b"\x00\xff" + key.encode() + b"\x00")
    runner = _Runner(output)
    monkeypatch.setattr(_gateway_smoke, "LocalHarborRunner", lambda *a, **k: runner)
    monkeypatch.setattr(
        _gateway_smoke, "refresh_harness_registry", lambda *a, **k: None
    )
    jobs = tmp_path / "jobs" / "bench"

    proof = await _gateway_smoke.run_gateway_smoke(
        settings=_settings(tmp_path),
        task=task,
        harness="goose",
        gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
        proof_path=tmp_path / "gateway-smokes.json",
        registry_path=tmp_path / "harnesses.json",
        timeout_seconds=10,
        record_dir=jobs,
        record_tag="real-goose-canary",
    )
    payload = _trial_result()
    started = str(payload.get("started_at") or payload["finished_at"])[:10]
    (day_dir,) = list(jobs.iterdir())
    assert day_dir.name == f"{started}__real-goose-canary"
    (recorded,) = list(day_dir.iterdir())
    assert (recorded / "trial" / "result.json").exists()
    provenance = (recorded / "PROVENANCE.md").read_text()
    assert proof.trial_id in provenance and "goose" in provenance
    # The record never carries the gateway key: channels skipped, text
    # redacted, a binary holding it dropped and named in the provenance.
    assert not (recorded / "secrets").exists()
    log = (recorded / "trial" / "agent" / "log.txt").read_text()
    assert key not in log and "[redacted-gateway-key]" in log
    assert not (recorded / "trial" / "agent" / "state.db").exists()
    assert "Dropped (held gateway key material): `trial/agent/state.db`" in provenance
    assert not any(
        key.encode() in p.read_bytes() for p in recorded.rglob("*") if p.is_file()
    )


@pytest.mark.asyncio
async def test_operator_smoke_normalizes_the_container_facing_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A trailing slash on the runtime address must not become `//v1`."""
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

    proof = await _gateway_smoke.run_gateway_smoke(
        settings=_settings(tmp_path, "http://host.docker.internal:4000/"),
        task=task,
        harness="goose",
        gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
        proof_path=tmp_path / "gateway-smokes.json",
        registry_path=tmp_path / "harnesses.json",
        timeout_seconds=10,
    )

    assert proof.harness == "goose"
    runtime = runner.spec.gateway_runtime
    assert runtime is not None
    assert runtime.base_url == "http://host.docker.internal:4000"
    assert runtime.as_env()["OPENAI_BASE_URL"] == "http://host.docker.internal:4000/v1"
    assert runtime.protocol.value == "openai_compatible"


@pytest.mark.asyncio
async def test_operator_smoke_keeps_a_prefixed_control_plane_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a runtime override, a `/proxy` control-plane prefix is kept."""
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

    await _gateway_smoke.run_gateway_smoke(
        settings=_settings(tmp_path, base_url="http://127.0.0.1:4000/proxy/"),
        task=task,
        harness="goose",
        gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
        proof_path=tmp_path / "gateway-smokes.json",
        registry_path=tmp_path / "harnesses.json",
        timeout_seconds=10,
    )

    runtime = runner.spec.gateway_runtime
    assert runtime is not None
    assert runtime.base_url == "http://127.0.0.1:4000/proxy"
    assert runtime.as_env()["OPENAI_BASE_URL"] == "http://127.0.0.1:4000/proxy/v1"
