"""A triggered plugin's "Sign in again" link: an admin goes to the consent page and
back, the plugin stores what comes back, and its source's watch is renewed at once."""

from __future__ import annotations

import asyncio
import secrets
from datetime import UTC, datetime, timedelta
from html import escape

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse

from ge_api.db.tables import PluginTriggerState
from ge_api.deps import Admin, CoreServices, DbSession
from ge_api.services.plugin_events import load_trigger_state, store_trigger_state
from ge_core.plugin_trigger import (
    TriggerContext,
    lazy_worker_token,
    load_renew,
    load_sign_in,
)
from ge_core.run_plugins import Plugin, PluginManifestError, plugin, plugins_root
from ge_core.scrubber import scrub

router = APIRouter(
    prefix="/plugin-events", tags=["plugin-events"], include_in_schema=False
)

#: The stored key for one sign-in's `state`; the row names the admin who started it.
STATE_KEY = "sign-in-state:{}"
#: How long a consent page may stay open before its `state` is refused.
STATE_LIFETIME = timedelta(minutes=10)


def _found(name: str) -> Plugin:
    """The shipped plugin *name* when it declares a sign-in, else 404."""
    root = plugins_root()
    try:
        found = plugin(name, root) if root is not None else None
    except PluginManifestError:
        found = None
    if found is None or found.manifest.sign_in is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    return found


async def plugin_context(
    session: DbSession, services: CoreServices, name: str
) -> TriggerContext:
    """What a plugin's API-run functions get: its state, project, a worker token."""
    batch = services.settings.gcpbatch
    state = await load_trigger_state(session, name)
    # End the read: the plugin then calls Google for up to a minute on no connection.
    await session.commit()
    return TriggerContext(
        name,
        batch.project or "",
        state,
        lazy_worker_token(batch.worker_service_account or ""),
    )


@router.get("/{name}/sign-in")
async def sign_in(
    name: str, admin: Admin, session: DbSession, services: CoreServices
) -> Response:
    """Keep a one-time `state` for this admin, then send them to the consent page."""
    found = _found(name)
    sign = load_sign_in(found)
    assert sign is not None
    state = secrets.token_urlsafe(24)
    # A consent page closed without returning leaves its state; drop the expired ones.
    await session.execute(
        sa.delete(PluginTriggerState).where(
            PluginTriggerState.plugin == name,
            PluginTriggerState.key.startswith(STATE_KEY.format("")),
            PluginTriggerState.updated_at < datetime.now(UTC) - STATE_LIFETIME,
        )
    )
    await store_trigger_state(session, name, {STATE_KEY.format(state): admin.user_id})
    await session.commit()
    url = await asyncio.to_thread(
        sign[0], await plugin_context(session, services, name), state
    )
    return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/{name}/sign-in/callback")
async def sign_in_callback(
    name: str,
    admin: Admin,
    session: DbSession,
    services: CoreServices,
    code: str = "",
    state: str = "",
) -> HTMLResponse:
    """Check the `state` this admin started, let the plugin store the code's result, and
    renew the source's watch, saying in the page what happened."""
    found = _found(name)
    sign = load_sign_in(found)
    assert sign is not None
    row = await session.get(PluginTriggerState, (name, STATE_KEY.format(state)))
    fresh = row is not None and datetime.now(UTC) - row.updated_at < STATE_LIFETIME
    # Review note: a state is spent whoever presents it. It travels only in the starting
    # admin's own redirect, so another admin holding it means the link leaked, and a
    # spent link is the safe outcome; the owner opens the Slack link again.
    if row is not None:
        await session.delete(row)
        await session.commit()
    if not code or not fresh or row is None or row.value != admin.user_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "this sign-in link expired")
    context = await plugin_context(session, services, name)
    try:
        await asyncio.to_thread(sign[1], context, code)
        renew = load_renew(found)
        if renew is not None:
            await asyncio.to_thread(renew, context)
    except Exception as error:  # noqa: BLE001 -- the admin reads why on the page
        why = escape(scrub(f"{type(error).__name__}: {error}"))
        return HTMLResponse(
            f"<p>The sign-in did not finish: {why}</p>", status_code=502
        )
    return HTMLResponse(f"<p>{escape(found.manifest.title)} is signed in again.</p>")
