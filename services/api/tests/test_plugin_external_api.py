"""An external plugin runs outside the app: its card is admins-only, nothing in the
app launches it, and one route hands the card's pick to its runner."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from test_credentials import _codex_auth_json, _codex_jwt, _token_endpoint
from test_plugin_roles_api import _write_role_plugin
from test_plugin_runs_api import ADMIN, ANTHROPIC_KEY, DEV, LAB, _credential
from test_plugin_runs_api import _catalog_admits_the_model as _catalog_admits_the_model
from test_plugin_runs_api import (
    _deployment_has_its_gateway as _deployment_has_its_gateway,
)

from ge_api.testing import as_user

GATEWAY = "https://gateway.example"
PLUGIN = "outside-review"
#: A child of uvicorn's INFO logger, as the request line's is (`performance.py`).
ORDER_LOG = "uvicorn.error.ge_api.plugin_order"
CLAUDE_TOKEN = "sk-ant-oat01-" + "A9x_Kd3" * 8
CODEX = {"agent": "codex", "model": "openai/gpt-6-luna", "picked_model": "gpt-6-luna"}
CLAUDE = {
    "agent": "claude-code",
    "model": "anthropic/claude-sonnet-5-5",
    "picked_model": "claude-sonnet-5-5",
    "agent_options": {"reasoning_effort": "high"},
}


@pytest.fixture(autouse=True)
def _an_external_plugin(tmp_path: Path, api_app, monkeypatch) -> None:  # noqa: ANN001
    """An external plugin beside a one-shot one, on a gateway with a public address."""
    root = tmp_path / "plugins"
    _write_role_plugin(root)
    (root / PLUGIN).mkdir()
    (root / PLUGIN / "plugin.toml").write_text(
        f'name = "{PLUGIN}"\ntitle = "Outside review"\nversion = "1.0.0"\n'
        'description = "d"\nexternal = true\n'
        '[[roles]]\nname = "reviewer"\n'
        'harnesses = ["codex", "claude-code", "antigravity-cli"]\n'
    )
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(root))
    services = api_app.state.services
    meter = services.settings.meter.model_copy(
        update={"litellm_public_base_url": GATEWAY}
    )
    api_app.state.services = replace(
        services, settings=services.settings.model_copy(update={"meter": meter})
    )


async def _save(
    client, pick: dict | None, *, launch: str = "admins", user: str = ADMIN
):  # noqa: ANN001, ANN202
    """PUT the external plugin's card with its one role's pick."""
    return await client.put(
        f"/settings/plugins/{PLUGIN}",
        json={"launch": launch, "roles": {"reviewer": pick} if pick else {}},
        headers=as_user(user),
    )


async def _order(client, user: str = ADMIN, plugin: str = PLUGIN):  # noqa: ANN001, ANN202
    """POST the order route as a runner would."""
    return await client.post(
        f"/settings/plugins/{plugin}/order",
        json={"repository": "owner/repo", "pull_request": "12"},
        headers=as_user(user),
    )


async def _card(client) -> dict:  # noqa: ANN001
    """The external plugin's card as an admin reads it."""
    listed = await client.get("/settings/plugins", headers=as_user(ADMIN))
    assert listed.status_code == 200, listed.text
    return next(card for card in listed.json() if card["plugin"] == PLUGIN)


async def test_an_external_card_is_admins_only_and_never_everyone(
    client, users
) -> None:  # noqa: ANN001
    """Its pick goes to a runner as the admin who saved it, so no one else has one."""
    card = await _card(client)
    assert card["external"] is True and card["launch"] == "admins"
    assert card["launch_levels"] == ["admins", "off"]
    assert card["roles"][0]["clis"] == ["codex", "claude-code", "antigravity-cli"]

    refused = await _save(client, None, launch="everyone")

    assert refused.status_code == 422, refused.text
    mine = await client.get("/settings/plugins/mine", headers=as_user(LAB))
    assert PLUGIN not in [card["plugin"] for card in mine.json()]


async def test_nothing_in_the_app_launches_an_external_plugin(client, users) -> None:  # noqa: ANN001
    """The launch control and the launch route both say it runs outside the app."""
    options = await client.get(
        "/analyses/launch-options", params={"plugin": PLUGIN}, headers=as_user(ADMIN)
    )
    launched = await client.post(
        "/analyses/launch",
        json={"plugin": PLUGIN, "job_ids": ["00000000-0000-4000-8000-000000000000"]},
        headers=as_user(ADMIN),
    )

    assert options.json()["refusal"] == "external"
    assert (
        launched.status_code == 409 and launched.json()["detail"]["code"] == "external"
    )


async def test_an_order_hands_a_sign_in_file_where_its_cli_reads_it(
    client, users
) -> None:  # noqa: ANN001
    """Codex reads its login from a file in HOME, so the order names that path."""
    login = _codex_auth_json(exp=int(time.time()) + 86_400 * 30)
    credential = await _credential(
        client, secret=login, kind="oauth_subscription", label="chatgpt_login"
    )
    saved = await _save(client, {**CODEX, "credential_id": credential})
    assert saved.status_code == 200, saved.text

    order = await _order(client)

    assert order.status_code == 200, order.text
    assert order.json() == {
        "harness": "codex",
        "model": "gpt-6-luna",
        "effort": None,
        "credential": "sign_in",
        "env": {},
        "files": {".codex/auth.json": login},
        "key_env": None,
    }


async def test_each_order_is_logged_where_the_apis_warning_root_still_prints_it(
    client, users, caplog
) -> None:  # noqa: ANN001
    """The API's root logger is at WARNING, so the line uses uvicorn's INFO logger."""
    credential = await _credential(
        client, provider="anthropic", secret=ANTHROPIC_KEY, label="anthropic_key"
    )
    await _save(client, {**CLAUDE, "credential_id": credential})
    caplog.set_level(logging.INFO, logger=ORDER_LOG)

    assert (await _order(client)).status_code == 200

    lines = [r.getMessage() for r in caplog.records if r.name == ORDER_LOG]
    assert lines == [
        f"plugin order: {PLUGIN} on claude-code for {ADMIN} ('owner/repo' #'12')"
    ]
    assert ANTHROPIC_KEY not in caplog.text


async def test_an_order_refreshes_an_expired_sign_in_before_judging_it(
    client, session, users, monkeypatch
) -> None:  # noqa: ANN001
    """As a job's preflight does: a sign-in past its expiry with a working refresh
    token is rotated and handed out, not refused."""
    from ge_api.db.tables import UserCredential
    from ge_api.services import credentials, plugin_runs

    fresh = int(time.time()) + 86_400 * 10
    credential = await _credential(
        client,
        secret=_codex_auth_json(exp=int(time.time()) + 86_400),
        kind="oauth_subscription",
        label="chatgpt_login",
    )
    await _save(client, {**CODEX, "credential_id": credential})
    row = await session.get_one(UserCredential, UUID(credential))
    row.expires_at = datetime.now(UTC) - timedelta(hours=2)
    await session.commit()

    async def refresh(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """The service's refresh, answered by the recorded token endpoint."""
        async with _token_endpoint(exp=fresh) as http:
            return await credentials.refresh_subscription_credential_if_due(
                *args, **kwargs, http=http
            )

    monkeypatch.setattr(plugin_runs, "refresh_subscription_credential_if_due", refresh)

    order = await _order(client)

    assert order.status_code == 200, order.text
    login = json.loads(order.json()["files"][".codex/auth.json"])
    assert login["tokens"]["access_token"] == _codex_jwt(fresh)


async def test_an_order_hands_a_sign_in_token_in_its_clis_variable(
    client, users
) -> None:  # noqa: ANN001
    """Claude Code reads its sign-in from a variable, so the order sets that one."""
    credential = await _credential(
        client,
        provider="anthropic",
        secret=CLAUDE_TOKEN,
        kind="oauth_subscription",
        label="claude_login",
    )
    await _save(client, {**CLAUDE, "credential_id": credential})

    order = (await _order(client)).json()

    assert order["harness"] == "claude-code" and order["effort"] == "high"
    assert order["env"] == {"CLAUDE_CODE_OAUTH_TOKEN": CLAUDE_TOKEN}
    assert order["files"] == {} and order["key_env"] is None


async def test_an_order_hands_an_api_key_as_its_gateway_address(client, users) -> None:  # noqa: ANN001
    """The runner fills the key variable with its own SE key; the saved key stays."""
    credential = await _credential(
        client, provider="anthropic", secret=ANTHROPIC_KEY, label="anthropic_key"
    )
    await _save(client, {**CLAUDE, "credential_id": credential})

    order = await _order(client)

    body = order.json()
    assert body["credential"] == "api_key" and body["key_env"] == "ANTHROPIC_API_KEY"
    assert (
        body["env"]["ANTHROPIC_BASE_URL"]
        == f"{GATEWAY}/k/anthropic_key/claude-sonnet-5-5"
    )
    assert ANTHROPIC_KEY not in order.text


async def test_an_order_reaches_another_providers_key_through_the_clis_own_protocol(
    client, users
) -> None:  # noqa: ANN001
    """Codex on an Anthropic key gets its gateway settings file with that address."""
    credential = await _credential(
        client, provider="anthropic", secret=ANTHROPIC_KEY, label="anthropic_key"
    )
    pick = {**CODEX, "model": "anthropic/claude-sonnet-5-5", "picked_model": None}
    saved = await _save(client, {**pick, "credential_id": credential})
    assert saved.status_code == 200, saved.text

    body = (await _order(client)).json()

    assert body["harness"] == "codex" and body["key_env"] == "OPENAI_API_KEY"
    assert any(f"{GATEWAY}/k/anthropic_key/" in text for text in body["files"].values())
    assert ANTHROPIC_KEY not in str(body)


async def test_an_order_is_refused_while_the_card_is_off_or_not_set_up(
    client, users
) -> None:  # noqa: ANN001
    """Off tells the runner to skip; a card with no pick tells it what to do."""
    unset = await _order(client)
    await _save(client, None, launch="off")
    off = await _order(client)

    assert unset.status_code == 409 and unset.json()["detail"]["code"] == "not_set_up"
    assert "Settings, Plugins" in unset.json()["detail"]["message"]
    assert off.status_code == 409 and off.json()["detail"]["code"] == "off"


async def test_an_order_goes_only_to_the_admin_whose_credential_it_is(
    client, users
) -> None:  # noqa: ANN001
    """A user is refused by role, and another admin because the login is not theirs."""
    credential = await _credential(
        client, provider="anthropic", secret=ANTHROPIC_KEY, label="anthropic_key"
    )
    await _save(client, {**CLAUDE, "credential_id": credential})

    user = await _order(client, user=LAB)
    other = await _order(client, user=DEV)

    assert user.status_code == 403
    assert other.status_code == 403 and other.json()["detail"]["code"] == "not_yours"
    assert ANTHROPIC_KEY not in other.text


async def test_a_refused_order_is_logged_with_its_reason(client, users, caplog) -> None:  # noqa: ANN001
    """A key trying a card it may not read leaves a line, as a served order does."""
    caplog.set_level(logging.INFO, logger=ORDER_LOG)

    assert (await _order(client)).status_code == 409

    lines = [r.getMessage() for r in caplog.records if r.name == ORDER_LOG]
    assert lines == [
        f"plugin order refused (not_set_up): {PLUGIN} for {ADMIN} ('owner/repo' #'12')"
    ]


async def test_an_order_is_never_stored_by_a_cache_and_needs_no_body(
    client, users
) -> None:  # noqa: ANN001
    """The answer can hold a login, and what a runner says of its run is optional."""
    credential = await _credential(
        client, provider="anthropic", secret=ANTHROPIC_KEY, label="anthropic_key"
    )
    await _save(client, {**CLAUDE, "credential_id": credential})
    long_name = "owner/" + "r" * 400

    bare = await client.post(
        f"/settings/plugins/{PLUGIN}/order", headers=as_user(ADMIN)
    )
    named = await client.post(
        f"/settings/plugins/{PLUGIN}/order",
        json={"repository": long_name, "pull_request": "9" * 60},
        headers=as_user(ADMIN),
    )

    assert bare.status_code == 200, bare.text
    assert bare.headers["cache-control"] == "private, no-store"
    assert named.status_code == 200, named.text


async def test_a_plugin_the_app_runs_has_no_order(client, users) -> None:  # noqa: ANN001
    """Only an external plugin's pick leaves the app this way."""
    refused = await _order(client, plugin="run-analysis")

    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "not_external"
