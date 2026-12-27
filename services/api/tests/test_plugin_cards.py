"""Plugin cards are stored for Zero at start, and saved picks keep their route."""

from __future__ import annotations

from pathlib import Path
from runpy import run_path
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.analysis_targets import PluginLaunch
from ge_api.db.tables import (
    PluginRoleSettings,
    PluginSettings,
    UserCredential,
    UserPluginPick,
)
from ge_api.routers import settings as settings_router
from ge_api.schemas import PluginPickWrite
from ge_api.services import harbor_checks, plugin_cards, plugin_runs
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.run_plugins import DEFAULT_ROLE, load_plugins, plugins_root

_SHIPPED = {found.name: found for found in load_plugins(plugins_root())}


# Review finding (these lambdas lack docstrings), shown invalid: a Python lambda cannot
# hold one, and the repo's tests use them throughout.
def _sessions(
    settings: list[Any] | None = None,
    picks: dict[type, list[tuple[Any, Any]]] | None = None,
) -> tuple[MagicMock, MagicMock]:
    """A sessionmaker whose one session answers the publish's reads and keeps writes."""
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.execute = AsyncMock(
        side_effect=lambda statement: _rows(statement, picks or {})
    )
    session.scalars = AsyncMock(return_value=list(settings or []))
    session.get = AsyncMock(return_value=None)
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=transaction)
    transaction.__aexit__ = AsyncMock(return_value=False)
    session.begin.return_value = transaction
    return MagicMock(return_value=session), session


def _rows(statement: Any, picks: dict[type, list[tuple[Any, Any]]]) -> list[Any]:
    """The pick-and-credential pairs a select of one pick table reads."""
    described = getattr(statement, "column_descriptions", None)
    return list(picks.get(described[0]["entity"], [])) if described else []


def _written(session: MagicMock) -> dict[str, dict[str, Any]]:
    """The card rows the publish inserted, by plugin name."""
    rows: dict[str, dict[str, Any]] = {}
    for call in session.execute.await_args_list:
        statement = call.args[0]
        if getattr(getattr(statement, "table", None), "name", "") != "plugin_cards":
            continue
        params = statement.compile(dialect=postgresql.dialect()).params
        rows[params["plugin"]] = params
    return rows


@pytest.mark.anyio
async def test_start_writes_a_card_for_a_shipped_plugin_nobody_saved() -> None:
    """Manifest facts are published before a plugin has any settings row."""
    sessions, session = _sessions()

    await plugin_cards.publish_plugin_cards(sessions)

    written = _written(session)
    assert set(written) == set(_SHIPPED) | {"harbor-checks"}
    found = _SHIPPED["task-qa"]
    row = written["task-qa"]
    assert row["card"]["title"] == found.manifest.title
    assert row["card"]["version"] == found.version
    assert row["card"]["description"] == found.manifest.description
    assert row["card"]["targets"] == list(found.targets)
    assert row["card"]["clis"]
    assert "agent" not in row["card"] and "credential_id" not in row["card"]
    assert row["launch"] == (
        PluginLaunch.ADMINS
        if found.manifest.conversational or found.manifest.external
        else PluginLaunch.EVERYONE
    )
    harbor = written["harbor-checks"]
    assert harbor["launch"] == PluginLaunch.EVERYONE
    assert "claude-code" in harbor["card"]["clis"]


@pytest.mark.anyio
async def test_the_stored_card_names_every_manifest_fact_rest_answers() -> None:
    """The row holds the REST card's fields, the switch and the pick apart."""
    sessions, session = _sessions()
    found = _SHIPPED["code-review"]

    await plugin_cards.publish_plugin_cards(sessions)

    stored = dict(_written(session)[found.name]["card"])
    rest = settings_router._plugin_read(
        found, None, None, roles=settings_router._role_reads(found, {}, {})
    ).model_dump(mode="json")
    pick = set(PluginPickWrite.model_fields) | {
        "gateway",
        "updated_at",
        "launch",
        "service_credential_picks",
    }
    assert set(stored) == set(rest) - pick
    assert stored.pop("roles") == [
        {"role": role["role"], "clis": role["clis"]} for role in rest["roles"]
    ]
    assert stored == {name: rest[name] for name in stored}


@pytest.mark.anyio
async def test_only_open_code_reviews_card_offers_opencode_and_pi() -> None:
    """Its runner installs both CLIs; no other card's runs could start either."""
    sessions, session = _sessions()

    await plugin_cards.publish_plugin_cards(sessions)

    written = _written(session)
    (reviewer,) = written["open-code-review"]["card"]["roles"]
    assert reviewer["clis"] == [
        "codex",
        "claude-code",
        "antigravity-cli",
        "opencode",
        "pi",
    ]
    offering = {
        name
        for name, row in written.items()
        for picks in [row["card"], *row["card"].get("roles", [])]
        if {"opencode", "pi"} & set(picks["clis"])
        and not (name in _SHIPPED and _SHIPPED[name].manifest.external)
    }
    assert offering == set()
    (own_review,) = written["code-review"]["card"]["roles"]
    assert not {"opencode", "pi"} & set(own_review["clis"])


@pytest.mark.anyio
async def test_start_publishes_the_saved_switch_over_the_default() -> None:
    """A saved switch stays on the card through a restart."""
    sessions, session = _sessions(
        settings=[PluginSettings(plugin="code-review", launch=PluginLaunch.OFF)]
    )

    await plugin_cards.publish_plugin_cards(sessions)

    assert _written(session)["code-review"]["launch"] == PluginLaunch.OFF


@pytest.mark.anyio
async def test_start_holds_switch_saves_out_while_it_copies_them() -> None:
    """The switch table is locked before it is read, so no save falls in between."""
    sessions, session = _sessions()
    order: list[str] = []
    session.execute.side_effect = lambda statement: order.append(str(statement)) or []
    session.scalars.side_effect = lambda statement: order.append(str(statement)) or []

    await plugin_cards.publish_plugin_cards(sessions)

    assert order[0] == "LOCK TABLE plugin_settings IN EXCLUSIVE MODE"


@pytest.mark.anyio
async def test_an_older_release_does_not_overwrite_a_newer_card() -> None:
    """The card upsert applies only to a stored version at or below its own."""
    sessions, session = _sessions()

    await plugin_cards.publish_plugin_cards(sessions)

    written = _written(session)
    shipped = _SHIPPED["run-analysis"].version.split(".")
    assert written["run-analysis"]["version_order"] == [*map(int, shipped), 1]
    statement = next(
        call.args[0]
        for call in session.execute.await_args_list
        if getattr(getattr(call.args[0], "table", None), "name", "") == "plugin_cards"
    )
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "excluded.version_order >= plugin_cards.version_order" in sql


def test_version_order_compares_releases_by_number() -> None:
    """0.21.0 is newer than 0.6.0, which a text comparison would get wrong."""
    assert plugin_cards.version_order("0.21.0") > plugin_cards.version_order("0.6.0")


def test_a_stable_release_outranks_its_pre_releases() -> None:
    """An rc card must not hold off the release it leads to."""
    order = plugin_cards.version_order
    releases = ["0.21.0", "0.22.0-rc.1", "0.22.0-rc.2", "0.22.0"]
    assert sorted(reversed(releases), key=order) == releases
    assert order("0.22.0+build.7") == order("0.22.0")


def test_pre_releases_order_as_semver_orders_them() -> None:
    """semver.org's own precedence example, so a late alpha cannot outrank a beta."""
    labels = ["alpha", "alpha.1", "alpha.beta", "beta", "beta.2", "beta.11", "rc.1"]
    releases = [*(f"1.0.0-{label}" for label in labels), "1.0.0"]
    assert sorted(reversed(releases), key=plugin_cards.version_order) == releases
    order = plugin_cards.version_order
    assert order("0.22.0-alpha.10") < order("0.22.0-beta.1")


def test_card_facts_carry_what_each_manifest_declares() -> None:
    """Literal values: REST shares the helper, so parity cannot catch a wrong one."""
    triage = plugin_cards.card_facts(_SHIPPED["alert-triage"])
    assert triage["sign_ins"] == [
        {"name": "gmail", "title": "Sign in to Gmail"},
        {"name": "github", "title": "Sign in to GitHub"},
    ]
    sources = triage["sources"]
    assert (sources["title"], sources["key"]) == ("Mail sources", "address")
    names = [field["name"] for field in sources["fields"]]
    assert names[:3] == ["address", "label", "source"]
    review = plugin_cards.card_facts(_SHIPPED["code-review"])
    assert (review["external"], review["conversational"]) == (True, False)
    assert review["launch_levels"] == ["admins", "off"]
    chat = plugin_cards.card_facts(_SHIPPED["task-qa"])
    assert (chat["external"], chat["conversational"]) == (False, True)
    assert (chat["sources"], chat["sign_ins"]) == (None, [])
    assert chat["launch_levels"] == ["everyone", "admins", "off"]


# Review finding (also pin the table and column DDL), shown invalid: `alembic check`
# compared them with the models, and an applied migration never changes.
def _migration_sql(monkeypatch: pytest.MonkeyPatch, action: str) -> str:
    """The SQL one direction of the card migration runs, with no database."""
    versions = Path(__file__).parents[1] / "migrations/versions"
    operation = run_path(str(versions / "20261203_plugin_cards_zero.py"))[action]
    operations = MagicMock()
    monkeypatch.setitem(operation.__globals__, "op", operations)
    operation()
    return " ".join(
        " ".join(str(call.args[0]).split())
        for call in operations.execute.call_args_list
    )


def test_the_migration_arms_and_drops_the_switch_and_key_triggers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A switch save reaches its card; a deleted key clears each pick's route."""
    up = _migration_sql(monkeypatch, "upgrade")
    down = _migration_sql(monkeypatch, "downgrade")

    assert (
        "AFTER INSERT OR UPDATE OF launch ON plugin_settings FOR EACH ROW"
        " EXECUTE FUNCTION plugin_card_follows_switch()"
    ) in up
    assert "SET launch = NEW.launch WHERE plugin = NEW.plugin" in up
    assert "NEW.via_gateway := false;" in up
    assert "DROP TRIGGER plugin_card_follows_switch ON plugin_settings" in down
    for table in ("plugin_settings", "plugin_role_settings", "user_plugin_picks"):
        assert (
            f"BEFORE UPDATE OF credential_id ON {table} FOR EACH ROW"
            " WHEN (NEW.credential_id IS NULL)"
            " EXECUTE FUNCTION plugin_pick_lost_key()"
        ) in up
        assert f"DROP TRIGGER plugin_pick_lost_key ON {table}" in down
    for function in ("plugin_card_follows_switch", "plugin_pick_lost_key"):
        assert f"DROP FUNCTION {function}()" in down


def _credential(provider: CredentialProvider) -> UserCredential:
    """One stored API key of *provider*."""
    return UserCredential(
        credential_id=uuid4(), provider=provider, kind=CredentialKind.API_KEY
    )


_PICK_KEYS = {
    PluginSettings: {"plugin": "code-review"},
    PluginRoleSettings: {"plugin": "code-review", "role": "reviewer"},
    UserPluginPick: {"user_id": "viewer", "plugin": "task-qa", "role": "default"},
}


@pytest.mark.anyio
@pytest.mark.parametrize("table", _PICK_KEYS)
async def test_start_restates_only_moved_routes_without_holding_rows(
    table: Any,
) -> None:
    """One transaction per moved pick, applied only while it is as read: a save in
    flight can neither deadlock with the start nor have its flag overwritten."""
    other = _credential(CredentialProvider.OPENROUTER)
    native = _credential(CredentialProvider.ANTHROPIC)
    picks = [
        (
            table(
                **_PICK_KEYS[table],
                agent="claude-code",
                credential_id=key.credential_id,
                via_gateway=stored,
            ),
            key,
        )
        for key, stored in (
            (other, False),
            (other, False),
            (native, False),
            (native, True),
        )
    ]
    sessions, session = _sessions(picks={table: picks})

    await plugin_cards.publish_plugin_cards(sessions)

    statements = [call.args[0] for call in session.execute.await_args_list]
    compiled = [item.compile(dialect=postgresql.dialect()) for item in statements]
    assert not any("FOR UPDATE" in str(item) for item in compiled)
    updates = [
        item
        for item, statement in zip(compiled, statements, strict=True)
        if getattr(statement, "is_update", False)
    ]
    assert [item.params["via_gateway"] for item in updates] == [True, True, False]
    assert session.begin.call_count == 1 + len(updates)
    for column in (*_PICK_KEYS[table], "agent", "credential_id"):
        assert f"{table.__tablename__}.{column} " in str(updates[0])
    row, key = picks[0]
    for value in (*_PICK_KEYS[table].values(), row.agent, key.credential_id):
        assert value in updates[0].params.values()


def _saving(credentials: dict[Any, UserCredential]) -> MagicMock:
    """A session holding *credentials*, which records the statements a save runs."""
    session = MagicMock()
    session.execute = AsyncMock()
    session.get = AsyncMock(side_effect=lambda _table, key: credentials.get(key))
    return session


def _flags(session: MagicMock) -> list[bool]:
    """The route flag of each pick upsert, in order."""
    return [
        call.args[0].compile(dialect=postgresql.dialect()).params["via_gateway"]
        for call in session.execute.await_args_list
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "write",
    [
        lambda session, pick: plugin_runs._write_own_picks(
            session, "viewer", _SHIPPED["task-qa"], {DEFAULT_ROLE: pick}
        ),
        lambda session, pick: harbor_checks._write_own_pick(session, "viewer", pick),
    ],
    ids=["plugin", "harbor-checks"],
)
async def test_an_own_pick_moved_to_another_key_restates_its_route(write: Any) -> None:
    """Another provider's key is a gateway route; the CLI's own provider's is not."""
    other = _credential(CredentialProvider.OPENROUTER)
    native = _credential(CredentialProvider.ANTHROPIC)
    session = _saving({row.credential_id: row for row in (other, native)})

    for credential_id in (other.credential_id, native.credential_id, None):
        await write(
            session, plugin_runs.PluginPick("claude-code", "model", credential_id)
        )

    assert _flags(session) == [True, False, False]


@pytest.mark.anyio
async def test_a_shared_pick_stores_its_route() -> None:
    """The row an admin saves carries the flag no other admin can derive."""
    other = _credential(CredentialProvider.OPENROUTER)
    session = _saving({other.credential_id: other})
    row = PluginSettings(plugin="code-review")

    await plugin_runs._write_pick(
        session,
        row,
        plugin_runs.PluginPick("claude-code", "model", other.credential_id),
    )

    assert row.via_gateway is True and row.credential_id == other.credential_id
