"""A plugin's sign-ins (`[[sign_ins]]`): an admin goes to a provider's consent page and
back, the plugin stores what comes back, and a mailbox's watch is renewed at once. The
first row keeps `/sign-in` (the path Google has registered); `/sign-in/<name>` serves
every row."""

from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import UTC, datetime, timedelta
from html import escape

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse

from ge_api.db.clock import database_now
from ge_api.db.tables import PluginTriggerState
from ge_api.deps import Admin, CoreServices, DbSession
from ge_api.services.plugin_events import (
    checked_renewal,
    plugin_context,
    renew_at_value,
    store_renewal_state,
    store_trigger_state,
)
from ge_api.services.plugin_sources import observe_sources
from ge_core.plugin_trigger import (
    RENEW_AT_KEY,
    load_renew,
    load_sign_in,
    load_sources,
    sign_in_spec,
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


def _found(name: str, which: str | None = None) -> Plugin:
    """The shipped plugin *name* if it declares sign-in *which* (else any), else 404."""
    root = plugins_root()
    try:
        found = plugin(name, root) if root is not None else None
    except PluginManifestError:
        found = None
    if found is None or sign_in_spec(found, which) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    return found


@router.get("/{name}/sign-in")
async def sign_in(
    name: str, admin: Admin, session: DbSession, services: CoreServices
) -> Response:
    """The first sign-in's consent page (the link renewal posts to Slack)."""
    return await _start(name, None, admin, session, services)


@router.get("/{name}/sign-in/callback")
async def sign_in_callback(
    name: str,
    admin: Admin,
    session: DbSession,
    services: CoreServices,
    code: str = "",
    state: str = "",
) -> HTMLResponse:
    """The first sign-in's return, at the path its provider has registered."""
    return await _finish(name, None, admin, session, services, code, state)


@router.get("/{name}/sign-in/{which}")
async def named_sign_in(
    name: str, which: str, admin: Admin, session: DbSession, services: CoreServices
) -> Response:
    """Sign-in *which*'s consent page (a card button)."""
    return await _start(name, which, admin, session, services)


@router.get("/{name}/sign-in/{which}/callback")
async def named_sign_in_callback(
    name: str,
    which: str,
    admin: Admin,
    session: DbSession,
    services: CoreServices,
    code: str = "",
    state: str = "",
) -> HTMLResponse:
    """Sign-in *which*'s return."""
    return await _finish(name, which, admin, session, services, code, state)


async def _start(
    name: str,
    which: str | None,
    admin: Admin,
    session: DbSession,
    services: CoreServices,
) -> Response:
    """Keep a one-time `state` for this admin, then send them to the consent page."""
    found = _found(name, which)
    sign = load_sign_in(found, which)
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


async def _finish(
    name: str,
    which: str | None,
    admin: Admin,
    session: DbSession,
    services: CoreServices,
    code: str,
    state: str,
) -> HTMLResponse:
    """Check the `state` this admin started, let the plugin store the code's result, and
    renew the source's watch when the row says so, saying in the page what happened."""
    found = _found(name, which)
    spec = sign_in_spec(found, which)
    sign = load_sign_in(found, which)
    assert spec is not None and sign is not None
    # Reviewed 2026-11-11 (PR 1773): the state is not tied to the row. Each provider
    # sends its code only to its own callback; a code taken to another row's callback
    # fails that provider's exchange, and no two rows share a provider.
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
        renew = load_renew(found) if spec.renews else None
        if renew is not None:
            seen = renew_at_value(context.state)
            result = await asyncio.to_thread(renew, context)
            now = await database_now(session)
            result = checked_renewal(result, now)
            kept = dict(result.state)
            if result.error is not None:
                # The worker retries on the new sign-in now, not at the old deadline.
                kept[RENEW_AT_KEY] = now.isoformat()
            await store_renewal_state(session, name, kept, seen)
            await session.commit()
            if result.error is not None:
                raise result.error
    except Exception as error:  # noqa: BLE001 -- the admin reads why on the page
        why = escape(scrub(f"{type(error).__name__}: {error}"))
        return HTMLResponse(
            f"<p>The sign-in did not finish: {why}</p>", status_code=502
        )
    message = f"<p>{escape(found.manifest.title)}: {escape(spec.title)} finished.</p>"
    if spec.renews:
        refresh_failed = False
        try:
            functions = load_sources(found)
            if functions is not None:
                refresh_failed = (
                    await observe_sources(session, services, found, functions) is None
                )
        except Exception as error:  # noqa: BLE001 -- consent succeeded even if checks fail
            refresh_failed = True
            logging.getLogger(__name__).warning(
                "Plugin sources after consent failed for %s: %s",
                name,
                type(error).__name__,
            )
        if refresh_failed:
            message += (
                "<p>The saved source checks could not be refreshed. "
                "Select Recheck in Settings → Plugins to refresh them.</p>"
            )
    return HTMLResponse(message)
