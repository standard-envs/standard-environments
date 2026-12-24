"""One bounded request to the WorkOS API, shared by GE's WorkOS clients."""

from __future__ import annotations

from typing import Any

import httpx

from ge_core.ports.identity import ProfileUnavailable

_MAX_BODY = 1_000_000


class WorkOSUnavailable(ProfileUnavailable):
    """WorkOS did not answer, or answered with more than the body limit."""


async def workos_request(
    api_key: str,
    transport: httpx.AsyncBaseTransport | None,
    method: str,
    url: str,
    *,
    json: dict[str, Any] | None = None,
    params: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    """Status and body of one call: Bearer key, ten seconds, no redirects, 1 MB cap."""
    try:
        async with (
            httpx.AsyncClient(
                transport=transport, timeout=10, follow_redirects=False
            ) as client,
            client.stream(
                method,
                url,
                json=json,
                params=params,
                headers={"Authorization": f"Bearer {api_key}"},
            ) as response,
        ):
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > _MAX_BODY:
                    raise WorkOSUnavailable("WorkOS response exceeds size limit")
    except httpx.HTTPError as exc:
        raise WorkOSUnavailable("WorkOS did not answer") from exc
    return response.status_code, bytes(body)
