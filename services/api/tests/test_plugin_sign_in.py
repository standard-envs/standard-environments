"""A triggered plugin's "Sign in again" link: an admin goes to the consent page with a
one-time state and back, the plugin stores what came back, and its watch is renewed."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
import sqlalchemy as sa

from ge_api.db.tables import PluginTriggerState
from ge_api.routers import plugin_sign_in as route
from ge_api.testing import as_user, write_triggered_plugin

PLUGIN = "event-demo"
HOOKS = '''

CALLS = []


def sign_in_url(context, state):
    """The consent page, carrying the state back."""
    return f"https://accounts.google.com/o/oauth2/v2/auth?state={state}"


def finish_sign_in(context, code):
    """Record the code the provider returned."""
    CALLS.append(("finish", code))


def github_url(context, state):
    """GitHub's authorize page, carrying the state back."""
    return f"https://github.com/login/oauth/authorize?state={state}"


def finish_github(context, code):
    """Record the code GitHub returned."""
    CALLS.append(("github", code))


def renew(context):
    """Record that the watch was renewed after the sign-in."""
    CALLS.append(("renew", context.plugin))
'''


@pytest.fixture
def calls(tmp_path, monkeypatch) -> list[tuple[str, str]]:  # noqa: ANN001
    """The triggered fixture with two `[[sign_ins]]` and `renew`; what they record."""
    folder = write_triggered_plugin(tmp_path / "plugins")
    manifest = folder / "plugin.toml"
    manifest.write_text(
        manifest.read_text().replace(
            'intake = "intake:ingest"\n',
            'intake = "intake:ingest"\nrenew = "intake:renew"\n',
        )
        + '\n[[sign_ins]]\nname = "gmail"\ntitle = "Sign in to Gmail"\n'
        + 'start = "intake:sign_in_url"\nfinish = "intake:finish_sign_in"\n'
        + "renews = true\n"
        + '\n[[sign_ins]]\nname = "github"\ntitle = "Sign in to GitHub"\n'
        + 'start = "intake:github_url"\nfinish = "intake:finish_github"\n'
    )
    intake = folder / "intake" / "__init__.py"
    intake.write_text(intake.read_text() + HOOKS)
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(tmp_path / "plugins"))
    monkeypatch.setattr(route, "lazy_worker_token", lambda account: lambda: "tok")
    from ge_core.plugin_trigger import load_sign_in
    from ge_core.run_plugins import plugin

    start, _ = load_sign_in(plugin(PLUGIN, tmp_path / "plugins"))  # type: ignore[misc]
    return start.__globals__["CALLS"]


async def _start(client, user: str = "dev-admin") -> str:  # noqa: ANN001
    """Open the sign-in link and return the state the consent page carries."""
    response = await client.get(
        f"/plugin-events/{PLUGIN}/sign-in", headers=as_user(user)
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    return parse_qs(urlsplit(location).query)["state"][0]


async def test_a_sign_in_stores_the_code_once_and_renews_the_watch(
    client, session, users, calls
) -> None:
    """The state is spent on the first return, so the same link cannot be replayed."""
    state = await _start(client)
    url = f"/plugin-events/{PLUGIN}/sign-in/callback?code=c-1&state={state}"

    done = await client.get(url, headers=as_user("dev-admin"))
    again = await client.get(url, headers=as_user("dev-admin"))

    assert done.status_code == 200 and "Sign in to Gmail finished" in done.text
    assert calls == [("finish", "c-1"), ("renew", PLUGIN)]
    assert again.status_code == 400
    left = await session.scalar(
        sa.select(sa.func.count()).select_from(PluginTriggerState)
    )
    assert left == 0


async def test_a_state_this_admin_did_not_start_or_that_expired_is_refused(
    client, session, users, calls
) -> None:
    """A link from someone else, or one left open past its lifetime, stores nothing."""
    state = await _start(client)
    stale = await _start(client)
    row = await session.get(PluginTriggerState, (PLUGIN, route.STATE_KEY.format(stale)))
    assert row is not None
    row.updated_at = datetime.now(UTC) - route.STATE_LIFETIME - timedelta(seconds=1)
    await session.commit()

    for value in ("unknown", stale):
        url = f"/plugin-events/{PLUGIN}/sign-in/callback?code=c&state={value}"
        assert (await client.get(url, headers=as_user("dev-admin"))).status_code == 400
    assert calls == []
    assert state


async def test_a_new_sign_in_clears_states_left_by_abandoned_ones(
    client, session, users, calls
) -> None:
    """A consent page closed without returning leaves its state; the next start drops
    the expired ones, so the intake's state does not fill with them."""
    abandoned = await _start(client)
    row = await session.get(
        PluginTriggerState, (PLUGIN, route.STATE_KEY.format(abandoned))
    )
    assert row is not None
    row.updated_at = datetime.now(UTC) - route.STATE_LIFETIME - timedelta(seconds=1)
    await session.commit()

    current = await _start(client)

    keys = set(
        await session.scalars(
            sa.select(PluginTriggerState.key).execution_options(populate_existing=True)
        )
    )
    assert keys == {route.STATE_KEY.format(current)}


async def test_only_an_admin_may_open_the_sign_in_link(client, users, calls) -> None:
    """The link stores a credential, so a member is refused before any state is kept."""
    response = await client.get(
        f"/plugin-events/{PLUGIN}/sign-in", headers=as_user("dev-lab")
    )
    assert response.status_code == 403


async def test_a_named_sign_in_stores_its_code_and_renews_nothing(
    client, users, calls
) -> None:
    """The card's GitHub button: its own consent page and return path, and no watch
    renewal, since only the mailbox row asks for one."""
    response = await client.get(
        f"/plugin-events/{PLUGIN}/sign-in/github", headers=as_user("dev-admin")
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("https://github.com/login/oauth/authorize?")
    state = parse_qs(urlsplit(location).query)["state"][0]

    done = await client.get(
        f"/plugin-events/{PLUGIN}/sign-in/github/callback?code=g-1&state={state}",
        headers=as_user("dev-admin"),
    )

    assert done.status_code == 200 and "Sign in to GitHub finished" in done.text
    assert calls == [("github", "g-1")]


async def test_a_sign_in_the_plugin_does_not_declare_is_not_found(
    client, users, calls
) -> None:
    """Only a declared row has a consent page."""
    response = await client.get(
        f"/plugin-events/{PLUGIN}/sign-in/slack", headers=as_user("dev-admin")
    )
    assert response.status_code == 404
