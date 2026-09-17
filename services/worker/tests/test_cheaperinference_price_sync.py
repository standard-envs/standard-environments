"""Worker-side scheduling for the CheaperInference platform price sync (420).

Wire shapes are production-shaped: the LiteLLM `/model/info` platform row is
the one recorded in
packages/ge-core/tests/test_litellm_proxy.py::test_proxy_lists_only_one_platform_providers_db_models.
The sync's own wire protocol is covered in
packages/ge-core/tests/test_cheaperinference_sync.py; this file covers the
worker's cadence, startup staleness, bounded retry, off-tick task, and the
deployment-wide advisory lock, so `sync_cheaperinference_catalog` is stubbed.
The lock lives in Postgres, so these tests run on the real `engine`.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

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


def _registered_row(*, age: timedelta, priced: bool = True) -> dict:
    """Shaped like the LiteLLM `/model/info` row a prior sync writes."""
    observed_at = datetime.now(UTC) - age
    info = {
        "ge_platform_provider": "cheaperinference",
        "display_name": "GPT 4.1 Nano",
    }
    if priced:
        info |= {
            "input_cost_per_token": 0.000000085,
            "output_cost_per_token": 0.00000034,
            "pricing_checked_at": observed_at.isoformat(),
        }
    return {"model_name": "cheaperinference/gpt-4.1-nano", "model_info": info}


def _make_worker(tmp_path, engine: AsyncEngine, proxy, *, interval_seconds: int):
    settings = Settings(_env_file=None, data_dir=tmp_path)
    services = replace(build_services(settings), litellm_proxy=proxy)
    return service_module.JobService(
        async_sessionmaker(engine, expire_on_commit=False),
        services,
        WorkerSettings(
            _env_file=None,
            cheaperinference_sync_interval_seconds=interval_seconds,
        ),
    )


def _proxy(http: httpx.AsyncClient) -> LiteLlmProxyClient:
    return LiteLlmProxyClient(
        base_url="https://gateway.test", master_key="sk-master", http=http
    )


async def _run(worker) -> int:
    """Schedule the sync as the tick does and await the task it spawned."""
    task = worker._schedule_cheaperinference_sync()  # noqa: SLF001
    return await task if task is not None else 0


def test_the_cadence_never_exceeds_twelve_hours() -> None:
    """420 (Codex r1): red before -- a 48 h cadence silently outran the 24 h
    admission window; the setting refuses anything past 12 h."""
    with pytest.raises(ValueError, match="less than or equal to 43200"):
        WorkerSettings(_env_file=None, cheaperinference_sync_interval_seconds=48 * 3600)


async def test_sync_is_a_noop_without_a_platform_key(
    tmp_path, engine, monkeypatch, caplog
) -> None:
    """420: no CI_API_KEY means a clear, logged no-op -- never a crash."""
    monkeypatch.delenv("CI_API_KEY", raising=False)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_platform_info_rows([]))
    ) as http:
        worker = _make_worker(tmp_path, engine, _proxy(http), interval_seconds=21600)
        with caplog.at_level(logging.INFO, logger="ge_worker.service"):
            touched = await _run(worker)

    assert touched == 0
    assert "CI_API_KEY is not set" in caplog.text


async def test_worker_start_defers_when_recorded_prices_are_fresh(
    tmp_path, engine, monkeypatch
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
        worker = _make_worker(tmp_path, engine, _proxy(http), interval_seconds=21600)
        monkeypatch.setattr(
            service_module, "sync_cheaperinference_catalog", fail_if_called
        )
        touched = await _run(worker)

    assert touched == 0
    assert len(requests) == 1  # the staleness check only, no sync attempt


@pytest.mark.parametrize(
    "rows",
    [
        pytest.param(
            [_registered_row(age=timedelta(hours=7))], id="older-than-cadence"
        ),
        pytest.param([], id="no-rows-yet"),
        pytest.param(
            [_registered_row(age=timedelta(minutes=1), priced=False)], id="unpriced-row"
        ),
    ],
)
async def test_worker_start_syncs_when_recorded_prices_are_not_admissible(
    tmp_path, engine, monkeypatch, rows
) -> None:
    """420 (Codex r1): red before for the last two -- a restart syncs at once
    when prices outran the cadence, and also when nothing is priced yet."""
    monkeypatch.setenv("CI_API_KEY", "ci-secret")
    calls: list[tuple[object, str]] = []

    async def fake_sync(*, proxy, api_key):
        calls.append((proxy, api_key))
        return SyncResult(provider_models=1, upserted=1, retired=0)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_platform_info_rows(rows))
    ) as http:
        proxy = _proxy(http)
        worker = _make_worker(tmp_path, engine, proxy, interval_seconds=21600)
        monkeypatch.setattr(service_module, "sync_cheaperinference_catalog", fake_sync)
        touched = await _run(worker)

        assert touched == 1
        assert calls == [(proxy, "ci-secret")]


async def test_the_startup_delay_leaves_room_before_the_admission_cutoff(
    tmp_path, engine, monkeypatch
) -> None:
    """Codex (PR 428): with a 12-hour cadence and prices almost 12 hours old,
    waiting a whole interval would start the next attempt past the cutoff."""
    from ge_core.adapters.cheaperinference_catalog import PRICE_MAX_AGE

    monkeypatch.setenv("CI_API_KEY", "ci-secret")
    age = timedelta(hours=11, minutes=54)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_platform_info_rows([_registered_row(age=age)]))
    ) as http:
        worker = _make_worker(
            tmp_path, engine, _proxy(http), interval_seconds=12 * 3600
        )
        touched = await _run(worker)
        delay = worker._cheaperinference_sync_next_at - time.monotonic()  # noqa: SLF001

    assert touched == 0
    room = PRICE_MAX_AGE.total_seconds() - age.total_seconds() - delay
    # Codex (PR 428 r2): both attempts and the backoff between them.
    assert room >= 35 * 60, "two attempts and the backoff must fit before the cutoff"
    assert delay > 0


async def test_every_due_attempt_rechecks_the_shared_recorded_freshness(
    tmp_path, engine, monkeypatch
) -> None:
    """Codex (PR 428): another worker's completed pass must stand down this
    one, not only on its first attempt."""
    monkeypatch.setenv("CI_API_KEY", "ci-secret")
    calls = 0

    async def counting_sync(*, proxy, api_key):
        nonlocal calls
        calls += 1
        raise AssertionError("a fresh catalog needs no sync")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            _platform_info_rows([_registered_row(age=timedelta(minutes=5))])
        )
    ) as http:
        worker = _make_worker(tmp_path, engine, _proxy(http), interval_seconds=21600)
        monkeypatch.setattr(
            service_module, "sync_cheaperinference_catalog", counting_sync
        )
        first = await _run(worker)
        # A later due turn: the cadence has elapsed for this process.
        worker._cheaperinference_sync_next_at = time.monotonic() - 1  # noqa: SLF001
        second = await _run(worker)

    assert (first, second) == (0, 0)
    assert calls == 0


async def test_a_failed_sync_retries_within_fifteen_minutes_and_never_raises(
    tmp_path, engine, monkeypatch, caplog
) -> None:
    """420 (Codex r1): red before -- a failure waited a whole cadence; now it
    is retried within 15 min, still without overlapping or raising."""
    monkeypatch.setenv("CI_API_KEY", "ci-secret")
    attempts = 0

    async def failing_sync(*, proxy, api_key):
        nonlocal attempts
        attempts += 1
        raise ValueError("CheaperInference catalog is unavailable")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_platform_info_rows([]))
    ) as http:
        worker = _make_worker(tmp_path, engine, _proxy(http), interval_seconds=21600)
        monkeypatch.setattr(
            service_module, "sync_cheaperinference_catalog", failing_sync
        )
        with caplog.at_level(logging.WARNING, logger="ge_worker.service"):
            touched = await _run(worker)
        touched_again = await _run(worker)
        retry_in = worker._cheaperinference_sync_next_at - time.monotonic()  # noqa: SLF001

    assert touched == 0
    assert touched_again == 0
    assert attempts == 1  # the second call is still backed off, not retried
    assert 0 < retry_in <= 15 * 60
    assert worker._cheaperinference_sync_last_error == (  # noqa: SLF001
        "CheaperInference catalog is unavailable"
    )
    assert "cheaperinference price sync failed" in caplog.text


async def test_a_database_failure_while_taking_the_lock_is_recorded_not_raised(
    tmp_path, engine, monkeypatch, caplog
) -> None:
    """Codex (PR 428): the lock acquisition is inside the failure boundary, so
    a pool outage backs off instead of escaping the background task."""
    monkeypatch.setenv("CI_API_KEY", "ci-secret")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_platform_info_rows([]))
    ) as http:
        worker = _make_worker(tmp_path, engine, _proxy(http), interval_seconds=21600)

        def broken_sessionmaker():
            raise RuntimeError("pool exhausted")

        worker._sessionmaker = broken_sessionmaker  # noqa: SLF001
        with caplog.at_level(logging.WARNING, logger="ge_worker.service"):
            touched = await _run(worker)
        retry_in = worker._cheaperinference_sync_next_at - time.monotonic()  # noqa: SLF001

    assert touched == 0
    assert 0 < retry_in <= 15 * 60
    assert worker._cheaperinference_sync_last_error == "pool exhausted"  # noqa: SLF001
    assert "cheaperinference price sync failed" in caplog.text


async def test_the_tick_schedules_the_sync_off_the_loop_without_overlap(
    tmp_path, engine, monkeypatch
) -> None:
    """420 (Codex r1): red before -- the tick awaited the gateway inline; now
    it returns at once and a later tick re-uses the task still in flight."""
    monkeypatch.setenv("CI_API_KEY", "ci-secret")
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_sync(*, proxy, api_key):
        started.set()
        await release.wait()
        return SyncResult(provider_models=0, upserted=5, retired=0)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_platform_info_rows([]))
    ) as http:
        worker = _make_worker(tmp_path, engine, _proxy(http), interval_seconds=21600)
        monkeypatch.setattr(service_module, "sync_cheaperinference_catalog", slow_sync)

        first = worker._schedule_cheaperinference_sync()  # noqa: SLF001
        assert first is not None and not first.done()
        await started.wait()
        assert worker._schedule_cheaperinference_sync() is first  # noqa: SLF001
        release.set()
        assert await first == 5
        assert worker._schedule_cheaperinference_sync() is None  # noqa: SLF001


async def test_close_cancels_an_in_flight_sync_instead_of_waiting_on_it(
    tmp_path, engine, monkeypatch
) -> None:
    """420 (Codex r1): shutdown must not hang on a slow gateway; the sync is
    a tracked task that close() cancels and drains."""
    monkeypatch.setenv("CI_API_KEY", "ci-secret")
    started = asyncio.Event()

    async def hanging_sync(*, proxy, api_key):
        started.set()
        await asyncio.Event().wait()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_platform_info_rows([]))
    ) as http:
        worker = _make_worker(tmp_path, engine, _proxy(http), interval_seconds=21600)
        monkeypatch.setattr(
            service_module, "sync_cheaperinference_catalog", hanging_sync
        )
        task = worker._schedule_cheaperinference_sync()  # noqa: SLF001
        await started.wait()
        began = time.monotonic()
        await worker.close()
        assert time.monotonic() - began < 2.0
        assert task is not None and task.cancelled()


async def test_a_second_worker_yields_to_the_one_holding_the_lock(
    tmp_path, engine, monkeypatch, caplog
) -> None:
    """420 (Codex r1): red before -- two worker replicas both synced; the
    Postgres advisory lock lets only one run, the other retries later."""
    monkeypatch.setenv("CI_API_KEY", "ci-secret")
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow_sync(*, proxy, api_key):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return SyncResult(provider_models=0, upserted=3, retired=0)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_platform_info_rows([]))
    ) as http:
        holder = _make_worker(tmp_path, engine, _proxy(http), interval_seconds=21600)
        other = _make_worker(tmp_path, engine, _proxy(http), interval_seconds=21600)
        monkeypatch.setattr(service_module, "sync_cheaperinference_catalog", slow_sync)

        first = holder._schedule_cheaperinference_sync()  # noqa: SLF001
        assert first is not None
        await started.wait()
        with caplog.at_level(logging.INFO, logger="ge_worker.service"):
            second = await _run(other)
        release.set()
        first_result = await first

    assert calls == 1
    assert (second, first_result) == (0, 3)
    assert "another worker holds it" in caplog.text
    retry_in = other._cheaperinference_sync_next_at - time.monotonic()  # noqa: SLF001
    assert 0 < retry_in <= 15 * 60
