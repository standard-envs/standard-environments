"""Operator gateway smoke coverage at the sanitized runner seam."""

from __future__ import annotations

import asyncio
import json
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import SecretStr

from ge_cli import _gateway_smoke
from ge_core.adapters.litellm_proxy import GatewayUsage, LiteLlmProxyError
from ge_core.config import MeterSettings, Settings
from ge_core.harbor.evidence import EvidenceCleanupResult
from ge_core.harbor.scaffold import DEFAULT_VERIFIER_IMAGE
from ge_core.ports.runner import RunHandle, RunStatus


@pytest.fixture(autouse=True)
def scoped_gateway_key(monkeypatch: pytest.MonkeyPatch):
    mint = AsyncMock(
        return_value=SimpleNamespace(
            secret=SecretStr("sk-test-scoped-smoke"),
            token_id="test-scoped-token-id",
        )
    )
    revoke = AsyncMock()
    revoke_alias = AsyncMock()
    key_usage = AsyncMock(return_value=None)
    monkeypatch.setattr(_gateway_smoke.LiteLlmProxyClient, "mint_scoped_key", mint)
    monkeypatch.setattr(_gateway_smoke.LiteLlmProxyClient, "revoke_virtual_key", revoke)
    monkeypatch.setattr(
        _gateway_smoke.LiteLlmProxyClient,
        "revoke_virtual_key_alias",
        revoke_alias,
    )
    monkeypatch.setattr(_gateway_smoke.LiteLlmProxyClient, "key_usage", key_usage)
    yield SimpleNamespace(
        mint=mint,
        revoke=revoke,
        revoke_alias=revoke_alias,
        key_usage=key_usage,
    )
    if mint.await_count:
        mint.assert_awaited_once()
        assert revoke.await_count + revoke_alias.await_count == 1
    else:
        revoke.assert_not_awaited()
        revoke_alias.assert_not_awaited()


@pytest.fixture(scope="module")
def registry_snapshot() -> dict:
    """The real registry, discovered once: a cold discovery imports every agent
    (litellm alone is ~2.4 s), which is not what a 2 s hang guard bounds."""
    return _gateway_smoke.discover_harness_registry()


@pytest.fixture
def warm_registry(monkeypatch: pytest.MonkeyPatch, registry_snapshot: dict) -> None:
    """Keep registry discovery out of a test's timed window."""
    monkeypatch.setattr(
        _gateway_smoke, "discover_harness_registry", lambda: registry_snapshot
    )


def _trial_result() -> dict:
    return {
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
        self.submission_rolled_back = False

    async def submit(self, spec):
        self.spec = spec
        return RunHandle(
            job_id=spec.job_id,
            status=self.initial_status,
            output_dir=self.output,
            error=("agent failed" if self.initial_status is RunStatus.FAILED else None),
        )

    async def submit_abandonable(self, spec):
        return await self.submit(spec)

    async def status(self, handle):
        return handle

    async def cancel(self, handle):
        self.cancel_calls += 1
        self.cancelled = True
        return handle.model_copy(update={"status": RunStatus.CANCELLED})

    async def collect(self, handle):
        return json.loads((self.output / "result.json").read_text())

    async def rollback_submission(self, job_id):
        self.submission_rolled_back = True
        return None

    def discard_secrets(self, job_id):
        self.cleaned = True
        return EvidenceCleanupResult(
            complete=self.cleanup_complete, progressed=self.cleanup_complete
        )


def _settings(
    tmp_path: Path,
    runtime_base_url: str | None = None,
    base_url: str = "http://127.0.0.1:4000",
    identity_token_audience: str | None = None,
) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        meter=MeterSettings(
            litellm_base_url=base_url,
            litellm_master_key="sk-test-gateway-secret",
            litellm_runtime_base_url=runtime_base_url,
            litellm_identity_token_audience=identity_token_audience,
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scoped_gateway_key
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

    original_client = _gateway_smoke.LiteLlmProxyClient
    client_kwargs: dict[str, object] = {}

    def build_client(**kwargs):
        client_kwargs.update(kwargs)
        return original_client(**kwargs)

    monkeypatch.setattr(_gateway_smoke, "LiteLlmProxyClient", build_client)
    proof = await _gateway_smoke.run_gateway_smoke(
        settings=_settings(
            tmp_path,
            identity_token_audience="https://management.example",
        ),
        task=task,
        harness="goose",
        gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
        proof_path=proof_path,
        registry_path=tmp_path / "harnesses.json",
        timeout_seconds=10,
    )

    assert proof.harness == "goose"
    assert client_kwargs["identity_token_provider"] is not None
    assert runner.cleaned is True
    assert runner.spec.gateway_runtime.key == "sk-test-scoped-smoke"
    assert scoped_gateway_key.mint.await_args.kwargs == {
        "alias": f"ge-smoke-{runner.spec.job_id}",
        "models": ("openrouter/inclusionai/ling-3.0-flash-fin:free",),
        "max_budget_usd": 0.10,
        "duration": "70s",
        "metadata": {
            "purpose": "operator-harness-smoke",
            "job_id": str(runner.spec.job_id),
        },
    }
    assert runner.spec.harbor_job_config["agents"] == [
        {
            "name": "goose",
            "model_name": "openai/openrouter/inclusionai/ling-3.0-flash-fin:free",
        }
    ]
    retained = proof_path.read_text()
    assert "sk-test-gateway-secret" not in retained
    assert "sk-test-scoped-smoke" not in retained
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
async def test_submit_timeout_stops_waiting_after_grace_and_revokes_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scoped_gateway_key,
    warm_registry: None,
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.toml").write_text("schema_version = '1.4'\n")
    runner = _Runner(tmp_path / "run", status=RunStatus.RUNNING)
    submit_cancelled = asyncio.Event()
    release_submit = asyncio.Event()

    async def stuck_submit(spec):
        runner.spec = spec
        try:
            await release_submit.wait()
        finally:
            submit_cancelled.set()

    runner.submit = stuck_submit

    async def rollback_submission(job_id):
        runner.submission_rolled_back = True
        release_submit.set()
        return None

    runner.rollback_submission = rollback_submission
    monkeypatch.setattr(_gateway_smoke, "LocalHarborRunner", lambda *a, **k: runner)
    monkeypatch.setattr(_gateway_smoke, "_SUBMIT_SETTLEMENT_GRACE_SECONDS", 0.01)

    with pytest.raises(ValueError, match="gateway smoke timed out after 0.01s"):
        await asyncio.wait_for(
            _gateway_smoke.run_gateway_smoke(
                settings=_settings(tmp_path),
                task=task,
                harness="goose",
                gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
                proof_path=tmp_path / "gateway-smokes.json",
                registry_path=tmp_path / "harnesses.json",
                timeout_seconds=0.01,
            ),
            timeout=2.0,
        )

    await asyncio.wait_for(submit_cancelled.wait(), timeout=2.0)
    scoped_gateway_key.revoke.assert_awaited_once_with("test-scoped-token-id")
    assert runner.submission_rolled_back is True
    assert runner.cleaned is True


@pytest.mark.asyncio
async def test_submit_timeout_bounds_a_stalled_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scoped_gateway_key,
    warm_registry: None,
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.toml").write_text("schema_version = '1.4'\n")
    runner = _Runner(tmp_path / "run", status=RunStatus.RUNNING)
    rollback_started = asyncio.Event()

    async def stuck_submit(spec):
        runner.spec = spec
        await asyncio.Event().wait()

    async def stuck_rollback(job_id):
        rollback_started.set()
        await asyncio.Event().wait()

    runner.submit = stuck_submit
    runner.rollback_submission = stuck_rollback
    monkeypatch.setattr(_gateway_smoke, "LocalHarborRunner", lambda *a, **k: runner)
    monkeypatch.setattr(_gateway_smoke, "_SUBMIT_SETTLEMENT_GRACE_SECONDS", 0.01)
    monkeypatch.setattr(_gateway_smoke, "_ROLLBACK_SETTLEMENT_GRACE_SECONDS", 0.01)

    with pytest.raises(ValueError, match="gateway smoke timed out after 0.01s"):
        await asyncio.wait_for(
            _gateway_smoke.run_gateway_smoke(
                settings=_settings(tmp_path),
                task=task,
                harness="goose",
                gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
                proof_path=tmp_path / "gateway-smokes.json",
                registry_path=tmp_path / "harnesses.json",
                timeout_seconds=0.01,
            ),
            timeout=2.0,
        )

    assert rollback_started.is_set()
    scoped_gateway_key.revoke.assert_awaited_once_with("test-scoped-token-id")
    assert runner.cleaned is True


@pytest.mark.asyncio
async def test_indeterminate_mint_revokes_its_known_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scoped_gateway_key
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.toml").write_text("schema_version = '1.4'\n")
    runner = _Runner(tmp_path / "run")
    scoped_gateway_key.mint.side_effect = RuntimeError("mint response lost")
    monkeypatch.setattr(_gateway_smoke, "LocalHarborRunner", lambda *a, **k: runner)

    with pytest.raises(RuntimeError, match="mint response lost"):
        await _gateway_smoke.run_gateway_smoke(
            settings=_settings(tmp_path),
            task=task,
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            proof_path=tmp_path / "gateway-smokes.json",
            registry_path=tmp_path / "harnesses.json",
            timeout_seconds=10,
        )

    alias = scoped_gateway_key.mint.await_args.kwargs["alias"]
    scoped_gateway_key.revoke_alias.assert_awaited_once_with(alias)
    scoped_gateway_key.revoke.assert_not_awaited()
    assert runner.cleaned is True


@pytest.mark.asyncio
async def test_mint_cancellation_captures_and_revokes_the_created_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scoped_gateway_key
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.toml").write_text("schema_version = '1.4'\n")
    runner = _Runner(tmp_path / "run")
    mint_started = asyncio.Event()
    release_mint = asyncio.Event()
    grant = scoped_gateway_key.mint.return_value

    async def delayed_mint(**kwargs):
        mint_started.set()
        await release_mint.wait()
        return grant

    scoped_gateway_key.mint.side_effect = delayed_mint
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
    await mint_started.wait()
    execution.cancel()
    await asyncio.sleep(0)
    assert execution.done() is False
    release_mint.set()

    with pytest.raises(asyncio.CancelledError):
        await execution

    scoped_gateway_key.revoke.assert_awaited_once_with("test-scoped-token-id")
    assert runner.spec is None
    assert runner.cleaned is True


@pytest.mark.asyncio
async def test_smoke_timeout_includes_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.toml").write_text("schema_version = '1.4'\n")
    runner = _Runner(tmp_path / "run", status=RunStatus.RUNNING)

    async def delayed_submit(spec):
        runner.spec = spec
        await asyncio.sleep(0.05)
        return RunHandle(
            job_id=spec.job_id,
            status=RunStatus.RUNNING,
            output_dir=runner.output,
        )

    runner.submit = delayed_submit
    monkeypatch.setattr(_gateway_smoke, "LocalHarborRunner", lambda *a, **k: runner)

    with pytest.raises(ValueError, match="gateway smoke timed out after 0.01s"):
        await _gateway_smoke.run_gateway_smoke(
            settings=_settings(tmp_path),
            task=task,
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            proof_path=tmp_path / "gateway-smokes.json",
            registry_path=tmp_path / "harnesses.json",
            timeout_seconds=0.01,
        )

    assert runner.cancelled is True
    assert runner.cleaned is True


@pytest.mark.asyncio
async def test_revoke_cancellation_finishes_revocation_then_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scoped_gateway_key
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
    revoke_started = asyncio.Event()
    release_revoke = asyncio.Event()

    async def delayed_revoke(token_id):
        revoke_started.set()
        await release_revoke.wait()

    scoped_gateway_key.revoke.side_effect = delayed_revoke
    monkeypatch.setattr(_gateway_smoke, "LocalHarborRunner", lambda *a, **k: runner)
    monkeypatch.setattr(
        _gateway_smoke, "refresh_harness_registry", lambda *a, **k: None
    )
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
    await revoke_started.wait()
    execution.cancel()
    await asyncio.sleep(0)
    assert execution.done() is False
    release_revoke.set()

    with pytest.raises(asyncio.CancelledError):
        await execution

    scoped_gateway_key.revoke.assert_awaited_once_with("test-scoped-token-id")
    assert runner.cleaned is True


@pytest.mark.asyncio
async def test_operator_smoke_routes_a_self_hosted_judge_through_the_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scoped_gateway_key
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
    assert scoped_gateway_key.mint.await_args.kwargs["models"] == (
        "openrouter/inclusionai/ling-3.0-flash-fin:free",
        "sh-0123abcd-qwen",
    )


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
    scoped_key = "sk-test-scoped-smoke"
    channels = output / "secrets"
    channels.mkdir()
    (channels / "agent-channel.json").write_text(json.dumps({"OPENAI_API_KEY": key}))
    (trial / "agent").mkdir()
    (trial / "agent" / "log.txt").write_text(
        f"Authorization: Bearer {key}\nscoped={scoped_key}\nok\n"
    )
    (trial / "agent" / "state.db").write_bytes(
        b"\x00\xff" + key.encode() + b"\x00" + scoped_key.encode()
    )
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
    assert key not in log and scoped_key not in log
    assert "[redacted-gateway-key]" in log
    assert not (recorded / "trial" / "agent" / "state.db").exists()
    assert "Dropped (held gateway key material): `trial/agent/state.db`" in provenance
    assert not any(
        secret.encode() in p.read_bytes()
        for p in recorded.rglob("*")
        if p.is_file()
        for secret in (key, scoped_key)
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


def test_the_checked_in_smoke_task_runs_on_any_harness() -> None:
    """It declares no MCP server, which several harnesses refuse, and grades itself."""
    root = Path(__file__).resolve().parents[2]
    task = root / "cli/example/gateway-smoke-hello/task.toml"
    verify = root / "cli/example/gateway-smoke-hello/tests/test.sh"
    solve = root / "cli/example/gateway-smoke-hello/solution/solve.sh"

    assert "mcp_servers" not in tomllib.loads(task.read_text()).get("environment", {})
    assert "/logs/verifier/reward.txt" in verify.read_text()
    assert (
        "/app/hello.txt" in verify.read_text() and "/app/hello.txt" in solve.read_text()
    )


@pytest.mark.asyncio
async def test_smoke_gateway_refuses_zero_reward_and_retains_no_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scoped_gateway_key, warm_registry
) -> None:
    """A zero-reward trial (nemo-agent shape) must fail without writing a proof."""
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.toml").write_text("schema_version = '1.4'\n")
    output = tmp_path / "run"
    trial = output / "trial"
    trial.mkdir(parents=True)
    (output / "result.json").write_text("{}")
    payload = _trial_result()
    payload["verifier_result"] = {"rewards": {"reward": 0.0}}
    payload["agent_result"] = {"n_input_tokens": 0, "n_output_tokens": 0}
    (trial / "result.json").write_text(json.dumps(payload))
    runner = _Runner(output)
    monkeypatch.setattr(_gateway_smoke, "LocalHarborRunner", lambda *a, **k: runner)
    monkeypatch.setattr(
        _gateway_smoke, "refresh_harness_registry", lambda *a, **k: None
    )
    proof_path = tmp_path / "gateway-smokes.json"
    record_dir = tmp_path / "jobs"

    with pytest.raises(ValueError) as exc_info:
        await _gateway_smoke.run_gateway_smoke(
            settings=_settings(tmp_path),
            task=task,
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            proof_path=proof_path,
            registry_path=tmp_path / "harnesses.json",
            timeout_seconds=10,
            record_dir=record_dir,
        )

    message = str(exc_info.value)
    assert "reward=0.0" in message
    assert "sk-test-gateway-secret" not in message
    assert "sk-test-scoped-smoke" not in message
    assert "test-scoped-token-id" not in message
    assert not proof_path.exists()
    assert not record_dir.exists()
    assert runner.cleaned is True
    scoped_gateway_key.key_usage.assert_not_awaited()


@pytest.mark.asyncio
async def test_smoke_gateway_accepts_zero_agent_tokens_with_gateway_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scoped_gateway_key, warm_registry
) -> None:
    """No-token adapters pass when LiteLLM key_usage reports positive tokens once."""
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.toml").write_text("schema_version = '1.4'\n")
    output = tmp_path / "run"
    trial = output / "trial"
    trial.mkdir(parents=True)
    (output / "result.json").write_text("{}")
    payload = _trial_result()
    payload["agent_result"] = {"n_input_tokens": None, "n_output_tokens": None}
    (trial / "result.json").write_text(json.dumps(payload))
    runner = _Runner(output)
    order: list[str] = []

    async def read_usage(token_id: str) -> GatewayUsage:
        """Record a pre-revocation key_usage read returning positive tokens."""
        order.append(f"key_usage:{token_id}")
        return GatewayUsage(
            requests=1,
            prompt_tokens=100,
            completion_tokens=20,
            spend_usd=0.001,
            failed_requests=0,
        )

    async def revoke_key(token_id: str) -> None:
        """Record key revocation ordering relative to key_usage."""
        order.append(f"revoke:{token_id}")

    scoped_gateway_key.key_usage.side_effect = read_usage
    scoped_gateway_key.revoke.side_effect = revoke_key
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
    assert proof_path.exists()
    scoped_gateway_key.key_usage.assert_awaited_once_with("test-scoped-token-id")
    assert order == [
        "key_usage:test-scoped-token-id",
        "revoke:test-scoped-token-id",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("usage_effect", "expected_gateway_detail"),
    [
        (
            GatewayUsage(
                requests=0,
                prompt_tokens=0,
                completion_tokens=0,
                spend_usd=0.0,
                failed_requests=0,
            ),
            "gateway tokens=0",
        ),
        (None, "gateway tokens=unavailable"),
        (
            LiteLlmProxyError("boom sk-test-scoped-smoke"),
            "gateway tokens=unavailable",
        ),
    ],
    ids=("zero-usage", "none-usage", "proxy-error"),
)
async def test_smoke_gateway_refuses_zero_agent_and_zero_gateway_tokens(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scoped_gateway_key,
    warm_registry,
    usage_effect,
    expected_gateway_detail,
) -> None:
    """Zero agent tokens and no positive gateway usage fails once without proof."""
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.toml").write_text("schema_version = '1.4'\n")
    output = tmp_path / "run"
    trial = output / "trial"
    trial.mkdir(parents=True)
    (output / "result.json").write_text("{}")
    payload = _trial_result()
    payload["agent_result"] = {"n_input_tokens": 0, "n_output_tokens": 0}
    (trial / "result.json").write_text(json.dumps(payload))
    runner = _Runner(output)
    if isinstance(usage_effect, Exception):
        scoped_gateway_key.key_usage.side_effect = usage_effect
    else:
        scoped_gateway_key.key_usage.return_value = usage_effect
    monkeypatch.setattr(_gateway_smoke, "LocalHarborRunner", lambda *a, **k: runner)
    monkeypatch.setattr(
        _gateway_smoke, "refresh_harness_registry", lambda *a, **k: None
    )
    proof_path = tmp_path / "gateway-smokes.json"
    record_dir = tmp_path / "jobs"

    with pytest.raises(ValueError) as exc_info:
        await _gateway_smoke.run_gateway_smoke(
            settings=_settings(tmp_path),
            task=task,
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            proof_path=proof_path,
            registry_path=tmp_path / "harnesses.json",
            timeout_seconds=10,
            record_dir=record_dir,
        )

    message = str(exc_info.value)
    assert "tokens=0" in message
    assert expected_gateway_detail in message
    assert "sk-test-gateway-secret" not in message
    assert "sk-test-scoped-smoke" not in message
    assert "test-scoped-token-id" not in message
    assert not proof_path.exists()
    assert not record_dir.exists()
    assert runner.cleaned is True
    scoped_gateway_key.key_usage.assert_awaited_once_with("test-scoped-token-id")


@pytest.mark.asyncio
async def test_smoke_gateway_skips_gateway_token_fallback_when_judge_shares_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scoped_gateway_key, warm_registry
) -> None:
    """When --judge shares the scoped key, judge tokens cannot satisfy agent usage."""
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.toml").write_text("schema_version = '1.4'\n")
    output = tmp_path / "run"
    trial = output / "trial"
    trial.mkdir(parents=True)
    (output / "result.json").write_text("{}")
    payload = _trial_result()
    payload["agent_result"] = {"n_input_tokens": 0, "n_output_tokens": 0}
    (trial / "result.json").write_text(json.dumps(payload))
    runner = _Runner(output)
    scoped_gateway_key.key_usage.return_value = GatewayUsage(
        requests=1,
        prompt_tokens=400,
        completion_tokens=100,
        spend_usd=0.01,
        failed_requests=0,
    )
    monkeypatch.setattr(_gateway_smoke, "LocalHarborRunner", lambda *a, **k: runner)
    monkeypatch.setattr(
        _gateway_smoke, "refresh_harness_registry", lambda *a, **k: None
    )
    proof_path = tmp_path / "gateway-smokes.json"

    with pytest.raises(ValueError) as exc_info:
        await _gateway_smoke.run_gateway_smoke(
            settings=_settings(tmp_path),
            task=task,
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            proof_path=proof_path,
            registry_path=tmp_path / "harnesses.json",
            timeout_seconds=10,
            judge="sh-0123abcd-qwen",
        )

    message = str(exc_info.value)
    assert "tokens=0" in message
    assert "shared judge key" in message
    assert "sk-test-gateway-secret" not in message
    assert "sk-test-scoped-smoke" not in message
    assert "test-scoped-token-id" not in message
    assert not proof_path.exists()
    assert runner.cleaned is True
    scoped_gateway_key.key_usage.assert_not_awaited()
