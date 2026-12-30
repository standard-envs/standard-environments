"""Stored plugin-pick cards (STA-230): what a card holds and when one is written."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from agent_verdict_support import (
    NOW,
    _credential,
    _native_definitions,
    _params,
    _reads,
    _rebuild_session,
    _statements,
)
from fastapi import BackgroundTasks

from ge_api.routers import agents as agents_router
from ge_api.services import agent_pick_cards as cards_service
from ge_api.services import agent_verdict_rows as rows_service
from ge_api.services import agents as agents_service
from ge_api.services import credentials as credentials_service
from ge_api.services import endpoints as endpoints_service
from ge_api.services.agent_verdict_rows import VerdictRow, rebuild_viewer
from ge_api.services.judge_catalogs import JudgeCatalogProjection
from ge_api.services.model_catalogs import StoredAccountCatalogs
from ge_api.testing import InertOpenRouterGateway
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.identity import Principal, Role
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    FreshnessRequirement,
    ModelCatalog,
)

MIGRATION = run_path(
    str(Path(__file__).parents[1] / "migrations/versions/20261208_agent_pick_cards.py")
)
VERDICT = VerdictRow("trial", "aider", 0, {"state": "available"})


def _sign_in(age: int, label: str, *, owner: str = "viewer") -> Any:
    """One ChatGPT sign-in of *owner*'s, which codex runs on."""
    sign_in = _credential(
        CredentialProvider.OPENAI, CredentialKind.OAUTH_SUBSCRIPTION, age
    )
    sign_in.label, sign_in.user_id = label, owner
    return sign_in


def _roster(monkeypatch, credentials: list[Any]) -> None:
    """Serve *credentials* as the viewer's vault, one stored list per sign-in, and two
    releases, to the real roster through either caller."""

    async def listed(_session, provider, credential, *, version):
        """The sign-in's stored list: one model named after its key."""
        return ModelCatalog(
            provider=provider.credential_provider,
            credential_id=credential.credential_id,
            endpoint=f"{provider.id} 2.0.0",
            freshness=CatalogFreshness.FRESH,
            models=(
                CatalogModel(
                    provider_model_id=f"model-{credential.label}",
                    harbor_model_name=f"openai/model-{credential.label}",
                    display_name=f"Model of {credential.label}",
                ),
            ),
            observed_at=NOW,
            fresh_until=None,
            stale_until=None,
            provider_total=1,
            listed_release="2.0.0",
        )

    async def vault(_session, *, user_id):
        """The rows *user_id* owns."""
        return [held for held in credentials if held.user_id == user_id]

    monkeypatch.setattr(agents_service, "native_agent_definitions", _native_definitions)
    monkeypatch.setattr(agents_router, "native_agent_definitions", _native_definitions)
    monkeypatch.setattr(
        credentials_service, "native_agent_definitions", _native_definitions
    )
    monkeypatch.setattr(agents_service, "user_facing_launch_options", lambda _name: ())
    monkeypatch.setattr(agents_service, "user_listed_catalog", listed)
    monkeypatch.setattr(
        agents_service,
        "live_release_versions",
        AsyncMock(return_value=["2.0.0", "1.0.0"]),
    )
    monkeypatch.setattr(agents_service, "last_synced_at", AsyncMock(return_value=NOW))
    monkeypatch.setattr(agents_service, "list_credentials", vault)
    monkeypatch.setattr(rows_service, "list_credentials", vault)
    for service in (rows_service, endpoints_service):
        monkeypatch.setattr(service, "list_endpoints", AsyncMock(return_value=[]))
    verdicts = AsyncMock(return_value=[VERDICT])
    monkeypatch.setattr(rows_service, "viewer_verdicts", verdicts)
    monkeypatch.setattr(
        rows_service,
        "build_judge_catalogs",
        AsyncMock(return_value=JudgeCatalogProjection({}, {}, frozenset())),
    )
    monkeypatch.setattr(agents_router, "reprobe_after_response", AsyncMock())


def _written(session: Any, kind: type) -> list[dict[str, Any]]:
    """The bound values of each *kind* statement on the cards table."""
    return [
        _params(statement)
        for statement in _statements(session)
        if isinstance(statement, kind) and statement.table.name == "agent_pick_cards"
    ]


def _cards(session: Any) -> dict[str, dict[str, Any]]:
    """Each card the session upserted, by harness."""
    cards = {}
    for values in _written(session, sa.Insert):
        for key, harness in values.items():
            if key.startswith("harness"):
                cards[harness] = values[key.replace("harness", "card", 1)]
    return cards


async def _rest_body(
    reads: Any, harness: str | None, credential_ids: list[UUID]
) -> Any:
    """The body `GET /agents` sends the page for one saved pick, or every harness."""
    page = await agents_router.list_agents(
        Principal(user_id="viewer", role=Role.CONTRIBUTOR),
        _rebuild_session("contributor", None, []),
        SimpleNamespace(
            credential_model_catalogs=reads.model_catalogs, max_page_size=1000
        ),
        reads.catalogs,
        reads.registry,
        SimpleNamespace(
            settings=reads.settings,
            gateway_route_lifecycle=object(),
            litellm_proxy=None,
        ),
        object(),
        BackgroundTasks(),
        agent=harness,
        compact_models=True,
        plugin_picks=True,
        credential=credential_ids,
    )
    return page.model_dump(mode="json", exclude_unset=True)


async def test_a_saved_picks_card_is_the_body_the_page_gets(monkeypatch) -> None:
    """The rebuild stores what `GET /agents` answers for each pick: its releases, the
    models of the key it names (not the one the roster prefers), a plugin's reason."""
    preferred, picked = _sign_in(1, "preferred"), _sign_in(2, "picked")
    preferred.is_default = True
    _roster(monkeypatch, [preferred, picked])
    reads, version = _reads(), uuid4()
    session = _rebuild_session(
        "contributor",
        version,
        [],
        picks=[("codex", picked.credential_id), ("langgraph", None), (None, None)],
    )

    assert await rebuild_viewer(session, reads, "viewer", version, now=NOW) is True

    codex = await _rest_body(reads, "codex", [picked.credential_id])
    langgraph = await _rest_body(reads, "langgraph", [])
    assert "model-picked" in str(codex["items"][0]["credential_choices"])
    assert codex["items"][0]["harness_versions"]["newest_version"] == "2.0.0"
    assert "langgraph runs plugins on an API key" in langgraph["items"][0]["reason"]
    cards = _cards(session)
    assert cards["codex"].pop("workflow")["credential_ids"] == sorted(
        [str(preferred.credential_id), str(picked.credential_id)]
    )
    assert cards == {
        harness: {
            "row": body["items"][0],
            "shared_models": body.get("shared_models", {}),
            "credential_ids": keys,
        }
        for harness, body, keys in (
            ("codex", codex, [str(picked.credential_id)]),
            ("langgraph", langgraph, []),
        )
    }


async def test_workflow_card_lists_unsaved_offers_without_changing_the_plugin_pick(
    monkeypatch,
) -> None:
    """Both runnable accounts reach workflows, even without their own plugin pick."""
    saved = _sign_in(1, "saved")
    unsaved = _sign_in(2, "unsaved")
    expired = _credential(CredentialProvider.OPENAI, CredentialKind.API_KEY, 3)
    expired.label = "expired"
    expired.expires_at = datetime(2000, 1, 1, tzinfo=NOW.tzinfo)
    foreign = _sign_in(4, "foreign", owner="other")
    _roster(monkeypatch, [saved, unsaved, expired, foreign])
    version = uuid4()
    session = _rebuild_session(
        "admin",
        version,
        [],
        picks=[("codex", saved.credential_id), ("codex", foreign.credential_id)],
    )

    assert await rebuild_viewer(session, _reads(), "viewer", version, now=NOW)

    codex = _cards(session)["codex"]
    assert codex["credential_ids"] == [str(saved.credential_id)]
    workflow = codex.get("workflow")
    assert workflow is not None
    assert set(workflow["credential_ids"]) == {
        str(saved.credential_id),
        str(unsaved.credential_id),
    }
    assert "model-unsaved" in str(workflow)
    assert "model-unsaved" not in str(codex["row"]) + str(codex["shared_models"])
    assert "model-expired" not in str(workflow)
    assert "model-foreign" not in str(workflow)


async def test_workflow_card_keeps_native_sign_ins_and_excludes_key_catalogs(
    monkeypatch,
) -> None:
    """Gateway and proxy offers leave their model objects on the detail path."""
    native = _sign_in(1, "native")
    gateway = _credential(CredentialProvider.OPENROUTER, CredentialKind.API_KEY, 2)
    proxy = _credential(CredentialProvider.OPENAI, CredentialKind.API_PROXY, 3)
    proxy.proxy_url = "https://proxy.example.net"
    proxy.proxy_models = ["gpt-5-fixture-proxy"]
    proxy.proxy_listed_at = NOW
    _roster(monkeypatch, [native, gateway, proxy])
    monkeypatch.setattr(
        agents_service,
        "own_key_catalogs",
        AsyncMock(
            side_effect=lambda _session, _catalogs, credentials, _ids: [
                (gateway, _own_list(gateway, 1))
                for key in credentials
                if key is gateway
            ]
        ),
    )
    definitions = tuple(
        replace(row, credential_kinds=(*row.credential_kinds, CredentialKind.API_PROXY))
        if row.name == "codex"
        else row
        for row in _native_definitions()
    )
    monkeypatch.setattr(agents_service, "native_agent_definitions", lambda: definitions)
    monkeypatch.setattr(
        credentials_service, "native_agent_definitions", lambda: definitions
    )
    version = uuid4()
    session = _rebuild_session("contributor", version, [])

    assert await rebuild_viewer(session, _reads(), "viewer", version, now=NOW)

    cards = _cards(session)
    assert set(cards) == {"codex"}
    workflow = cards["codex"]["workflow"]
    assert workflow["credential_ids"] == [str(native.credential_id)]
    assert "model-native" in str(workflow)
    assert str(gateway.credential_id) not in str(workflow)
    assert str(proxy.credential_id) not in str(workflow)


def _own_list(
    key: Any, count: int, *, freshness: CatalogFreshness = CatalogFreshness.FRESH
) -> ModelCatalog:
    """*key*'s stored own-key list of *count* models, ids as its provider names them."""
    prefix = "acme/" if key.provider is CredentialProvider.OPENROUTER else ""
    harbor = f"{key.provider.value}/{prefix}"
    return ModelCatalog(
        provider=key.provider,
        credential_id=key.credential_id,
        endpoint="stored",
        freshness=freshness,
        models=tuple(
            CatalogModel(
                provider_model_id=f"{prefix}model-{i}",
                harbor_model_name=f"{harbor}model-{i}",
                display_name=f"Model {i}",
            )
            for i in range(count)
        ),
        observed_at=NOW,
        fresh_until=None,
        stale_until=None,
        provider_total=count,
    )


def _route(body: dict[str, Any], key: Any) -> dict[str, Any]:
    """The langgraph row's route through *key*."""
    (route,) = [
        route
        for route in body["model_routes"]
        if route["credential_id"] == str(key.credential_id)
    ]
    return route["catalog"]


async def test_a_card_keeps_the_picked_keys_whole_list_under_its_choice_ids(
    monkeypatch,
) -> None:
    """The key a pick names carries its models on the card, as the page names them; the
    REST read naming it gets the same row less that list; other keys keep choices."""
    picked = _credential(CredentialProvider.ANTHROPIC, CredentialKind.API_KEY, 1)
    default = _credential(CredentialProvider.OPENAI, CredentialKind.API_KEY, 2)
    default.is_default = True
    _roster(monkeypatch, [picked, default])
    listed = AsyncMock(
        return_value=[(picked, _own_list(picked, 3)), (default, _own_list(default, 3))]
    )
    monkeypatch.setattr(agents_service, "own_key_catalogs", listed)
    reads, version = _reads(), uuid4()
    session = _rebuild_session(
        "contributor", version, [], picks=[("langgraph", picked.credential_id)]
    )

    await rebuild_viewer(session, reads, "viewer", version, now=NOW)

    card = _cards(session)["langgraph"]
    assert card["credential_ids"] == [str(picked.credential_id)]
    stored = _route(card["row"], picked)
    assert [model["provider_model_id"] for model in stored["models"]] == stored[
        "choices"
    ]
    assert stored["choices"] == [
        "anthropic/model-0",
        "anthropic/model-1",
        "anthropic/model-2",
    ]
    assert "models" not in _route(card["row"], default)
    without = deepcopy(card["row"])
    del _route(without, picked)["models"]
    named = await _rest_body(reads, "langgraph", [picked.credential_id])
    assert named["items"][0] == without
    unnamed = (await _rest_body(reads, "langgraph", []))["items"][0]
    assert "models" not in _route(unnamed, picked)
    assert _route(unnamed, picked)["choices"] == stored["choices"]


async def test_a_rest_read_of_every_harness_keeps_a_named_keys_routes_choices_only(
    monkeypatch,
) -> None:
    """`GET /agents` naming a key lists its choices on each harness it routes, never
    its models inline or shared: only a stored card holds the list (STA-872)."""
    picked = _credential(CredentialProvider.ANTHROPIC, CredentialKind.API_KEY, 1)
    _roster(monkeypatch, [picked])
    listed = AsyncMock(return_value=[(picked, _own_list(picked, 3))])
    monkeypatch.setattr(agents_service, "own_key_catalogs", listed)

    every = await _rest_body(_reads(), None, [picked.credential_id])

    routed = [
        route["catalog"]
        for item in every["items"]
        for route in item.get("model_routes", [])
        if route.get("credential_id") == str(picked.credential_id)
    ]
    assert len(routed) > 1
    assert {tuple(catalog["choices"]) for catalog in routed} == {
        ("anthropic/model-0", "anthropic/model-1", "anthropic/model-2")
    }
    assert not [
        catalog for catalog in routed if {"models", "models_ref"} & set(catalog)
    ]
    assert "anthropic/model-0" not in str(every.get("shared_models", {}))


@pytest.mark.parametrize(
    ("provider", "count", "freshness", "deadline"),
    [
        (CredentialProvider.OPENROUTER, 201, CatalogFreshness.FRESH, None),
        (CredentialProvider.ANTHROPIC, 3, CatalogFreshness.STALE, None),
        (
            CredentialProvider.ANTHROPIC,
            3,
            CatalogFreshness.FRESH,
            NOW + timedelta(hours=1),
        ),
    ],
)
async def test_a_page_or_a_stale_list_keeps_its_route_choices_only(
    monkeypatch,
    provider: CredentialProvider,
    count: int,
    freshness: CatalogFreshness,
    deadline: datetime | None,
) -> None:
    """A searchable list past its page, one not fresh, or a live one that ages is not
    a whole list a card keeps: the page still reads the key's listing."""
    picked = _credential(provider, CredentialKind.API_KEY, 1)
    _roster(monkeypatch, [picked])
    own = replace(_own_list(picked, count, freshness=freshness), fresh_until=deadline)
    listed = AsyncMock(return_value=[(picked, own)])
    monkeypatch.setattr(agents_service, "own_key_catalogs", listed)
    version = uuid4()
    session = _rebuild_session(
        "contributor", version, [], picks=[("langgraph", picked.credential_id)]
    )

    await rebuild_viewer(session, _reads(), "viewer", version, now=NOW)

    route = _route(_cards(session)["langgraph"]["row"], picked)
    assert "models" not in route
    assert route["truncated"] is (count > 200)


def _marker_update(session: Any) -> dict[str, Any]:
    """What the rebuild set on the viewer's marker."""
    (update,) = [s for s in _statements(session) if isinstance(s, sa.Update)]
    return {key: value for key, value in _params(update).items() if key != "user_id_1"}


def _written_tables(session: Any) -> set[str]:
    """The tables the session wrote."""
    return {s.table.name for s in _statements(session) if s.is_dml}


async def test_a_cards_only_mark_leaves_the_verdicts_alone(monkeypatch) -> None:
    """A saved pick rebuilds the card and clears its own mark: the published marker,
    the deadline and the verdict rows stay as they are, and none is rebuilt."""
    key = _sign_in(1, "picked")
    _roster(monkeypatch, [key])
    cards_version = uuid4()
    session = _rebuild_session(
        "contributor",
        None,
        [],
        held_cards=cards_version,
        picks=[("codex", key.credential_id)],
    )

    assert await rebuild_viewer(
        session, _reads(), "viewer", None, now=NOW, cards_version=cards_version
    )

    assert _cards(session).keys() == {"codex"}
    assert _marker_update(session) == {"cards_version": None}
    assert _written_tables(session) == {"agent_pick_cards", "agent_verdict_viewers"}
    rows_service.viewer_verdicts.assert_not_awaited()


async def test_a_card_mark_during_a_rebuild_outlives_it(monkeypatch) -> None:
    """The card mark waits for the next pass, and the built cards replace the stored
    ones: those may name a key whose revoke is what this rebuild clears."""
    key = _sign_in(1, "picked")
    _roster(monkeypatch, [key])
    version = uuid4()
    session = _rebuild_session(
        "contributor",
        version,
        [],
        held_cards=uuid4(),
        picks=[("codex", key.credential_id)],
        cards=[
            (harness, {"credential_ids": ["revoked"]})
            for harness in ("codex", "grok-build")
        ],
    )

    assert await rebuild_viewer(session, _reads(), "viewer", version, now=NOW)

    assert _marker_update(session) == {"dirty_version": None, "next_at": None}
    built = {
        harness: card["credential_ids"] for harness, card in _cards(session).items()
    }
    assert built == {"codex": [str(key.credential_id)]}
    assert _written(session, sa.Delete) == [
        {"user_id_1": "viewer", "harness_1": ["grok-build"]}
    ]


@pytest.mark.parametrize("landed", ["cards", "verdicts"])
async def test_a_mark_during_a_cards_only_rebuild_writes_nothing(
    monkeypatch, landed: str
) -> None:
    """Either mark may be for a key this build still held, so the next pass writes."""
    key = _sign_in(1, "picked")
    _roster(monkeypatch, [key])
    cards_version = uuid4()
    session = _rebuild_session(
        "contributor",
        uuid4() if landed == "verdicts" else None,
        [],
        held_cards=uuid4() if landed == "cards" else cards_version,
        picks=[("codex", key.credential_id)],
    )

    wrote = await rebuild_viewer(
        session, _reads(), "viewer", None, now=NOW, cards_version=cards_version
    )

    assert wrote is False
    assert _written_tables(session) == set()
    session.rollback.assert_awaited_once()
    session.commit.assert_not_awaited()


async def test_only_a_changed_card_is_written_and_an_unpicked_one_goes(
    monkeypatch,
) -> None:
    """A rebuild leaves an unchanged card alone and deletes one no pick opens."""
    key = _sign_in(1, "picked")
    _roster(monkeypatch, [key])
    version = uuid4()
    picks = [("codex", key.credential_id)]
    first = _rebuild_session("contributor", version, [], picks=picks)
    await rebuild_viewer(first, _reads(), "viewer", version, now=NOW)
    stored = [*_cards(first).items(), ("claude-code", {"row": {}})]
    again = _rebuild_session("contributor", version, [], picks=picks, cards=stored)

    await rebuild_viewer(again, _reads(), "viewer", version, now=NOW)

    assert stored[0][0] == "codex" and _cards(again) == {}
    (deleted,) = _written(again, sa.Delete)
    assert deleted["harness_1"] == ["claude-code"]


async def test_a_shared_pick_of_anothers_key_shows_none_of_it(monkeypatch) -> None:
    """Two admins open one shared pick: each card holds its own viewer's keys."""
    own, others = _sign_in(1, "own"), _sign_in(2, "others", owner="another admin")
    _roster(monkeypatch, [own, others])
    version = uuid4()
    session = _rebuild_session(
        "admin", version, [], picks=[("codex", others.credential_id)]
    )

    await rebuild_viewer(session, _reads(), "viewer", version, now=NOW)

    card = _cards(session)["codex"]
    assert card["credential_ids"] == []
    assert "model-own" in str(card) and "others" not in str(card)
    assert str(others.credential_id) not in str(card)


@pytest.mark.parametrize(
    ("role", "shared"), [("contributor", False), ("dev", True), ("admin", True)]
)
async def test_who_reads_the_shared_picks(monkeypatch, role: str, shared: bool) -> None:
    """Only an admin or dev opens a shared pick's card, so only theirs is built."""
    _roster(monkeypatch, [])
    version = uuid4()
    session = _rebuild_session(role, version, [])

    await rebuild_viewer(session, _reads(), "viewer", version, now=NOW)

    (picks,) = [sql for sql in session.ran if "FROM user_plugin_picks" in sql]
    assert ("FROM plugin_settings" in picks) is shared
    assert ("FROM plugin_role_settings" in picks) is shared


async def test_an_openrouter_key_leaves_its_viewer_their_cards(monkeypatch) -> None:
    """Its list is read from storage, so a build never sends OpenRouter the key."""
    key = _credential(CredentialProvider.OPENROUTER, CredentialKind.API_KEY, 1)
    sign_in = _sign_in(2, "picked")
    _roster(monkeypatch, [sign_in, key])
    stored = AsyncMock(return_value=None)
    monkeypatch.setattr(StoredAccountCatalogs, "read", stored)
    asked = AsyncMock(
        return_value=await InertOpenRouterGateway().list_models(
            None, FreshnessRequirement.DISPLAY_ALLOW_STALE
        )
    )
    monkeypatch.setattr(InertOpenRouterGateway, "list_models", asked)
    version = uuid4()
    session = _rebuild_session("contributor", version, [], picks=[("codex", None)])

    await rebuild_viewer(session, _reads(), "viewer", version, now=NOW)

    cards = _cards(session)
    assert cards.keys() == {"codex"}
    assert cards["codex"]["workflow"]["credential_ids"] == [str(sign_in.credential_id)]
    stored.assert_awaited()
    assert all(call.args[0] is None for call in asked.await_args_list)


async def test_a_build_of_an_unlisted_sign_in_asks_for_no_listing(monkeypatch) -> None:
    """A queued listing would mark the viewer whose rebuild queued it, forever."""
    key = _sign_in(1, "picked")
    read = agents_service.user_listed_catalog
    _roster(monkeypatch, [key])
    monkeypatch.setattr(agents_service, "user_listed_catalog", read)
    version = uuid4()
    session = _rebuild_session(
        "contributor", version, [], picks=[("codex", key.credential_id)]
    )
    session.scalars = AsyncMock(return_value=iter(()))

    await rebuild_viewer(session, _reads(), "viewer", version, now=NOW)

    assert _written_tables(session) == {
        "agent_pick_cards",
        "agent_verdicts",
        "agent_verdict_viewers",
    }
    assert "codex" in _cards(session)
    for write in (session.add, session.add_all, session.merge, session.flush):
        write.assert_not_called()


def _marks() -> dict[str, str]:
    """Each migration function that marks viewers, on one line."""
    return {
        name: " ".join(sql.split())
        for name, sql in MIGRATION["FUNCTIONS"].items()
        if "agent_verdict_viewers" in sql
    }


def test_a_card_mark_updates_only_its_own_column() -> None:
    """An inserted marker with no `dirty_version` reads as a built, empty roster, and
    a set one empties an open picker: a card mark does neither."""
    assert len(_marks()) == 3
    for sql in _marks().values():
        assert "INSERT" not in sql
        assert sql.count("UPDATE agent_verdict_viewers SET ") == 1
        assert "UPDATE agent_verdict_viewers SET cards_version = gen_random" in sql
        assert "pg_notify('ge_worker_queues', 'queue:agent-verdicts')" in sql


def test_every_card_mark_locks_markers_in_one_order() -> None:
    """As the deployment-wide mark does, so no two marks deadlock: a listing sweep's
    one transaction writes several accounts' lists, and marks them once."""
    owners = _marks().pop("agent_card_owners_changed()")
    assert "= ANY (owners::text[]) ORDER BY user_id FOR UPDATE )" in owners
    assert owners.index("IF owners IS NULL") < owners.index("UPDATE agent_verdict")
    for name in ("agent_card_shared_changed()", "agent_card_release_changed()"):
        lock, mark = _marks()[name].split("UPDATE agent_verdict_viewers", 1)
        assert "FROM agent_verdict_viewers ORDER BY user_id FOR UPDATE; " in lock
        assert "user_plugin_picks" not in lock and "users" not in lock


def test_every_pick_and_list_a_card_reads_marks_it() -> None:
    """Each saved pick, stored list and release marks at commit, on a new or deleted
    row and on a change to what a card reads; a sweep's lease on a listing does not."""
    at_commit = {
        (table, " ".join(sql.split()))
        for _, table, sql in MIGRATION["_triggers"]()
        if "CONSTRAINT TRIGGER" in sql
    }
    picks = "ROW(OLD.agent, OLD.credential_id) IS DISTINCT FROM ROW(NEW.agent, "
    changes = {
        "user_plugin_picks": picks,
        "plugin_settings": picks,
        "plugin_role_settings": picks,
        "user_cli_models": "ROW(OLD.versions, agent_card_requests(OLD.requested))",
        "harness_releases": "ROW(OLD.published_at, OLD.withdrawn_at)",
    }

    assert len(at_commit) == 10
    for table, change in changes.items():
        (created, updated) = sorted(sql for name, sql in at_commit if name == table)
        assert f"AFTER INSERT OR DELETE ON {table} DEFERRABLE INITIALLY" in created
        assert f"AFTER UPDATE ON {table} DEFERRABLE INITIALLY DEFERRED" in updated
        assert change in updated
    leased = MIGRATION["FUNCTIONS"]["agent_card_requests(jsonb)"]
    assert "- ARRAY['claimed_until', 'attempts', 'last_failure']" in leased


async def test_a_card_that_fails_to_build_holds_back_nothing_else(monkeypatch) -> None:
    """The verdicts and the other card are written and the marks cleared; the failed
    card's stored row goes, so its page reads `GET /agents`."""
    key = _sign_in(1, "picked")
    _roster(monkeypatch, [key])
    built = cards_service.viewer_roster

    async def roster(*args: Any, only: str, **kwargs: Any) -> Any:
        """Codex's stored list no longer reads."""
        if only == "codex":
            raise KeyError("listed_at")
        return await built(*args, only=only, **kwargs)

    monkeypatch.setattr(cards_service, "viewer_roster", roster)
    version = uuid4()
    session = _rebuild_session(
        "contributor",
        version,
        [],
        picks=[("codex", key.credential_id), ("langgraph", None)],
        cards=[("codex", {"row": {}})],
    )

    assert await rebuild_viewer(session, _reads(), "viewer", version, now=NOW)

    assert _cards(session).keys() == {"langgraph"}
    (deleted,) = _written(session, sa.Delete)
    assert deleted["harness_1"] == ["codex"]
    assert _marker_update(session) == {
        "dirty_version": None,
        "next_at": None,
        "cards_version": None,
    }
    assert "agent_verdicts" in _written_tables(session)


async def test_a_database_error_in_a_card_build_leaves_both_marks(monkeypatch) -> None:
    """The transaction is spent, so nothing is written and the pass tries again."""
    _roster(monkeypatch, [])
    lost = AsyncMock(side_effect=sa.exc.OperationalError("SELECT", {}, OSError()))
    monkeypatch.setattr(cards_service, "viewer_roster", lost)
    version = uuid4()
    session = _rebuild_session("contributor", version, [], picks=[("codex", None)])

    with pytest.raises(sa.exc.OperationalError):
        await rebuild_viewer(session, _reads(), "viewer", version, now=NOW)

    assert _written_tables(session) == set()
    session.commit.assert_not_awaited()
