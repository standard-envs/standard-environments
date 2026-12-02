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










