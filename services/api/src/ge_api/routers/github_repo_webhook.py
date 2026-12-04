"""The repo-sources App's webhook: a push to a default branch or a repository change
marks the stored snapshots stale and starts their refresh."""

from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, HTTPException, Request, Response, status

from ge_api.deps import ApiConfig, DbSession, SnapshotStarter
from ge_api.services.github_webhooks import signature_matches
from ge_api.services.repo_sources import mark_snapshot_stale

router = APIRouter(
    prefix="/repo-sources/github", tags=["repo-sources"], include_in_schema=False
)


@router.post("/webhook")
async def repo_source_webhook(
    request: Request, api: ApiConfig, session: DbSession, start: SnapshotStarter
) -> Response:
    """Verify the delivery before any database read, then refresh what it names."""
    secret = api.repo_sources_webhook_secret
    secret_value = secret.get_secret_value() if secret is not None else ""
    if not secret_value:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    body = await request.body()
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
    source_ids = await mark_snapshot_stale(
        session, request.headers.get("x-github-event", ""), payload
    )
    await session.commit()
    results = await asyncio.gather(
        *(start(source_id) for source_id in source_ids), return_exceptions=True
    )
    failed = [result for result in results if isinstance(result, BaseException)]
    if failed:
        raise failed[0]
    return Response(status_code=status.HTTP_202_ACCEPTED)
