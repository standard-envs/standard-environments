"""37: the start-up catalog fetch asks again for an unread list, not an empty one."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.services import platform_catalogs
from ge_core.adapters.factory import Services, build_services
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient, LiteLlmProxyError
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.config import GcpBatchSettings, Settings
from ge_core.models.credential import CredentialProvider
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    FreshnessRequirement,
    ModelCatalog,
    ModelGateway,
    ModelPrice,
)
from ge_worker import main
from ge_worker.service import JobService

_T0 = datetime(2026, 11, 19, 9, tzinfo=UTC)


def _live() -> ModelCatalog:
    """One OpenRouter model as the gateway answers a keyless read."""
    model = CatalogModel(
        provider_model_id="acme/alpha",
        harbor_model_name="openrouter/acme/alpha",
        display_name="acme/alpha",
        context_length=8192,
        input_modalities=("text",),
        output_modalities=("text",),
        supported_parameters=("tools",),
        price=ModelPrice(
            input_usd_per_token=Decimal("0.000002"),
            output_usd_per_token=Decimal("0.000002"),
            input_cache_read_usd_per_token=Decimal("0.0000002"),
            observed_at=_T0,
        ),
        provider="openrouter",
    )
    return ModelCatalog(
        provider=CredentialProvider.OPENROUTER,
        credential_id=None,
        endpoint="https://openrouter.ai/api/v1",
        freshness=CatalogFreshness.FRESH,
        models=(model,),
        observed_at=_T0,
        fresh_until=_T0 + timedelta(minutes=5),
        stale_until=_T0 + timedelta(minutes=30),
        provider_total=1,
    )


class _Gateway:
    """The live side: answers each keyless read with the next of *answers*."""

    def __init__(self, *answers: ModelCatalog) -> None:
        """Hold the answers in the order they are given, and start with no ask seen."""
        self.answers = list(answers)
        self.asked: list[FreshnessRequirement] = []

    async def list_models(self, credential, freshness):
        """The next answer, recording how fresh the read asked to be."""
        self.asked.append(freshness)
        return self.answers.pop(0)


async def test_a_start_fetch_cancelled_during_its_backoff_exits_clean() -> None:
    """Shutdown cancels a retry waiting out its backoff: the task ends cancelled, with
    no further fetch and no other error."""
    sync = AsyncMock(side_effect=RuntimeError("openrouter down"))
    service = cast(JobService, SimpleNamespace(sync_platform_catalogs=sync))
    waiting = asyncio.Event()

    async def wait(seconds: float) -> None:
        """Hold the backoff open until cancelled."""
        waiting.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(main._sync_platform_catalogs_at_start(service, wait))
    await asyncio.wait_for(waiting.wait(), 2)
    task.cancel()
    finished = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(finished[0], asyncio.CancelledError)
    assert task.cancelled()
    assert sync.await_count == 1


class _Proxy:
    """The LiteLLM listing: fails its first *failures* reads, lists nothing for the next
    *empty*, then lists one model."""

    def __init__(
        self, failures: int = 0, empty: int = 0, bare: tuple[str, ...] = ()
    ) -> None:
        """Fail *failures* reads, list nothing for *empty* more or ever for *bare*."""
        self.base_url = "http://127.0.0.1:4000"
        self.failures = failures
        self.empty = empty
        self.bare = bare
        self.asked: list[str] = []

    async def platform_models(self, provider):
        """Raise while failures remain, then answer empty, as a bare gateway does."""
        self.asked.append(provider.id)
        if self.failures:
            self.failures -= 1
            raise LiteLlmProxyError("gateway down")
        if provider.id in self.bare:
            return ()
        if self.empty:
            self.empty -= 1
            return ()
        return (
            CatalogModel(
                provider_model_id=f"{provider.id}/m",
                harbor_model_name=f"openai/{provider.id}/m",
                provider=provider.id,
                display_name="m",
            ),
        )


def _services(
    tmp_path: Path, gateway: _Gateway, proxy: _Proxy | None = None
) -> Services:
    """Worker services whose public list and gateway listing are the given fakes."""
    return replace(
        build_services(
            Settings(gcpbatch=GcpBatchSettings(), data_dir=tmp_path / "data")
        ),
        model_gateway=cast(ModelGateway, gateway),
        litellm_proxy=cast(LiteLlmProxyClient | None, proxy),
    )


def _refreshing(
    monkeypatch: pytest.MonkeyPatch, proxy: _Proxy | None, *public: ModelCatalog
) -> tuple[JobService, AsyncMock]:
    """A service running the real refresh over fake lists, and its gateway store."""
    answers = list(public)

    async def read(session, catalogs, provider_id):
        """The next public answer, as `refresh_stored_catalog` returns it."""
        return answers.pop(0), False

    store = AsyncMock(return_value=True)
    monkeypatch.setattr(platform_catalogs, "refresh_stored_catalog", read)
    monkeypatch.setattr(platform_catalogs, "_database_now", AsyncMock(return_value=_T0))
    monkeypatch.setattr(platform_catalogs, "_store_gateway_changed", store)
    stored = ("openrouter",) if public else ()
    catalogs = SimpleNamespace(stored_provider_ids=lambda: stored)

    async def sync(providers=None) -> int:
        """`JobService.sync_platform_catalogs` without the service around it."""
        changed = await platform_catalogs.refresh_platform_catalogs(
            cast("async_sessionmaker[AsyncSession]", nullcontext),
            cast(ModelCatalogService, catalogs),
            providers,
            proxy=cast(LiteLlmProxyClient | None, proxy),
        )
        return len(changed)

    service = SimpleNamespace(sync_platform_catalogs=sync)
    return cast(JobService, service), store


async def test_a_start_pass_does_not_retry_an_empty_gateway_list(
    monkeypatch, caplog
) -> None:
    """DeepSeek listing no models ends the pass after one call, logged with why."""
    proxy = _Proxy(bare=("deepseek",))
    service, store = _refreshing(monkeypatch, proxy)
    sleep = AsyncMock(side_effect=AssertionError("an empty list was retried"))

    await main._sync_platform_catalogs_at_start(service, sleep)

    assert proxy.asked == ["cheaperinference", "deepseek"]
    assert [call.args[2] for call in store.await_args_list] == ["cheaperinference"]
    assert "deepseek: no models listed" in caplog.text


@pytest.mark.parametrize("empties", [1, 2], ids=["then-listed", "then-empty"])
async def test_only_an_unread_gateway_list_is_retried(
    monkeypatch, caplog, empties
) -> None:
    """The unread list alone is asked again, and the pass ends once it is read."""
    proxy = _Proxy(failures=1, empty=empties)
    service, store = _refreshing(monkeypatch, proxy)
    sleep = AsyncMock()

    await main._sync_platform_catalogs_at_start(service, sleep)

    assert proxy.asked == ["cheaperinference", "deepseek", "cheaperinference"]
    sleep.assert_awaited_once_with(5)
    assert "cheaperinference: gateway down" in caplog.text
    assert "deepseek: no models listed" in caplog.text
    assert store.await_count == (1 if empties == 1 else 0)


@pytest.mark.parametrize(
    "freshness, retries",
    [(CatalogFreshness.FRESH, 0), (CatalogFreshness.UNAVAILABLE, 1)],
)
async def test_a_public_list_is_retried_only_when_it_was_not_read(
    monkeypatch, freshness, retries
) -> None:
    """A read public list with no models ends the pass; an unread one is asked again."""
    bare = replace(_live(), freshness=freshness, models=(), provider_total=0)
    service, _ = _refreshing(monkeypatch, None, bare, _live())
    sleep = AsyncMock()

    await main._sync_platform_catalogs_at_start(service, sleep)

    assert sleep.await_count == retries


async def test_a_refresh_still_reports_an_empty_gateway_list(monkeypatch) -> None:
    """The admin refresh fails naming the empty provider and stores no list for it."""
    service, store = _refreshing(monkeypatch, _Proxy(bare=("deepseek",)))

    with pytest.raises(
        platform_catalogs.PlatformCatalogUnavailable,
        match="deepseek: no models listed",
    ) as raised:
        await service.sync_platform_catalogs()

    assert raised.value.failed == ("deepseek",)
    assert [call.args[2] for call in store.await_args_list] == ["cheaperinference"]
