"""A triggered plugin's sources in Settings: admins read, save and get suggestions
through the plugin's own functions, a saved list is stored as its state, and a row the
plugin refuses comes back as a 422 naming the field."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from ge_api.db.tables import PluginTriggerState
from ge_api.routers import plugin_sign_in as sign_in_route
from ge_api.testing import as_user, write_triggered_plugin

PLUGIN = "event-demo"
TABLE = """
[sources]
title = "Mail sources"
key = "address"
read = "intake:read_sources"
save = "intake:save_sources"
suggest = "intake:suggest_sources"

[[sources.fields]]
name = "address"
label = "Sender address"
required = true
"""
HOOKS = '''

from ge_core.plugin_trigger import (
    SourceCheck, SourceError, SourceRow, SourcesSaved, SourcesView, SourceSuggestion,
)


def read_sources(context):
    """The stored rows, each with one passing check."""
    import json

    entry = context.state.get("mail-sources")
    rows = json.loads(entry.value) if entry else []
    found = tuple(SourceRow(row, (SourceCheck("label", True),)) for row in rows)
    return SourcesView(found, needs_sign_in=True)


def save_sources(context, rows):
    """Refuse an address without an at sign; store the rest as given."""
    import json

    for row in rows:
        if "@" not in row.get("address", ""):
            raise SourceError("address", "not an address")
    view = SourcesView(tuple(SourceRow(r) for r in rows))
    return SourcesSaved({"mail-sources": json.dumps(rows)}, view)


def suggest_sources(context):
    """One sender seen in the mailbox."""
    seen = {"address": "sc-noreply@google.com"}
    return [SourceSuggestion(seen, "2026-11-09 · New reasons")]
'''


@pytest.fixture
def sourced(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    """The triggered fixture plugin with a `[sources]` table and its three functions."""
    folder = write_triggered_plugin(tmp_path / "plugins")
    manifest = folder / "plugin.toml"
    manifest.write_text(manifest.read_text() + TABLE)
    intake = folder / "intake" / "__init__.py"
    intake.write_text(intake.read_text() + HOOKS)
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(tmp_path / "plugins"))
    monkeypatch.setattr(
        sign_in_route, "lazy_worker_token", lambda account: lambda: "tok"
    )


async def test_saving_stores_the_list_and_reading_returns_it(
    client, session, users, sourced
) -> None:
    """The plugin's saved state is what the next read is given."""
    url = f"/plugin-events/{PLUGIN}/sources"
    rows = [{"address": "sc-noreply@google.com"}]

    saved = await client.put(url, json={"rows": rows}, headers=as_user("dev-admin"))
    read = await client.get(url, headers=as_user("dev-admin"))

    assert saved.status_code == 200 and saved.json()["rows"][0]["values"] == rows[0]
    stored = await session.scalar(
        sa.select(PluginTriggerState.value).where(
            PluginTriggerState.plugin == PLUGIN,
            PluginTriggerState.key == "mail-sources",
        )
    )
    assert stored == '[{"address": "sc-noreply@google.com"}]'
    body = read.json()
    assert body["rows"] == [
        {"values": rows[0], "checks": [{"name": "label", "ok": True, "detail": ""}]}
    ]
    assert body["needs_sign_in"] is True and body["sign_in"] is False


async def test_the_context_holds_no_transaction_while_the_plugin_runs(
    session, sourced
) -> None:
    """A suggestion scan calls Gmail for most of a minute, so no connection waits."""
    batch = SimpleNamespace(project="p", worker_service_account="worker@p")
    services = SimpleNamespace(settings=SimpleNamespace(gcpbatch=batch))
    context = await sign_in_route.plugin_context(session, services, PLUGIN)  # type: ignore[arg-type]

    assert dict(context.state) == {} and not session.in_transaction()


async def test_a_row_the_plugin_refuses_is_a_422_naming_its_field(
    client, session, users, sourced
) -> None:
    """Nothing is stored when the plugin refuses the list."""
    response = await client.put(
        f"/plugin-events/{PLUGIN}/sources",
        json={"rows": [{"address": "nobody"}]},
        headers=as_user("dev-admin"),
    )

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "field": "address",
        "message": "not an address",
    }
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(PluginTriggerState))
        == 0
    )


async def test_suggestions_come_from_the_plugin(client, users, sourced) -> None:
    """Each suggestion carries the values it would fill in and where it was seen."""
    response = await client.get(
        f"/plugin-events/{PLUGIN}/sources/suggestions", headers=as_user("dev-admin")
    )

    assert response.json() == [
        {
            "values": {"address": "sc-noreply@google.com"},
            "detail": "2026-11-09 · New reasons",
        }
    ]


async def test_only_admins_reach_sources(client, users, sourced) -> None:
    """A member is refused before the plugin is called."""
    response = await client.get(
        f"/plugin-events/{PLUGIN}/sources", headers=as_user("dev-contributor")
    )

    assert response.status_code == 403


async def test_a_plugin_without_sources_is_not_found(
    client, users, tmp_path, monkeypatch
) -> None:  # noqa: ANN001
    """The routes exist only for a plugin whose manifest declares the table."""
    write_triggered_plugin(tmp_path / "plugins")
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(tmp_path / "plugins"))

    response = await client.get(
        f"/plugin-events/{PLUGIN}/sources", headers=as_user("dev-admin")
    )

    assert response.status_code == 404
