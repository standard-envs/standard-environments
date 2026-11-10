"""A triggered plugin's sources, edited by an admin in Settings › Plugins: the plugin
reads, suggests and saves them, and the saved list is stored as the plugin's state."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from ge_api.deps import Admin, CoreServices, DbSession
from ge_api.routers.plugin_sign_in import plugin_context
from ge_api.services.plugin_events import store_trigger_state
from ge_core.plugin_trigger import (
    SourceError,
    SourcesFunctions,
    SourcesView,
    load_sources,
)
from ge_core.run_plugins import Plugin, PluginManifestError, plugin, plugins_root

router = APIRouter(
    prefix="/plugin-events", tags=["plugin-events"], include_in_schema=False
)


class SourceCheckRead(BaseModel):
    """One thing a source needs in its provider, and whether it is in place."""

    name: str
    ok: bool
    detail: str = ""


class SourceRowRead(BaseModel):
    """One saved source: its values and its checks."""

    values: dict[str, Any]
    checks: list[SourceCheckRead]


class SourcesRead(BaseModel):
    """The plugin's sources; `needs_sign_in` when the stored sign-in lacks a permission
    saving needs, and `sign_in` when the plugin has a link to fix that."""

    rows: list[SourceRowRead]
    needs_sign_in: bool = False
    sign_in: bool = False


class SourceSuggestionRead(BaseModel):
    """A source the plugin found that is not saved yet."""

    values: dict[str, Any]
    detail: str = ""


class SourcesWrite(BaseModel):
    """The whole list as the admin wants it, each row keyed by field name."""

    rows: list[dict[str, Any]] = Field(default_factory=list)


def _found(name: str) -> tuple[Plugin, SourcesFunctions]:
    """The shipped plugin *name* and its sources functions, else 404."""
    root = plugins_root()
    try:
        found = plugin(name, root) if root is not None else None
        functions = load_sources(found) if found is not None else None
    except PluginManifestError:
        found, functions = None, None
    if found is None or functions is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    return found, functions


def _read(found: Plugin, view: SourcesView) -> SourcesRead:
    """The view as the API returns it."""
    return SourcesRead(
        rows=[
            SourceRowRead(
                values=dict(row.values),
                checks=[
                    SourceCheckRead(name=c.name, ok=c.ok, detail=c.detail)
                    for c in row.checks
                ],
            )
            for row in view.rows
        ],
        needs_sign_in=view.needs_sign_in,
        sign_in=found.manifest.sign_in is not None,
    )


@router.get("/{name}/sources")
async def read_sources(
    name: str, _admin: Admin, session: DbSession, services: CoreServices
) -> SourcesRead:
    """The saved sources, each with whether its provider has what it needs."""
    found, functions = _found(name)
    context = await plugin_context(session, services, name)
    return _read(found, await asyncio.to_thread(functions.read, context))


@router.get("/{name}/sources/suggestions")
async def suggest_sources(
    name: str, _admin: Admin, session: DbSession, services: CoreServices
) -> list[SourceSuggestionRead]:
    """Sources the plugin found in its provider and not saved yet."""
    _, functions = _found(name)
    if functions.suggest is None:
        return []
    context = await plugin_context(session, services, name)
    found = await asyncio.to_thread(functions.suggest, context)
    return [
        SourceSuggestionRead(values=dict(item.values), detail=item.detail)
        for item in found
    ]


@router.put("/{name}/sources")
async def save_sources(
    name: str,
    body: SourcesWrite,
    _admin: Admin,
    session: DbSession,
    services: CoreServices,
) -> SourcesRead:
    """Check and apply the whole list, then store it; a bad row is a 422 naming it."""
    found, functions = _found(name)
    context = await plugin_context(session, services, name)
    try:
        saved = await asyncio.to_thread(functions.save, context, body.rows)
    except SourceError as error:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            {"field": error.field, "message": str(error)},
        ) from error
    # Not serialized with renewal or intake: one admin edits this list, and a save
    # racing the daily renewal or a new sender's first mail within these seconds heals
    # on the next save or renewal; that window is not worth a lock across Gmail calls.
    await store_trigger_state(session, name, saved.state)
    await session.commit()
    return _read(found, saved.view)
