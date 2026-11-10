"""Slack's interactivity request URL: a signed press of a button on a run's message.
Slack does not retry a press, so a failure is answered to the presser, never silent."""

from __future__ import annotations

import logging
import time

import httpx
from fastapi import APIRouter, HTTPException, Request, Response, status

from ge_api.deps import ApiConfig, CoreServices, DbSession, ModelCatalogs
from ge_api.services.plugin_events import launch_event
from ge_api.services.plugin_slack import (
    Reply,
    answer_press,
    read_press,
    signature_matches,
)
from ge_core.gcp_batch.credentials import worker_credentials
from ge_core.plugin_trigger import google_token
from ge_core.run_plugins import PluginManifestError, plugin, plugins_root
from ge_core.scrubber import scrub

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/plugin-events", tags=["plugin-events"], include_in_schema=False
)


def _token(account: str):  # noqa: ANN202 -- a token supplier, built on its first call
    """A Google token of the Batch worker account, impersonated only when the plugin's
    function first asks for one (in its thread), so a refused press mints nothing."""
    supplier = None

    def token() -> str:
        """A valid access token of the worker account."""
        nonlocal supplier
        if supplier is None:
            supplier = google_token(worker_credentials(account))
        return supplier()

    return token


async def post_reply(url: str, body: dict[str, object]) -> None:
    """Answer the press at Slack's `response_url`, which needs no token."""
    async with httpx.AsyncClient(timeout=10.0) as http:
        await http.post(url, json=body)


@router.post("/slack")
async def slack_press(
    request: Request,
    api: ApiConfig,
    services: CoreServices,
    session: DbSession,
    catalogs: ModelCatalogs,
) -> Response:
    """Verify Slack's signature, hand the press to the plugin it names, answer it."""
    secret = (
        api.slack_signing_secret.get_secret_value() if api.slack_signing_secret else ""
    )
    if not secret:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    body = await request.body()
    stamp = request.headers.get("x-slack-request-timestamp", "")
    claimed = request.headers.get("x-slack-signature", "")
    if not signature_matches(secret, stamp, claimed, body, time.time()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid signature")
    press = read_press(body)
    root = plugins_root()
    if press is None or root is None:
        return Response(status_code=status.HTTP_200_OK)
    try:
        found = plugin(press.plugin, root)
        reply = await answer_press(
            session,
            found,
            press,
            project=services.settings.gcpbatch.project or "",
            token=_token(services.settings.gcpbatch.worker_service_account or ""),
            launch=lambda db, name, event: launch_event(
                db, services, api, catalogs, name, event
            ),
        )
    except PluginManifestError:
        reply = Reply("No such plugin.", done=False)
    except Exception as error:  # noqa: BLE001 -- the presser hears why, not a silent button
        logger.warning(
            "slack press failed: %s", scrub(f"{type(error).__name__}: {error}")
        )
        reply = Reply(f"That did not work: {type(error).__name__}", done=False)
    await post_reply(press.response_url, reply.message(press.text))
    return Response(status_code=status.HTTP_200_OK)
