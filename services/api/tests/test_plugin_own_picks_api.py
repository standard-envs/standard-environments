"""A plugin open to everyone runs on each launcher's own saved pick; one limited to
admins runs on the pick saved on its card, and nobody else may launch it."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_analyses_api import OWNER, _custom_run_group
from test_plugin_runs_api import (
    ADMIN,
    CODEX_PICK,
    _counts,
    _credential,
    _launch,
    _options,
    _save,
    _set_up,
)
from test_plugin_runs_api import _catalog_admits_the_model as _catalog_admits_the_model
from test_plugin_runs_api import (
    _deployment_has_its_gateway as _deployment_has_its_gateway,
)
from test_round_identity_migration import _alembic

from ge_api.db.tables import (
    Analysis,
    PluginRunGatewayRoute,
    PluginSettings,
    User,
    UserPluginPick,
)
from ge_api.services import plugin_runs
from ge_api.services.credentials import CredentialUnusable
from ge_api.testing import as_user, temporary_migrated_database
from ge_core.ports.identity import Role
from ge_core.run_plugins import DEFAULT_ROLE

DEV = "dev-dev"
SECOND_OPENAI_KEY = "sk-proj-" + "Zq7Mn2p" * 7
#: A user's key names are unique (#1724); the second key needs its own.
SECOND_LABEL = "second_openai_key"
BEFORE = "c4a81e72d5b9"


async def _own(client, user: str, credential_id: str, name: str = "run-analysis"):  # noqa: ANN001, ANN202
    """PUT *user*'s own pick for plugin *name*."""
    return await client.put(
        f"/settings/plugins/mine/{name}",
        json={**CODEX_PICK, "credential_id": credential_id},
        headers=as_user(user),
    )


async def _picked(client, user: str = OWNER) -> str:  # noqa: ANN001
    """*user* saves a credential of their own as their run-analysis pick; its id."""
    credential_id = await _credential(client, user)
    saved = await _own(client, user, credential_id)
    assert saved.status_code == 200, saved.text
    return credential_id


async def _queued(client, session, user: str = OWNER) -> Analysis:  # noqa: ANN001
    """The analysis *user*'s launch of OWNER's run group queued."""
    group_id = (await _custom_run_group(session, OWNER)).group_id
    launched = await _launch(client, user, group_id=group_id)
    assert launched.status_code == 201, launched.text
    row = await session.get(Analysis, UUID(launched.json()["analysis_id"]))
    assert row is not None
    return row


async def test_a_launcher_with_no_pick_is_refused_and_queues_nothing(
    client, session, users
) -> None:
    """The admin's saved credential is not a fallback: with no pick of their own a
    launcher reads `not_picked`, even once the admin has set the plugin up."""
    await _set_up(client, launcher=None)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    before = await _counts(session)

    refused = await _launch(client, group_id=group_id)

    assert await _options(client) == "not_picked"
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "not_picked"
    assert await _counts(session) == before


async def test_a_launch_on_everyone_runs_on_the_launchers_own_credential(
    client, session, users
) -> None:
    """The run and its gateway route spend the launcher's key, not the admin's."""
    admins = await _set_up(client, launcher=None)
    own = await _picked(client)

    row = await _queued(client, session)

    assert await _options(client) is None
    assert (str(row.credential_id), row.submitted_by) == (own, OWNER)
    assert str(row.credential_id) != admins
    route = await session.get(PluginRunGatewayRoute, (row.analysis_id, DEFAULT_ROLE))
    assert route is not None and str(route.credential_id) == own


async def test_a_pick_takes_only_the_callers_own_credential(
    client, session, users
) -> None:
    """Naming the admin's credential is refused, and nothing is saved."""
    admins = await _set_up(client, launcher=None)

    refused = await _own(client, OWNER, admins)

    assert refused.status_code == 422, refused.text
    assert await session.get(UserPluginPick, (OWNER, "run-analysis", "default")) is None


@pytest.mark.parametrize(
    ("launch", "code"), [("admins", "admins_only"), ("off", "off")]
)
async def test_no_one_saves_a_pick_on_a_plugin_not_open_to_everyone(
    client, session, users, launch: str, code: str
) -> None:
    """Only an Everyone plugin takes a personal pick."""
    await _set_up(client, launch)
    own = await _credential(client, OWNER)

    refused = await _own(client, OWNER, own)

    assert refused.status_code == 403, refused.text
    assert await _options(client) == code


async def test_a_launcher_whose_own_key_is_rejected_hears_to_replace_it(
    client, session, users, monkeypatch
) -> None:
    """On Everyone the unusable credential is the launcher's, so the message sends them
    to Settings; Admins only still says an admin must replace it."""

    async def unusable(self, *_args, **_kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        """The preflight's refusal of the credential."""
        raise CredentialUnusable("401 from the provider")

    monkeypatch.setattr(plugin_runs.CredentialPreflight, "__call__", unusable)
    await _set_up(client, launcher=None)
    await _picked(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id

    refused = await _launch(client, group_id=group_id)

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == {
        "code": "credential_unusable",
        "message": (
            "your credential for this plugin is not usable; "
            "replace it in Settings, Plugins"
        ),
    }


async def test_an_unknown_plugin_takes_no_pick(client, session, users) -> None:
    """A name no shipped plugin has is a 404."""
    own = await _credential(client, OWNER)

    refused = await _own(client, OWNER, own, name="no-such-plugin")

    assert refused.status_code == 404, refused.text


async def test_two_first_saves_of_one_pick_both_land(isolated_engine) -> None:
    """Two tabs' first saves race on a row neither can lock yet: the later one waits
    for the earlier, overwrites it, and neither fails."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    found = plugin_runs.load("run-analysis")
    pick = plugin_runs.PluginPick("codex", "openai/gpt-6-luna", None)
    async with factory() as seed, seed.begin():
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR))

    async with factory() as first, factory() as second:
        await plugin_runs._write_own_picks(first, OWNER, found, {DEFAULT_ROLE: pick})
        racing = asyncio.create_task(
            plugin_runs._write_own_picks(second, OWNER, found, {DEFAULT_ROLE: pick})
        )
        await asyncio.wait({racing}, timeout=0.3)
        assert not racing.done()
        await first.commit()
        await racing
        await second.commit()

    async with factory() as read:
        rows = list(await read.scalars(sa.select(UserPluginPick)))
    assert [(row.user_id, row.agent) for row in rows] == [(OWNER, "codex")]


async def test_admins_only_runs_on_the_saved_pick_and_refuses_everyone_else(
    client, session, users
) -> None:
    """A dev launches on the card's credential; a contributor is refused even holding a
    pick of their own from when the plugin was open."""
    await _set_up(client, launcher=None)
    await _picked(client)
    shared = await _credential(client, secret=SECOND_OPENAI_KEY, label=SECOND_LABEL)
    await _save(client, shared, "admins")
    group_id = (await _custom_run_group(session, OWNER)).group_id

    refused = await _launch(client, group_id=group_id)
    row = await _queued(client, session, DEV)

    assert await _options(client) == "admins_only"
    assert refused.status_code == 403, refused.text
    assert (str(row.credential_id), row.submitted_by) == (shared, DEV)


async def test_turning_an_everyone_plugin_off_keeps_the_shared_pick(
    client, session, users
) -> None:
    """Off from an Everyone card saves the pick it showed as the admin's own, so the
    pick Admins only runs on is still there when the plugin comes back."""
    shared = await _credential(client)
    assert (await _save(client, shared, "admins")).status_code == 200
    own = await _credential(client, secret=SECOND_OPENAI_KEY, label=SECOND_LABEL)
    assert (await _save(client, own, "everyone")).status_code == 200

    off = await _save(client, own, "off")

    assert off.status_code == 200, off.text
    row = await session.get(PluginSettings, "run-analysis")
    assert row is not None
    await session.refresh(row)
    assert (row.launch, str(row.credential_id)) == ("off", shared)
    mine = await session.get(UserPluginPick, (ADMIN, "run-analysis", DEFAULT_ROLE))
    assert mine is not None and str(mine.credential_id) == own


async def test_leaving_everyone_with_nothing_picked_keeps_the_shared_pick(
    client, session, users
) -> None:
    """An admin with no pick of their own sees an empty Everyone card, so saving Admins
    only from it leaves alone the pick that card was not showing."""
    shared = await _credential(client)
    assert (await _save(client, shared, "admins")).status_code == 200
    nothing = {
        "agent": None,
        "model": None,
        "credential_id": None,
        "agent_options": {},
        "picked_model": None,
    }

    for launch in ("everyone", "admins"):
        saved = await client.put(
            "/settings/plugins/run-analysis",
            json={"launch": launch, **nothing},
            headers=as_user(ADMIN),
        )
        assert saved.status_code == 200, saved.text

    row = await session.get(PluginSettings, "run-analysis")
    assert row is not None
    await session.refresh(row)
    assert (row.launch, str(row.credential_id)) == ("admins", shared)


async def test_changing_your_pick_leaves_your_queued_run_alone(
    client, session, users
) -> None:
    """Settings never change a queued run's pick, and a person's new pick is no reason
    to stop the run they already started."""
    await _set_up(client, launcher=None)
    first = await _picked(client)
    row = await _queued(client, session)
    second = await _credential(
        client, OWNER, secret=SECOND_OPENAI_KEY, label=SECOND_LABEL
    )
    saved = await _own(client, OWNER, second)
    assert saved.status_code == 200, saved.text
    session.expire_all()

    await session.refresh(row)

    assert await plugin_runs.queued_run_refusal(session, row, "run-analysis") is None
    assert str(row.credential_id) == first


async def test_a_run_queued_on_someone_elses_credential_stops_under_everyone(
    client, session, users
) -> None:
    """A dev's run queued on the admin's card, from before the plugin opened, does not
    start on that credential once it is open to everyone."""
    shared = await _set_up(client, "admins")
    row = await _queued(client, session, DEV)
    assert str(row.credential_id) == shared
    assert await plugin_runs.queued_run_refusal(session, row, "run-analysis") is None

    opened = await _save(client, shared, "everyone")
    assert opened.status_code == 200, opened.text
    session.expire_all()
    await session.refresh(row)

    assert await plugin_runs.queued_run_refusal(session, row, "run-analysis") == (
        "this run was queued on someone else's credential; launch it again"
    )


async def test_a_queued_run_stops_when_the_plugin_moves_to_admins_only(
    client, session, users
) -> None:
    """A contributor's queued run is read against the switch again before it starts."""
    await _set_up(client, launcher=None)
    await _picked(client)
    row = await _queued(client, session)
    shared = await _credential(client, secret=SECOND_OPENAI_KEY, label=SECOND_LABEL)

    await _save(client, shared, "admins")
    session.expire_all()
    await session.refresh(row)

    assert await plugin_runs.queued_run_refusal(session, row, "run-analysis") == (
        "an admin has limited this plugin to admins"
    )


async def test_an_admin_saving_under_everyone_keeps_the_shared_pick(
    client, session, users
) -> None:
    """On Everyone the card's pick is the saver's own: the Admins-only pick stays for a
    later flip back, and the card reopens on the saver's pick."""
    shared = await _set_up(client, "admins")
    own = await _credential(client, secret=SECOND_OPENAI_KEY, label=SECOND_LABEL)

    saved = await _save(client, own, "everyone")
    listed = await client.get("/settings/plugins", headers=as_user(ADMIN))
    session.expire_all()

    assert saved.status_code == 200, saved.text
    assert saved.json()["credential_id"] == own
    row = await session.get(PluginSettings, "run-analysis")
    assert row is not None and str(row.credential_id) == shared
    picked = await session.get(UserPluginPick, (ADMIN, "run-analysis", "default"))
    assert picked is not None and str(picked.credential_id) == own
    [card] = [item for item in listed.json() if item["plugin"] == "run-analysis"]
    assert card["credential_id"] == own


async def test_mine_lists_only_open_plugins_with_the_callers_own_picks(
    client, session, users
) -> None:
    """A non-admin never reads the admin's credential or an Admins-only plugin; the
    admin-only listing stays admin-only."""
    admins = await _set_up(client, launcher=None)

    unpicked = await client.get("/settings/plugins/mine", headers=as_user(OWNER))
    own = await _picked(client)
    picked = await client.get("/settings/plugins/mine", headers=as_user(OWNER))
    forbidden = await client.get("/settings/plugins", headers=as_user(OWNER))
    shared = await _credential(client, secret=SECOND_OPENAI_KEY, label=SECOND_LABEL)
    await _save(client, shared, "admins")
    limited = await client.get("/settings/plugins/mine", headers=as_user(OWNER))

    assert unpicked.status_code == 200, unpicked.text
    assert admins not in unpicked.text
    [before] = [item for item in unpicked.json() if item["plugin"] == "run-analysis"]
    assert (before["agent"], before["credential_id"]) == (None, None)
    assert not [item for item in unpicked.json() if item["conversational"]]
    [after] = [item for item in picked.json() if item["plugin"] == "run-analysis"]
    assert (after["agent"], after["credential_id"]) == ("codex", own)
    assert forbidden.status_code == 403, forbidden.text
    assert "run-analysis" not in [item["plugin"] for item in limited.json()]


@pytest.fixture
def migration_database(database_url: str) -> Iterator[str]:
    """A physical database at head this test may move between revisions."""
    with temporary_migrated_database(database_url, purpose="own-picks") as url:
        yield url


def test_the_migration_gives_each_everyone_pick_to_its_owner(
    migration_database: str,
) -> None:
    """An Everyone pick is copied to its credential's owner so their launches keep
    working; an Admins-only pick and a revoked credential's are not copied."""
    from alembic import command

    config = _alembic(migration_database)
    command.downgrade(config, BEFORE)
    open_key, limited_key, revoked_key = uuid4(), uuid4(), uuid4()
    engine = sa.create_engine(migration_database.replace("+asyncpg", "+psycopg"))
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("INSERT INTO users (user_id, role) VALUES ('owner', 'admin')")
            )
            for index, (credential, revoked) in enumerate(
                [(open_key, None), (limited_key, None), (revoked_key, "now()")]
            ):
                connection.execute(
                    sa.text(
                        "INSERT INTO user_credentials (credential_id, user_id, "
                        "provider, kind, label, secret_ref, fingerprint, hint, "
                        f"revoked_at) VALUES (:id, 'owner', 'openai', 'api_key', 'k', "
                        f":ref, :print, 'h', {revoked or 'NULL'})"
                    ),
                    {"id": credential, "ref": f"ref-{index}", "print": f"fp-{index}"},
                )
            for plugin, launch, credential in [
                ("open", "everyone", open_key),
                ("limited", "admins", limited_key),
                ("revoked", "everyone", revoked_key),
            ]:
                connection.execute(
                    sa.text(
                        "INSERT INTO plugin_settings (plugin, launch, agent, model, "
                        "agent_options, credential_id) VALUES (:plugin, :launch, "
                        "'codex', 'openai/gpt-6-luna', "
                        """'{"reasoning_effort": "high"}', :credential)"""
                    ),
                    {"plugin": plugin, "launch": launch, "credential": credential},
                )

        command.upgrade(config, "head")

        with engine.connect() as connection:
            rows = connection.execute(
                sa.text(
                    "SELECT user_id, plugin, role, agent, agent_options, credential_id "
                    "FROM user_plugin_picks"
                )
            ).all()
    finally:
        engine.dispose()

    assert [tuple(row) for row in rows] == [
        (
            "owner",
            "open",
            "default",
            "codex",
            {"reasoning_effort": "high"},
            open_key,
        )
    ]
