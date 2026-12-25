"""The repo-sources App's webhook: a push to a default branch or a repository change
marks the stored snapshots stale and starts their refresh."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any, cast

from fastapi import APIRouter, HTTPException, Request, Response, status

from ge_api.deps import ApiConfig, DbSession, SnapshotStarter
from ge_api.services.github_webhooks import signature_matches
from ge_api.services.repo_sources import mark_snapshot_stale

router = APIRouter(
    prefix="/repo-sources/github", tags=["repo-sources"], include_in_schema=False
)

#: 2026-12-05 #3470 review: the relay is public and unauthenticated; bound the body
#: before HMAC, including a chunked body whose Content-Length is absent or dishonest.
MAX_WEBHOOK_BYTES = 25 * 1024 * 1024

#: Yielded by a lifespan as `github_delivery_listener`: (event, delivery id, payload).
#: Only the payload is signed, the id may be "", and the listener logs its own errors.
GithubDeliveryListener = Callable[[str, str, dict[str, Any]], Awaitable[None]]


async def _bounded_body(request: Request) -> bytes:
    """The delivery's bytes, refused at 413 once they pass the public route's bound."""
    declared = request.headers.get("content-length")
    if (
        declared is not None
        and declared.isdigit()
        and int(declared) > MAX_WEBHOOK_BYTES
    ):
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "payload too large")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_WEBHOOK_BYTES:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "payload too large")
    return bytes(body)


@router.post("/webhook")
async def repo_source_webhook(
    request: Request, api: ApiConfig, session: DbSession, start: SnapshotStarter
) -> Response:
    """Verify the delivery before any database read, then refresh what it names and tell
    the listener, if there is one."""
    secret = api.repo_sources_webhook_secret
    secret_value = secret.get_secret_value() if secret is not None else ""
    if not secret_value:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    body = await _bounded_body(request)
    if not signature_matches(
        secret_value, request.headers.get("x-hub-signature-256", ""), body
    ):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid signature")
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid payload") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid payload")
    event = request.headers.get("x-github-event", "")
    source_ids = await mark_snapshot_stale(session, event, payload)
    await session.commit()
    work = [start(source_id) for source_id in source_ids]
    listener = cast(
        GithubDeliveryListener | None,
        getattr(request.state, "github_delivery_listener", None),
    )
    if listener is not None:
        # Review finding, invalid: awaited so a failure answers 500. A listener must
        # only record and start its work, to stay inside the web relay's 10 s.
        delivery_id = request.headers.get("x-github-delivery", "")
        work.append(listener(event, delivery_id, payload))
    results = await asyncio.gather(*work, return_exceptions=True)
    failed = [result for result in results if isinstance(result, BaseException)]
    if failed:
        raise failed[0]
    return Response(status_code=status.HTTP_202_ACCEPTED)
