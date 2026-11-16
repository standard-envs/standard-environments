from __future__ import annotations

import asyncio

import httpx
import pytest
from test_litellm_proxy import _platform_row

from ge_core.adapters.litellm_proxy import LiteLlmProxyClient, LiteLlmProxyError
from ge_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS


# Review finding shown invalid: proving no 2 s cap needs an answer past 2 s, as
# test_litellm_proxy.py's slow background refresh test does; the passing run races
# no deadline, and the old cap fired at 2.0 s, before the 2.2 s answer.
async def test_a_slow_cold_listing_still_lists_within_the_client_timeout() -> None:
    """The client lists a gateway's models when the gateway answers the first listing
    after 2 s, since only the client's timeout bounds a cold load."""

    async def respond(_request: httpx.Request) -> httpx.Response:
        """Answer the first listing after 2.2 s."""
        await asyncio.sleep(2.2)
        return httpx.Response(200, json={"data": [_platform_row("slow")]})

    provider = PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        listed = await client.platform_models(provider)

    assert [model.provider_model_id for model in listed] == ["cheaperinference/slow"]


def _record_timeouts(monkeypatch: pytest.MonkeyPatch) -> list[float | None]:
    """The delay of every `asyncio.timeout` the test then enters, each still applied;
    `asyncio.wait_for` calls its own copy, so a test's hang guard is not recorded."""
    real_timeout = asyncio.timeout
    bounds: list[float | None] = []

    def recording_timeout(delay: float | None) -> asyncio.Timeout:
        """Note the bound a wait is given, then apply it."""
        bounds.append(delay)
        return real_timeout(delay)

    monkeypatch.setattr(asyncio, "timeout", recording_timeout)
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


async def test_a_drip_fed_cold_listing_fails_within_the_client_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `/model/info` that never finishes fails a cold listing under exactly the
    client's timeout, and the next read gets that failure cached, with no request."""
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

    assert (bounds, requests) == ([0.2], 1)


async def test_a_drip_fed_refresh_ends_within_the_client_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A background refresh whose `/model/info` never finishes ends under exactly the
    client's timeout, and reads keep the last listing."""
    from ge_core.adapters import litellm_proxy as module

    clock = [1000.0]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    bounds = _record_timeouts(monkeypatch)
    requests = 0

    async def respond(_request: httpx.Request) -> httpx.Response:
        """List at once, then never finish the refresh's listing."""
        nonlocal requests
        requests += 1
        if requests > 1:
            return await asyncio.get_running_loop().create_future()
        return httpx.Response(200, json={"data": [_platform_row("kept")]})

    provider = PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test",
            master_key="sk-master",
            http=http,
            timeout_seconds=0.2,
        )
        first = await client.platform_models(provider)
        clock[0] += module._PLATFORM_CATALOG_CACHE_SECONDS + 1
        served = await client.platform_models(provider)
        # The 5 s bound only keeps an unbounded refresh from hanging the suite.
        await asyncio.wait_for(
            asyncio.gather(*client._platform_refreshes.values()), timeout=5
        )
        after = await client.platform_models(provider)

    assert (bounds, requests) == ([0.2, 0.2], 2)
    assert served == first and after == first
