"""The deployment catalog is one stored, change-only display snapshot."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.services import agent_catalog
from ge_core.agent_catalog import load_agent_catalog


@pytest.fixture
def stored_catalog():
    """Model the row written by deployment, with real packaged catalog entries."""
    item = next(
        item for item in load_agent_catalog().items if item.id == "pathology-json-agent"
    )
    return {
        "schema_version": 1,
        "items": [
            {
                **item.model_dump(mode="json"),
                "original_unavailable": "Original source is external",
                "adapter_unavailable": (
                    "No Harbor adapter is available for this harness yet"
                ),
            }
        ],
    }


@pytest.mark.anyio
async def test_read_uses_the_deployment_row_without_discovery(
    monkeypatch, stored_catalog
):
    """Every read uses the same stored row, not installed process state."""

    def unexpected():
        """Never discover a catalog during a read."""
        pytest.fail("request-time discovery")

    monkeypatch.setattr(agent_catalog, "list_agent_catalog", unexpected)
    session = AsyncMock()
    session.scalar.return_value = stored_catalog
    result = await agent_catalog.require_harness_catalog(session)
    assert result.model_dump(mode="json") == stored_catalog
    statement = session.scalar.await_args.args[0].compile(dialect=postgresql.dialect())
    assert "FROM harness_catalog" in str(statement)
    assert "WHERE harness_catalog.id =" in str(statement)
    assert "deployment" in statement.params.values()
    session.scalar.return_value = None
    with pytest.raises(agent_catalog.HarnessCatalogUnavailable):
        await agent_catalog.require_harness_catalog(session)


@pytest.mark.anyio
async def test_publish_only_changed_digest_and_notify(monkeypatch):
    """Reordered entries produce the same guarded write, with no notice."""
    from ge_api.services import harness_sources
    from ge_core.agent_catalog import AgentCatalog

    entries = {
        item.id: item
        for item in load_agent_catalog().items
        if item.id in {"pathology-json-agent", "digital-hospital-role-agent"}
    }
    ordered = list(entries.values())
    monkeypatch.setattr(agent_catalog, "load_native_agent_definitions", lambda: ())
    monkeypatch.setattr(
        agent_catalog, "load_agent_catalog", lambda: AgentCatalog(items=ordered)
    )
    sessions = MagicMock()
    session = AsyncMock()
    sessions.return_value.__aenter__.return_value = session
    session.begin = MagicMock()
    session.begin.return_value.__aenter__ = AsyncMock()
    session.begin.return_value.__aexit__ = AsyncMock()
    session.scalar.side_effect = ["deployment", None, "deployment"]

    assert await agent_catalog.publish_harness_catalog(sessions) is True
    assert session.execute.await_count == 1
    assert "pg_notify('site_counts', '')" in str(session.execute.await_args.args[0])
    first = session.scalar.await_args.args[0].compile(dialect=postgresql.dialect())
    assert "ON CONFLICT (id) DO UPDATE" in str(first)
    assert "WHERE harness_catalog.digest IS DISTINCT FROM excluded.digest" in str(first)
    assert "RETURNING harness_catalog.id" in str(first)
    payload = first.params["catalog"]
    assert [item["id"] for item in payload["items"]] == sorted(entries)
    for item in payload["items"]:
        assert item["original_unavailable"].startswith("In-app source browsing")
        assert (
            item["adapter_unavailable"]
            == "No Harbor adapter is available for this harness yet"
        )

    ordered.reverse()
    assert await agent_catalog.publish_harness_catalog(sessions) is False
    second = session.scalar.await_args.args[0].compile(dialect=postgresql.dialect())
    assert second.params["digest"] == first.params["digest"]
    assert second.params["catalog"] == payload
    assert session.execute.await_count == 1

    ordered[0] = ordered[0].model_copy(
        update={"description": "A changed deployment source"}
    )
    assert await agent_catalog.publish_harness_catalog(sessions) is True
    third = session.scalar.await_args.args[0].compile(dialect=postgresql.dialect())
    assert third.params["digest"] != first.params["digest"]
    assert session.execute.await_count == 2

    original = harness_sources.item_location

    def broken(item, view):
        """Import failure is not a permanent source absence."""
        if item.id == "pathology-json-agent":
            raise ImportError("optional Harbor module missing")
        return original(item, view)

    monkeypatch.setattr(harness_sources, "item_location", broken)
    with pytest.raises(ImportError):
        await agent_catalog.publish_harness_catalog(sessions)
    assert session.scalar.await_count == 3


@pytest.mark.anyio
async def test_landing_count_comes_from_catalog_and_only_updates_when_changed():
    """A missing/unchanged row updates no site count; a changed row returns true."""
    from ge_api.services.site_counts import _record_harness_count

    session = AsyncMock()
    session.scalar.side_effect = [True, None]
    assert await _record_harness_count(session) is True
    statement = session.scalar.await_args.args[0].compile(dialect=postgresql.dialect())
    sql = str(statement)
    assert "UPDATE site_counts" in sql
    assert "jsonb_array_length" in sql
    assert "FROM harness_catalog" in sql
    assert "harness_catalog.id =" in sql
    assert "site_counts.harnesses IS DISTINCT FROM" in sql
    assert "RETURNING site_counts.id" in sql
    assert "deployment" in statement.params.values()
    assert await _record_harness_count(session) is False


@pytest.mark.anyio
async def test_degraded_discovery_never_opens_a_catalog_write(monkeypatch):
    """A fallback native roster cannot replace the last complete deployment row."""
    from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition

    definition = NativeAgentDefinition(
        name="claude-code",
        credential_provider=None,
        credential_kinds=(),
        model_catalog_state=ModelCatalogState.UNKNOWN,
        discovery_fallback=True,
    )
    monkeypatch.setattr(
        agent_catalog, "load_native_agent_definitions", lambda: (definition,)
    )
    sessions = MagicMock()
    with pytest.raises(agent_catalog.HarnessCatalogDiscoveryUnavailable):
        await agent_catalog.publish_harness_catalog(sessions)
    sessions.assert_not_called()
