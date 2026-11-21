"""37: the start-up public list fetch is asked again after a failure until it stores."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import sqlalchemy as sa

from ge_api.db.tables import GatewayPlatformCatalog, PlatformCatalog
from ge_api.testing import worker_sessions
from ge_core.adapters.factory import Services, build_services
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient, LiteLlmProxyError
from ge_core.config import GcpBatchSettings, Settings
from ge_core.models.credential import CredentialProvider
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCatalog,
    ModelGateway,
    ModelPrice,
)
from ge_worker import main
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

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


async def test_a_failed_start_fetch_is_asked_again_until_the_row_is_stored(
    session, tmp_path, caplog
) -> None:
    """A 429 at deploy leaves no row; the start pass waits one backoff and asks again,
    so the row is stored without a restart."""
    down = replace(
        _live(),
        freshness=CatalogFreshness.UNAVAILABLE,
        models=(),
        reason=CatalogUnavailableReason.PROVIDER_RATE_LIMITED,
    )
    gateway = _Gateway(down, _live())
    services = replace(
        build_services(
            Settings(gcpbatch=GcpBatchSettings(), data_dir=tmp_path / "data")
        ),
        model_gateway=gateway,
    )
    service = JobService(worker_sessions(session), services, WorkerSettings())
    waits: list[float] = []

    async def wait(seconds: float) -> None:
        """Record the backoff instead of sleeping."""
        waits.append(seconds)

    caplog.set_level(logging.INFO, logger="ge_worker")
    await asyncio.wait_for(main._sync_platform_catalogs_at_start(service, wait), 5)

    row = await session.get(PlatformCatalog, "openrouter")
    assert row is not None
    assert [model["provider_model_id"] for model in row.models] == ["acme/alpha"]
    assert waits == [5]
    assert len(gateway.asked) == 2
    assert "platform catalog sync at start failed type=PlatformCatalogUnavailable" in (
        caplog.text
    )
    assert "synced platform catalogs at start changed=1" in caplog.text


async def test_a_start_fetch_cancelled_during_its_backoff_exits_clean() -> None:
    """Shutdown cancels a retry waiting out its backoff: the task ends cancelled, with
    no further fetch and no other error."""
    sync = AsyncMock(side_effect=RuntimeError("openrouter down"))
    service = SimpleNamespace(sync_platform_catalogs=sync)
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

    def __init__(self, failures: int = 0, empty: int = 0) -> None:
        """Fail *failures* reads, list nothing for *empty* more, and note each ask."""
        self.base_url = "http://127.0.0.1:4000"
        self.failures = failures
        self.empty = empty
        self.asked: list[str] = []

    async def platform_models(self, provider):
        """Raise while failures remain, then answer empty, as a bare gateway does."""
        self.asked.append(provider.id)
        if self.failures:
            self.failures -= 1
            raise LiteLlmProxyError("gateway down")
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


async def _stored_providers(session) -> set[str]:
    """Provider IDs written across the public and gateway-scoped tables."""
    public = await session.scalars(sa.select(PlatformCatalog.provider_id))
    gateway = await session.scalars(sa.select(GatewayPlatformCatalog.provider_id))
    return set(public) | set(gateway)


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


async def test_the_worker_pass_stores_the_gateway_listing_beside_the_public_list(
    session, tmp_path
) -> None:
    """36: one sync pass reads `/model/info` for each gateway provider into its row
    with the public list, so no roster or judge read has to."""
    services = _services(tmp_path, _Gateway(_live()), _Proxy())
    service = JobService(worker_sessions(session), services, WorkerSettings())

    assert await service.sync_platform_catalogs() == 3

    rows = await _stored_providers(session)
    assert set(rows) == {"openrouter", "cheaperinference", "deepseek"}


async def test_a_failed_gateway_read_at_start_is_asked_again_after_a_backoff(
    session, tmp_path
) -> None:
    """36: a gateway that is down at deploy leaves no gateway row; the start pass
    waits one backoff and asks again, with no hourly firing in between."""
    services = _services(tmp_path, _Gateway(_live(), _live()), _Proxy(failures=2))
    service = JobService(worker_sessions(session), services, WorkerSettings())
    waits: list[float] = []

    async def wait(seconds: float) -> None:
        """Record the backoff instead of sleeping."""
        waits.append(seconds)

    await asyncio.wait_for(main._sync_platform_catalogs_at_start(service, wait), 5)

    rows = await _stored_providers(session)
    assert set(rows) == {"openrouter", "cheaperinference", "deepseek"}
    public = await session.scalars(sa.select(PlatformCatalog.provider_id))
    assert set(public) == {"openrouter"}
    gateway = await session.execute(
        sa.select(GatewayPlatformCatalog.gateway_id, GatewayPlatformCatalog.provider_id)
    )
    assert set(gateway.all()) == {
        ("http://127.0.0.1:4000", "cheaperinference"),
        ("http://127.0.0.1:4000", "deepseek"),
    }
    assert waits == [5]


async def test_a_start_retry_asks_again_for_only_the_provider_that_failed(
    session, tmp_path
) -> None:
    """36 (Code rule 10): of three providers one is down at deploy; the retry asks for
    that one, and the two lists already stored are not fetched a second time."""
    gateway = _Gateway(_live(), _live())
    proxy = _Proxy(failures=1)
    services = _services(tmp_path, gateway, proxy)
    service = JobService(worker_sessions(session), services, WorkerSettings())
    waits: list[float] = []

    async def wait(seconds: float) -> None:
        """Record the backoff instead of sleeping."""
        waits.append(seconds)

    await asyncio.wait_for(main._sync_platform_catalogs_at_start(service, wait), 5)

    rows = await _stored_providers(session)
    assert set(rows) == {"openrouter", "cheaperinference", "deepseek"}
    assert waits == [5]
    assert len(gateway.asked) == 1
    assert sorted(proxy.asked) == ["cheaperinference", "cheaperinference", "deepseek"]


async def test_a_start_pass_with_no_gateway_stores_the_public_list_and_ends(
    session, tmp_path
) -> None:
    """36 review: a deployment with no LiteLLM gateway has no listing to store, so the
    pass over every provider stores the public row and ends with no backoff."""
    services = _services(tmp_path, _Gateway(_live()))
    service = JobService(worker_sessions(session), services, WorkerSettings())

    async def wait(seconds: float) -> None:
        """Fail the test: this pass must never wait out a backoff."""
        raise AssertionError(f"asked again after {seconds} s")

    await asyncio.wait_for(main._sync_platform_catalogs_at_start(service, wait), 5)

    rows = await _stored_providers(session)
    assert set(rows) == {"openrouter"}


async def test_an_empty_gateway_listing_at_start_is_logged_and_asked_again(
    session, tmp_path, caplog
) -> None:
    """36 review: a gateway with no models for one provider stores no row for it, names
    it in the warning, and the retry asks for only that provider."""
    proxy = _Proxy(empty=1)
    services = _services(tmp_path, _Gateway(_live()), proxy)
    service = JobService(worker_sessions(session), services, WorkerSettings())
    waits: list[float] = []

    async def wait(seconds: float) -> None:
        """Record the backoff instead of sleeping."""
        waits.append(seconds)

    caplog.set_level(logging.INFO, logger="ge_worker")
    await asyncio.wait_for(main._sync_platform_catalogs_at_start(service, wait), 5)

    rows = await _stored_providers(session)
    assert set(rows) == {"openrouter", "cheaperinference", "deepseek"}
    assert waits == [5]
    assert proxy.asked == ["cheaperinference", "deepseek", "cheaperinference"]
    assert "failed=('cheaperinference',)" in caplog.text
