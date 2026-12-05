"""Safe source snapshots for admin display, published only from current observations."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any

import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy import Insert, Update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.async_tasks import await_without_cancelling
from ge_api.db.tables import PluginSourceDisplay
from ge_api.services.plugin_events import plugin_context, store_trigger_state
from ge_core.adapters.factory import Services
from ge_core.plugin_trigger import (
    SourcesFunctions,
    SourcesView,
    TriggerContext,
    load_sources,
)
from ge_core.run_plugins import Plugin, load_plugins, plugins_root
from ge_core.scrubber import scrub


class SourceCheckRead(BaseModel):
    """One provider check safe to show to an admin."""

    name: str
    ok: bool
    detail: str = ""


class SourceRowRead(BaseModel):
    """One saved source's declared values and provider checks."""

    values: dict[str, Any]
    checks: list[SourceCheckRead]


class SourcesRead(BaseModel):
    """The saved sources and whether consent is needed and available."""

    rows: list[SourceRowRead]
    needs_sign_in: bool = False
    sign_in: bool = False


class SourcesRevisionRead(SourcesRead):
    """A committed source view and the revision Zero will deliver."""

    revision: int


def source_view(found: Plugin, view: SourcesView) -> SourcesRead:
    """Project declared values and provider-approved details without private state."""
    spec = found.manifest.sources
    assert spec is not None
    rows = []
    for row in view.rows:
        values = {}
        for field in spec.fields:
            value = row.values.get(field.name)
            if (
                (field.kind == "text" and isinstance(value, str))
                or (field.kind == "flag" and isinstance(value, bool))
                or (
                    field.kind == "list"
                    and isinstance(value, list)
                    and all(isinstance(item, str) for item in value)
                )
            ):
                values[field.name] = value
        checks = [
            SourceCheckRead(
                name=check.name, ok=check.ok, detail=scrub(check.display_detail)
            )
            for check in row.checks
        ]
        rows.append(SourceRowRead(values=values, checks=checks))
    return SourcesRead(
        rows=rows,
        needs_sign_in=view.needs_sign_in,
        sign_in=bool(found.manifest.sign_ins),
    )


async def capture_sources(
    session: AsyncSession, services: Services, name: str
) -> tuple[int | None, TriggerContext]:
    """Read the revision and state, then release the transaction."""
    revision = await session.scalar(
        sa.select(PluginSourceDisplay.revision).where(
            PluginSourceDisplay.plugin == name
        )
    )
    return revision, await plugin_context(session, services, name)


async def apply_sources(
    session: AsyncSession,
    services: Services,
    found: Plugin,
    functions: SourcesFunctions,
    rows: list[dict[str, Any]],
) -> SourcesRevisionRead | None:
    """Admit one provider write and its state commit per plugin across processes."""
    try:
        locked = await session.execute(
            sa.text("SELECT pg_try_advisory_xact_lock(hashtextextended(:scope, 0))"),
            {"scope": f"plugin-sources-save:{found.name}"},
        )
        if not locked.scalar_one():
            await await_without_cancelling(asyncio.create_task(session.rollback()))
            return None
        context = await plugin_context(
            session, services, found.name, release_transaction=False
        )

        async def save_and_commit() -> SourcesRevisionRead | None:
            """Finish provider work and its transaction before cancellation escapes."""
            saved = await asyncio.to_thread(functions.save, context, rows)
            return await commit_sources(
                session, found.name, None, source_view(found, saved.view), saved.state
            )

        return await await_without_cancelling(asyncio.create_task(save_and_commit()))
    except BaseException:
        await await_without_cancelling(asyncio.create_task(session.rollback()))
        raise


async def commit_sources(
    session: AsyncSession,
    name: str,
    expected: int | None,
    view: SourcesRead,
    state: Mapping[str, str] | None = None,
) -> SourcesRevisionRead | None:
    """Commit saves atomically and reject stale observations."""
    payload = view.model_dump(mode="json")
    statement: Insert | Update
    if state is not None:
        # Save holds its plugin lock through this state and display commit.
        # Recheck may advance the revision while the provider write is in flight.
        saved = insert(PluginSourceDisplay).values(
            plugin=name, view=payload, revision=1
        )
        statement = saved.on_conflict_do_update(
            index_elements=[PluginSourceDisplay.plugin],
            set_={
                "view": saved.excluded.view,
                "revision": PluginSourceDisplay.revision + 1,
            },
        ).returning(PluginSourceDisplay.revision)
    elif expected is None:
        statement = (
            insert(PluginSourceDisplay)
            .values(plugin=name, view=payload, revision=1)
            .on_conflict_do_nothing(index_elements=[PluginSourceDisplay.plugin])
            .returning(PluginSourceDisplay.revision)
        )
    else:
        statement = (
            sa.update(PluginSourceDisplay)
            .where(
                PluginSourceDisplay.plugin == name,
                PluginSourceDisplay.revision == expected,
            )
            .values(view=payload, revision=PluginSourceDisplay.revision + 1)
            .returning(PluginSourceDisplay.revision)
        )
    try:
        revision = await session.scalar(statement)
        if revision is None:
            await session.rollback()
            return None
        if state is not None:
            await store_trigger_state(session, name, state)
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    return SourcesRevisionRead(**payload, revision=revision)


async def observe_sources(
    session: AsyncSession,
    services: Services,
    found: Plugin,
    functions: SourcesFunctions,
    *,
    bootstrap: bool = False,
) -> SourcesRevisionRead | None:
    """Read the provider once outside a transaction, then publish if still current."""
    revision, context = await capture_sources(session, services, found.name)
    if bootstrap and revision is not None:
        return None
    view = await asyncio.to_thread(functions.read, context)
    return await commit_sources(session, found.name, revision, source_view(found, view))


async def publish_plugin_sources(
    sessions: async_sessionmaker[AsyncSession], services: Services
) -> None:
    """Bootstrap missing displays once, continuing after provider failures."""
    root = plugins_root()
    if root is None:
        return
    for found in load_plugins(root):
        if found.manifest.sources is None:
            continue
        try:
            functions = load_sources(found)
            assert functions is not None
            async with sessions() as session:
                await observe_sources(
                    session, services, found, functions, bootstrap=True
                )
        except Exception as error:  # noqa: BLE001 -- provider failures must not stop startup
            logging.getLogger(__name__).warning(
                "Plugin sources bootstrap failed for %s: %s",
                found.name,
                type(error).__name__,
            )
