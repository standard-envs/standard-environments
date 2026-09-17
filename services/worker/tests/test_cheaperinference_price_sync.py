"""Worker-side scheduling for the CheaperInference platform price sync (420).

Wire shapes are production-shaped: the LiteLLM `/model/info` platform row is
the one recorded in
packages/ge-core/tests/test_litellm_proxy.py::test_proxy_lists_only_one_platform_providers_db_models.
The sync's own wire protocol (CheaperInference's `/v1/models` catalog, the
LiteLLM writes it produces) is already covered end-to-end in
packages/ge-core/tests/test_cheaperinference_sync.py; this file covers only
the worker's cadence, startup staleness check, backoff, and overlap guard, so
`sync_cheaperinference_catalog` itself is monkeypatched with a stub.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import httpx

from ge_core.adapters.cheaperinference_sync import SyncResult
from ge_core.adapters.factory import build_services
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.config import Settings
from ge_worker import service as service_module
from ge_worker.settings import WorkerSettings


def _platform_info_rows(rows: list[dict]):
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/model/info"
        return httpx.Response(200, json={"data": rows})

    return respond


def _registered_row(*, age: timedelta) -> dict:
    """Shaped like the LiteLLM `/model/info` row a prior sync writes."""
    observed_at = datetime.now(UTC) - age
    return {
        "model_name": "cheaperinference/gpt-4.1-nano",
        "model_info": {
            "ge_platform_provider": "cheaperinference",
            "display_name": "GPT 4.1 Nano",
            "input_cost_per_token": 0.000000085,
            "output_cost_per_token": 0.00000034,
            "pricing_checked_at": observed_at.isoformat(),
        },
    }


def _make_worker(tmp_path, proxy, *, interval_seconds: int):
    settings = Settings(_env_file=None, data_dir=tmp_path)
    services = replace(build_services(settings), litellm_proxy=proxy)
    return service_module.JobService(
        Mock(),
        services,
        WorkerSettings(
            _env_file=None,
            cheaperinference_sync_interval_seconds=interval_seconds,
        ),
    )


async def test_sync_is_a_noop_without_a_platform_key(
    tmp_path, monkeypatch, caplog
) -> None:
    """420: no CI_API_KEY means a clear, logged no-op -- never a crash."""
    monkeypatch.delenv("CI_API_KEY", raising=False)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_platform_info_rows([]))
    ) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        worker = _make_worker(tmp_path, proxy, interval_seconds=21600)
        with caplog.at_level(logging.INFO, logger="ge_worker.service"):
            touched = await worker._sync_cheaperinference_catalog()  # noqa: SLF001

    assert touched == 0
    assert "CI_API_KEY is not set" in caplog.text


async def test_worker_start_defers_when_recorded_prices_are_fresh(
    tmp_path, monkeypatch
) -> None:
    """420: a restart must not resync before the cadence has elapsed."""
    monkeypatch.setenv("CI_API_KEY", "ci-secret")
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _platform_info_rows([_registered_row(age=timedelta(minutes=1))])(request)

    async def fail_if_called(**_kwargs):
        raise AssertionError("sync must not run while prices are still fresh")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        worker = _make_worker(tmp_path, proxy, interval_seconds=21600)  # 6 h
        monkeypatch.setattr(
            service_module, "sync_cheaperinference_catalog", fail_if_called
        )
        touched = await worker._sync_cheaperinference_catalog()  # noqa: SLF001

    assert touched == 0
    assert len(requests) == 1  # the staleness check only, no sync attempt


async def test_worker_start_syncs_when_recorded_prices_outrun_the_cadence(
    tmp_path, monkeypatch
) -> None:
    """420: a restart must sync right away once prices are older than the cadence."""
    monkeypatch.setenv("CI_API_KEY", "ci-secret")
    calls: list[tuple[object, str]] = []

    async def fake_sync(*, proxy, api_key):
        calls.append((proxy, api_key))
        return SyncResult(provider_models=1, upserted=1, retired=0)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            _platform_info_rows([_registered_row(age=timedelta(hours=7))])
        )
    ) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        worker = _make_worker(tmp_path, proxy, interval_seconds=21600)  # 6 h
        monkeypatch.setattr(service_module, "sync_cheaperinference_catalog", fake_sync)
        touched = await worker._sync_cheaperinference_catalog()  # noqa: SLF001

        assert touched == 1
        assert calls == [(proxy, "ci-secret")]


async def test_a_failed_sync_backs_off_and_never_raises(
    tmp_path, monkeypatch, caplog
) -> None:
    """420: a failed sync logs the reason, keeps running, and backs off."""
    monkeypatch.setenv("CI_API_KEY", "ci-secret")
    attempts = 0

    async def failing_sync(*, proxy, api_key):
        nonlocal attempts
        attempts += 1
        raise ValueError("CheaperInference catalog is unavailable")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_platform_info_rows([]))
    ) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        worker = _make_worker(tmp_path, proxy, interval_seconds=21600)
        monkeypatch.setattr(
            service_module, "sync_cheaperinference_catalog", failing_sync
        )
        with caplog.at_level(logging.WARNING, logger="ge_worker.service"):
            touched = await worker._sync_cheaperinference_catalog()  # noqa: SLF001
        touched_again = await worker._sync_cheaperinference_catalog()  # noqa: SLF001

    assert touched == 0
    assert touched_again == 0
    assert attempts == 1  # the second call is still backed off, not retried
    assert worker._cheaperinference_sync_last_error == (
        "CheaperInference catalog is unavailable"
    )
    assert "cheaperinference price sync failed" in caplog.text


async def test_two_concurrent_calls_never_run_the_sync_twice(
    tmp_path, monkeypatch
) -> None:
    """420: concurrent callers must never overlap a sync in flight."""
    monkeypatch.setenv("CI_API_KEY", "ci-secret")
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow_sync(*, proxy, api_key):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return SyncResult(provider_models=0, upserted=5, retired=0)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_platform_info_rows([]))
    ) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        worker = _make_worker(tmp_path, proxy, interval_seconds=21600)
        monkeypatch.setattr(service_module, "sync_cheaperinference_catalog", slow_sync)

        first = asyncio.ensure_future(worker._sync_cheaperinference_catalog())
        await started.wait()
        second = await worker._sync_cheaperinference_catalog()  # noqa: SLF001
        release.set()
        first_result = await first

    assert calls == 1
    assert second == 0
    assert first_result == 5
