"""Reward and token-usage validation coverage for operator gateway smokes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from test_gateway_smoke import _Runner, _settings, _trial_result

from ge_cli import _gateway_smoke
from ge_core.adapters.litellm_proxy import GatewayUsage, LiteLlmProxyError
from ge_core.harbor.provider_support import gateway_channel_for
from ge_core.ports.gateway_route import GatewayProtocol


@pytest.fixture(autouse=True)
def scoped_gateway_key(monkeypatch: pytest.MonkeyPatch):
    """Stub LiteLLM scoped key lifecycle calls for offline smoke validation tests."""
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


@pytest.fixture
def warm_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub registry discovery with a lightweight plan so every test runs under 1 s."""

    def _plan(harness: str, gateway_model: str) -> SimpleNamespace:
        """Return a minimal gateway smoke plan without importing Harbor agents."""
        channel = gateway_channel_for(harness)
        return SimpleNamespace(
            channel=channel,
            harbor_model=channel.harbor_model(gateway_model),
            protocol=GatewayProtocol.OPENAI_COMPATIBLE,
        )

    monkeypatch.setattr(_gateway_smoke, "discover_harness_registry", lambda: {})
    monkeypatch.setattr(
        _gateway_smoke.HarnessRegistryView,
        "from_snapshot",
        classmethod(lambda cls, _snapshot: SimpleNamespace(gateway_smoke_plan=_plan)),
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
        (
            GatewayUsage(
                requests=1,
                prompt_tokens=50,
                completion_tokens=10,
                spend_usd=0.0,
                failed_requests=1,
            ),
            "gateway tokens=0",
        ),
        (None, "gateway tokens=unavailable"),
        (
            LiteLlmProxyError("boom sk-test-scoped-smoke"),
            "gateway tokens=unavailable",
        ),
    ],
    ids=("zero-usage", "failed-only-usage", "none-usage", "proxy-error"),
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
    assert "lag up to ~10s" in message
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


@pytest.mark.asyncio
async def test_cancellation_during_key_usage_revokes_key_without_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scoped_gateway_key, warm_registry
) -> None:
    """Cancelling while reading key_usage must still clean secrets and revoke key."""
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
    usage_started = asyncio.Event()

    async def blocked_usage(_token_id: str) -> GatewayUsage | None:
        """Block key_usage until the surrounding smoke task is cancelled."""
        usage_started.set()
        await asyncio.Event().wait()
        return None

    scoped_gateway_key.key_usage.side_effect = blocked_usage
    monkeypatch.setattr(_gateway_smoke, "LocalHarborRunner", lambda *a, **k: runner)
    monkeypatch.setattr(
        _gateway_smoke, "refresh_harness_registry", lambda *a, **k: None
    )
    proof_path = tmp_path / "gateway-smokes.json"
    record_dir = tmp_path / "jobs"
    execution = asyncio.create_task(
        _gateway_smoke.run_gateway_smoke(
            settings=_settings(tmp_path),
            task=task,
            harness="goose",
            gateway_model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            proof_path=proof_path,
            registry_path=tmp_path / "harnesses.json",
            timeout_seconds=10,
            record_dir=record_dir,
        )
    )
    await usage_started.wait()
    execution.cancel()

    with pytest.raises(asyncio.CancelledError):
        await execution

    scoped_gateway_key.revoke.assert_awaited_once_with("test-scoped-token-id")
    assert runner.cleaned is True
    assert not proof_path.exists()
    assert not record_dir.exists()
