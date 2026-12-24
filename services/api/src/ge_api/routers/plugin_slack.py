"""Slack's interactivity request URL: a signed press of a button on a run's message.
Slack wants its 200 within 3 seconds, so the press is answered at `response_url`."""

from __future__ import annotations

import logging
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.deps import ApiConfig, CoreServices, DbSession, ModelCatalogs
from ge_api.services.platform_catalogs import catalogs_on_session
from ge_api.services.plugin_events import launch_event
from ge_api.services.plugin_slack import (
    Press,
    Reply,
    answer_press,
    read_press,
    signature_matches,
)
from ge_api.settings import ApiSettings
from ge_cli_core.scrubber import scrub
from ge_core.adapters.factory import Services
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.plugin_trigger import lazy_worker_token
from ge_core.run_plugins import PluginManifestError, plugin, plugins_root

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/plugin-events", tags=["plugin-events"], include_in_schema=False
)


async def post_reply(
    url: str,
    body: dict[str, object],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> bool:
    """Answer the press at Slack's `response_url`, which needs no token; a reply Slack
    will not take is logged, since the press has already changed what it changes."""
    try:
        async with httpx.AsyncClient(timeout=10.0, transport=transport) as http:
            (await http.post(url, json=body)).raise_for_status()
    except httpx.HTTPError as error:
        # The error's text carries the URL, which is the right to answer the press.
        status_code = (
            error.response.status_code
            if isinstance(error, httpx.HTTPStatusError)
            else None
        )
        logger.warning("slack reply failed: %s %s", type(error).__name__, status_code)
        return False
    return True


async def _answer(
    sessions: async_sessionmaker[AsyncSession],
    services: Services,
    api: ApiSettings,
    catalogs: ModelCatalogService,
    root: Path,
    press: Press,
) -> None:
    """Run the plugin's answer on its own session after Slack's 200, then post it."""
    try:
        async with sessions() as session:
            reply = await answer_press(
                session,
                plugin(press.plugin, root),
                press,
                project=services.settings.gcpbatch.project or "",
                token=lazy_worker_token(
                    services.settings.gcpbatch.worker_service_account or ""
                ),
                launch=lambda db, name, event: launch_event(
                    db,
                    services,
                    api,
                    catalogs_on_session(catalogs, sessions, db),
                    name,
                    event,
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


@router.post("/slack")
async def slack_press(
    request: Request,
    api: ApiConfig,
    services: CoreServices,
    session: DbSession,
    catalogs: ModelCatalogs,
    background: BackgroundTasks,
) -> Response:
    """Verify Slack's signature, then answer the press it names after the 200."""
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
    if press is not None and root is not None:
        # The request's session closes with the response; the answer opens its own on
        # the same bind (the engine, or a test's open connection).
        sessions = async_sessionmaker(
            bind=session.bind,
            expire_on_commit=False,
            autoflush=SESSION_AUTOFLUSH,
            join_transaction_mode="create_savepoint",
        )
        # Review note: a press lost to an API restart leaves the buttons in place and no
        # reply, so the presser sees nothing happened and presses again; a durable queue
        # for a one-admin button is not worth a new component.
        background.add_task(_answer, sessions, services, api, catalogs, root, press)
    return Response(status_code=status.HTTP_200_OK)
