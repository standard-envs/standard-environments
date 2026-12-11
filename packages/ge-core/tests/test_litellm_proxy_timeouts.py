from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest
from test_litellm_proxy import _platform_row

from ge_cli_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient, LiteLlmProxyError


# Review finding shown invalid: proving no 2 s cap needs an answer past 2 s; a
# 2.2 s response is simulated against the active `asyncio.timeout` and `httpx`
# request timeouts, so the test passes without sleeping 2.2 s.
async def test_a_slow_listing_still_lists_within_the_client_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The client lists a gateway's models when an answer arrives after 2.2 s,
    bounded only by the client's `asyncio.timeout` and `httpx` timeouts."""
    active: list[float | None] = []
    bounds = _record_timeouts(monkeypatch, active=active)

    async def respond(request: httpx.Request) -> httpx.Response:
        """Simulate a 2.2 s answer against active bounds and httpx's read timeout."""
        if any(delay is not None and delay <= 2.2 for delay in active):
            raise TimeoutError
        http_timeout = request.extensions.get("timeout") or {}
        read_timeout = http_timeout.get("read")
        if isinstance(read_timeout, (int, float)) and read_timeout <= 2.2:
            raise httpx.ReadTimeout("simulated 2.2 s read timeout", request=request)
        return httpx.Response(200, json={"data": [_platform_row("slow")]})

    provider = PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        listed = await client.platform_models(provider)

    assert bounds == [10.0]
    assert [model.provider_model_id for model in listed] == ["cheaperinference/slow"]


def _record_timeouts(
    monkeypatch: pytest.MonkeyPatch, *, active: list[float | None] | None = None
) -> list[float | None]:
    """The delay of every `asyncio.timeout` the test then enters, each still applied;
    `asyncio.wait_for` calls its own copy, so a test's hang guard is not recorded."""
    real_timeout = asyncio.timeout
    bounds: list[float | None] = []

    if active is None:

        def recording_timeout(delay: float | None) -> asyncio.Timeout:
            """Note the bound a wait is given, then apply it."""
            bounds.append(delay)
            return real_timeout(delay)

        monkeypatch.setattr(asyncio, "timeout", recording_timeout)
        return bounds

    @asynccontextmanager
    async def tracking_timeout(
        delay: float | None,
    ) -> AsyncIterator[asyncio.Timeout]:
        """Note the bound, track it while entered, and apply the real timeout."""
        bounds.append(delay)
        active.append(delay)
        try:
            async with real_timeout(delay) as entered:
                yield entered
        finally:
            active.pop()

    monkeypatch.setattr(asyncio, "timeout", tracking_timeout)
    return bounds


async def test_a_stalled_identity_token_fails_a_gateway_request_in_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token fetch that never returns fails the request, and its wait is bounded by
    exactly the client's configured timeout."""
    bounds = _record_timeouts(monkeypatch)

    async def stalled() -> str:
        """A token fetch that never returns."""
        return await asyncio.get_running_loop().create_future()

    async def respond(_request: httpx.Request) -> httpx.Response:
        """Answer at once; a bounded token wait never gets here."""
        return httpx.Response(200, json={"status": "healthy"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test",
            master_key="sk-master",
            http=http,
            timeout_seconds=0.2,
            identity_token_provider=stalled,
        )
        # The 5 s bound only keeps an unbounded token wait from hanging the suite.
        with pytest.raises(LiteLlmProxyError, match="identity token was unavailable"):
            await asyncio.wait_for(
                client._request("GET", "/health/readiness"), timeout=5
            )

    assert bounds == [0.2]


async def test_a_drip_fed_listing_fails_within_the_client_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `/model/info` that never finishes fails each listing under exactly the
    client's timeout, and a repeat listing asks the gateway again."""
    bounds = _record_timeouts(monkeypatch)
    requests = 0

    async def respond(_request: httpx.Request) -> httpx.Response:
        """Never finish, as a gateway dripping bytes past httpx's per-read timeout."""
        nonlocal requests
        requests += 1
        return await asyncio.get_running_loop().create_future()

    provider = PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test",
            master_key="sk-master",
            http=http,
            timeout_seconds=0.2,
        )
        for _ in range(2):
            # The 5 s bound only keeps an unbounded load from hanging the suite.
            with pytest.raises(LiteLlmProxyError, match="platform catalog timed out"):
                await asyncio.wait_for(client.platform_models(provider), timeout=5)

    assert (bounds, requests) == ([0.2, 0.2], 2)
