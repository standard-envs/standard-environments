"""One SE key reaching every saved API key: what the gateway hears and when."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
import sqlalchemy as sa

from ge_api.db.tables import GatewayKeyCredential, SeKeyAccess, User
from ge_api.db.tables.identity import ApiKey
from ge_api.services.se_key_access import sweep_se_key_access
from ge_api.testing import as_user
from ge_core.adapters.litellm_proxy import LiteLlmProxyError
from ge_core.models.saved_key_routes import se_key_bearer, se_key_scope

KEYS = "/settings/api-keys"
SAVED = "/settings/credentials"
PUBLIC = "https://gateway.example"
OWNER = "dev-contributor"
OTHER = "dev-admin"
ANTHROPIC_KEY = "sk-ant-api03-one-se-key-A9x_Kd3Qw8Ex2m"
SECOND_KEY = "sk-ant-api03-one-se-key-second-B7y_Lm4R"
NEW_KEY = "sk-ant-api03-one-se-key-replaced-C5z_Np"


class _Gateway:
    """Records what the gateway was told, and fails on request."""

    gateway_id = "https://gateway.test"

    def __init__(self) -> None:
        """Start with nothing said and nothing failing."""
        self.calls: list[tuple] = []
        self.failing: set[str] = set()

    @property
    def gateway_ids(self) -> frozenset[str]:
        """Only this gateway; no retired one is configured here."""
        return frozenset({self.gateway_id})

    def _say(self, *call: object) -> None:
        """Note one call, or fail as an unreachable gateway would."""
        if call[0] in self.failing:
            raise LiteLlmProxyError("LiteLLM was unreachable")
        self.calls.append(call)

    def named(self, name: str) -> list[tuple]:
        """The calls of one kind, in order."""
        return [call for call in self.calls if call[0] == name]

    async def hold_saved_key(self, route, api_key) -> None:
        """Note the value now held for this saved key."""
        self._say("hold", route.credential_id, api_key.get_secret_value())

    async def open_saved_key(self, route, scope: str, name: str) -> None:
        """Note entries added under this scope and name."""
        self._say("open", route.credential_id, scope, name)

    async def close_saved_key(self, route, scope: str, name: str) -> None:
        """Note entries removed from this scope and name."""
        self._say("close", route.credential_id, scope, name)

    async def retire_saved_key(self, route) -> None:
        """Note the credential was blanked."""
        self._say("retire", route.credential_id)

    async def mint_se_key(
        self, *, scope: str, bearer: str, user_id: str, days: int | None
    ) -> str:
        """Note the mint and answer a token id derived from the scope."""
        self._say("mint", scope, bearer, user_id, days)
        return f"token-{scope}"

    async def revoke_gateway_key(self, token_id: str, *, gateway_id: str) -> None:
        """Note the revoke and where it went."""
        self._say("revoke", token_id, gateway_id)


@pytest.fixture
def gateway(api_app, monkeypatch) -> _Gateway:
    """An OIDC deployment with own-key routing on and a recording gateway."""
    from ge_api.deps import durable_keys_accepted

    async def accept(*_args, **_kwargs) -> None:
        """Skip the live provider check on a saved key."""

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", accept)
    fake = _Gateway()
    settings = api_app.state.services.settings
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        gateway_route_lifecycle=fake,
        settings=settings.model_copy(
            update={
                "cheaperinference_byok_enabled": True,
                "meter": settings.meter.model_copy(
                    update={"litellm_public_base_url": PUBLIC}
                ),
            }
        ),
    )
    api_app.dependency_overrides[durable_keys_accepted] = lambda: True
    yield fake
    api_app.dependency_overrides.pop(durable_keys_accepted, None)


async def _save(
    client,
    *,
    label: str | None = "anthro_4",
    secret: str = ANTHROPIC_KEY,
    user: str = OWNER,
    provider: str = "anthropic",
    kind: str = "api_key",
):
    """POST a saved key through Settings, as the vault form does."""
    body = {"provider": provider, "kind": kind, "secret": secret}
    if label is not None:
        body["label"] = label
    return await client.post(SAVED, json=body, headers=as_user(user))


async def _saved_id(client, **kwargs) -> UUID:
    """Save a key and return its id."""
    response = await _save(client, **kwargs)
    assert response.status_code == 201, response.text
    return UUID(response.json()["credential_id"])


async def _se_key(client, user: str = OWNER) -> dict:
    """Make an SE key through Settings and return the response body."""
    response = await client.post(
        KEYS,
        json={"label": "beast", "expires_in_days": 30},
        headers=as_user(user),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _sweep(session, gateway: _Gateway, api_app) -> int:
    """One bounded repair pass, as the worker runs it."""
    return await sweep_se_key_access(
        session,
        gateway,
        api_app.state.services.secrets,
        limit=50,
        byok_enabled=True,
    )


async def test_one_se_key_reaches_every_saved_api_key(client, session, users, gateway):
    """One mint, and one hold plus one open per saved key, all under one scope."""
    first = await _saved_id(client, label="anthro_4", secret=ANTHROPIC_KEY)
    second = await _saved_id(client, label="anthro_5", secret=SECOND_KEY)

    made = await _se_key(client)

    scope = se_key_scope(made["key"])
    assert gateway.named("mint") == [
        ("mint", scope, se_key_bearer(made["key"]), OWNER, 30)
    ]
    assert sorted(gateway.named("hold"), key=str) == sorted(
        [("hold", first, ANTHROPIC_KEY), ("hold", second, SECOND_KEY)], key=str
    )
    assert sorted(gateway.named("open"), key=str) == sorted(
        [("open", first, scope, "anthro_4"), ("open", second, scope, "anthro_5")],
        key=str,
    )
    assert made["reaches_models"] is True
    assert made["gateway_base_url"] == PUBLIC
    row = await session.get(SeKeyAccess, made["api_key"]["prefix"])
    assert row.scope == scope
    assert row.registered_at is not None
    assert made["key"] not in str(vars(row))


async def test_sign_ins_are_never_opened(client, users, gateway):
    """Only saved API keys go through the gateway this way."""
    api_key = await _saved_id(client)
    await _saved_id(
        client,
        label="claude_login",
        secret="sk-ant-oat01-" + "a" * 40,
        kind="oauth_subscription",
    )

    await _se_key(client)

    assert [call[1] for call in gateway.named("open")] == [api_key]


async def test_each_live_saved_api_key_lists_its_own_gateway_lines(
    client, users, gateway
):
    """Each row shows its provider's lines; sign-ins and revoked rows show none."""
    await _saved_id(client)
    await _saved_id(
        client,
        label="oai_main",
        provider="openai",
        secret="sk-proj-" + "Q7rLm2Xv" * 6,
    )
    await _saved_id(
        client,
        label="claude_login",
        secret="sk-ant-oat01-" + "a" * 40,
        kind="oauth_subscription",
    )
    gone = await _saved_id(client, label="gone", secret=SECOND_KEY)
    revoked = await client.delete(f"{SAVED}/{gone}", headers=as_user(OWNER))
    assert revoked.status_code == 200, revoked.text

    listed = await client.get(
        SAVED, params={"include_revoked": True}, headers=as_user(OWNER)
    )

    assert listed.status_code == 200, listed.text
    lines = {row["label"]: row["gateway_env"] for row in listed.json()}
    assert lines == {
        "anthro_4": {
            "ANTHROPIC_API_KEY": "<your SE key>",
            "ANTHROPIC_BASE_URL": f"{PUBLIC}/k/anthro_4",
        },
        "oai_main": {
            "OPENAI_API_KEY": "<your SE key>",
            "OPENAI_BASE_URL": f"{PUBLIC}/k/oai_main/v1",
        },
        "claude_login": None,
        "gone": None,
    }


async def test_no_gateway_lines_while_own_key_routing_is_off(
    client, api_app, users, gateway
):
    """With the switch off an SE key reaches no model, so no row offers lines."""
    await _saved_id(client)
    services = api_app.state.services
    api_app.state.services = dataclasses.replace(
        services,
        settings=services.settings.model_copy(
            update={"cheaperinference_byok_enabled": False}
        ),
    )

    listed = await client.get(SAVED, headers=as_user(OWNER))

    assert [row["gateway_env"] for row in listed.json()] == [None]


async def test_a_saved_key_added_later_needs_no_new_se_key(client, users, gateway):
    """The existing SE key gets entries for it; nothing is minted."""
    made = await _se_key(client)
    assert gateway.named("open") == []

    added = await _saved_id(client, label="added_later")

    assert gateway.named("open") == [
        ("open", added, se_key_scope(made["key"]), "added_later")
    ]
    assert len(gateway.named("mint")) == 1


async def test_an_edit_before_any_se_key_says_nothing_to_the_gateway(
    client, users, gateway
):
    """A person with no SE key costs no gateway call."""
    await _saved_id(client)

    assert gateway.calls == []


async def test_replacing_a_saved_key_moves_only_its_value(client, users, gateway):
    """Entries point at the named credential, so nothing else needs to change."""
    saved = await _saved_id(client)
    await _se_key(client)
    gateway.calls.clear()

    response = await client.patch(
        f"{SAVED}/{saved}", json={"secret": NEW_KEY}, headers=as_user(OWNER)
    )

    assert response.status_code == 200, response.text
    assert gateway.calls == [("hold", saved, NEW_KEY)]


async def test_renaming_moves_the_entries_to_the_new_name(client, users, gateway):
    """The old name closes and the new one opens, with the value untouched."""
    saved = await _saved_id(client, label="old_name")
    made = await _se_key(client)
    scope = se_key_scope(made["key"])
    gateway.calls.clear()

    response = await client.patch(
        f"{SAVED}/{saved}", json={"label": "new_name"}, headers=as_user(OWNER)
    )

    assert response.status_code == 200, response.text
    assert gateway.calls == [
        ("close", saved, scope, "old_name"),
        ("open", saved, scope, "new_name"),
    ]


async def test_revoking_a_saved_key_blanks_it_before_removing_entries(
    client, session, users, gateway
):
    """Blank first, so it stops at once even if a removal fails."""
    saved = await _saved_id(client)
    made = await _se_key(client)
    gateway.calls.clear()

    response = await client.delete(f"{SAVED}/{saved}", headers=as_user(OWNER))

    assert response.status_code == 200, response.text
    assert gateway.calls == [
        ("retire", saved),
        ("close", saved, se_key_scope(made["key"]), "anthro_4"),
    ]
    held = await session.get(GatewayKeyCredential, saved)
    await session.refresh(held)
    assert held.retired_at is not None


async def test_revoking_an_se_key_stops_it_then_removes_its_entries(
    client, session, users, gateway
):
    """The key goes first, and its saved keys stay held for its siblings."""
    saved = await _saved_id(client)
    made = await _se_key(client)
    scope = se_key_scope(made["key"])
    gateway.calls.clear()

    response = await client.delete(
        f"{KEYS}/{made['api_key']['prefix']}", headers=as_user(OWNER)
    )

    assert response.status_code == 204, response.text
    assert gateway.calls == [
        ("revoke", f"token-{scope}", gateway.gateway_id),
        ("close", saved, scope, "anthro_4"),
    ]
    row = await session.get(SeKeyAccess, made["api_key"]["prefix"])
    await session.refresh(row)
    assert row.released_at is not None


async def test_two_people_can_use_the_same_name_and_never_share_an_entry(
    client, users, gateway
):
    """The scope comes from the key, and each scope opens only its owner's saved key."""
    owners = await _saved_id(client, label="main", user=OWNER)
    others = await _saved_id(client, label="main", user=OTHER, secret=SECOND_KEY)

    mine = await _se_key(client, user=OWNER)
    theirs = await _se_key(client, user=OTHER)

    opened = [call[1:] for call in gateway.named("open")]
    assert sorted(opened, key=str) == sorted(
        [
            (owners, se_key_scope(mine["key"]), "main"),
            (others, se_key_scope(theirs["key"]), "main"),
        ],
        key=str,
    )


async def test_the_own_key_switch_stops_new_custody_and_keeps_cleanup(
    client, api_app, session, users, gateway
):
    """Off, nothing new reaches the gateway; a saved key revoked then still stops."""
    saved = await _saved_id(client)
    await _se_key(client)
    gateway.calls.clear()
    services = api_app.state.services
    api_app.state.services = dataclasses.replace(
        services,
        settings=services.settings.model_copy(
            update={"cheaperinference_byok_enabled": False}
        ),
    )

    late = await _se_key(client)
    await _saved_id(client, label="added_while_off", secret=SECOND_KEY)
    assert late["reaches_models"] is False
    assert gateway.calls == []

    revoked = await client.delete(f"{SAVED}/{saved}", headers=as_user(OWNER))
    assert revoked.status_code == 200, revoked.text
    assert [call[0] for call in gateway.calls] == ["retire", "close"]


async def test_a_gateway_outage_still_gives_the_key_and_says_models_are_off(
    client, session, users, gateway
):
    """The CLI key still works; only the part the plaintext was needed for is lost."""
    gateway.failing.add("mint")

    made = await _se_key(client)

    assert made["key"].startswith("ge-sk-")
    assert made["reaches_models"] is False
    assert await session.get(SeKeyAccess, made["api_key"]["prefix"]) is None


async def test_a_failed_open_is_finished_by_the_sweep(
    client, session, users, gateway, api_app
):
    """The key is issued now; the repair pass opens what the outage left."""
    saved = await _saved_id(client)
    gateway.failing.add("open")
    made = await _se_key(client)
    assert made["reaches_models"] is True
    row = await session.get(SeKeyAccess, made["api_key"]["prefix"])
    assert row.registered_at is None

    gateway.failing.clear()
    await _sweep(session, gateway, api_app)

    await session.refresh(row)
    assert row.registered_at is not None
    assert gateway.named("open") == [
        ("open", saved, se_key_scope(made["key"]), "anthro_4")
    ]


async def test_a_failed_replace_is_finished_by_the_sweep(
    client, session, users, gateway, api_app
):
    """The edit still answers; the gateway catches up on the next pass."""
    saved = await _saved_id(client)
    await _se_key(client)
    gateway.calls.clear()
    gateway.failing.add("hold")

    response = await client.patch(
        f"{SAVED}/{saved}", json={"secret": NEW_KEY}, headers=as_user(OWNER)
    )
    assert response.status_code == 200, response.text

    gateway.failing.clear()
    await _sweep(session, gateway, api_app)

    assert gateway.calls == [("hold", saved, NEW_KEY)]


async def test_a_failed_revoke_is_finished_by_the_sweep(
    client, session, users, gateway, api_app
):
    """A revoked SE key is always stopped, even across an outage."""
    made = await _se_key(client)
    prefix = made["api_key"]["prefix"]
    gateway.failing.add("revoke")
    response = await client.delete(f"{KEYS}/{prefix}", headers=as_user(OWNER))
    assert response.status_code == 204, response.text
    row = await session.get(SeKeyAccess, prefix)
    await session.refresh(row)
    assert row.released_at is None

    gateway.failing.clear()
    await _sweep(session, gateway, api_app)

    await session.refresh(row)
    assert row.released_at is not None


async def test_the_sweep_stops_an_expired_se_key(
    client, session, users, gateway, api_app
):
    """LiteLLM expires it too; this removes its entries so they do not pile up."""
    saved = await _saved_id(client)
    made = await _se_key(client)
    prefix = made["api_key"]["prefix"]
    await session.execute(
        sa.update(ApiKey)
        .where(ApiKey.prefix == prefix)
        .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
    )
    await session.commit()
    gateway.calls.clear()

    await _sweep(session, gateway, api_app)

    scope = se_key_scope(made["key"])
    assert gateway.calls == [
        ("revoke", f"token-{scope}", gateway.gateway_id),
        ("close", saved, scope, "anthro_4"),
    ]


async def test_the_sweep_stops_the_keys_of_someone_who_cannot_sign_in(
    client, session, users, gateway, api_app
):
    """Deactivating an account takes away its SE keys on the gateway too."""
    made = await _se_key(client)
    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(is_active=False)
    )
    await session.commit()
    gateway.calls.clear()

    await _sweep(session, gateway, api_app)

    assert gateway.named("revoke") == [
        ("revoke", f"token-{se_key_scope(made['key'])}", gateway.gateway_id)
    ]


async def test_the_sweep_says_nothing_when_all_is_settled(
    client, session, users, gateway, api_app
):
    """A settled account costs the gateway no calls on any pass."""
    await _saved_id(client)
    await _se_key(client)
    gateway.calls.clear()

    assert await _sweep(session, gateway, api_app) == 0
    assert gateway.calls == []


@pytest.mark.parametrize("label", ["Anthropic 4", "has-dash", "UPPER", "a b"])
async def test_a_name_outside_the_rule_is_refused(client, users, gateway, label):
    """The name is an address, so it has to work in a URL."""
    response = await _save(client, label=label)

    assert response.status_code == 422, response.text


async def test_a_rename_outside_the_rule_is_refused(client, users, gateway):
    """Renames meet the same rule as a new key."""
    saved = await _saved_id(client)

    response = await client.patch(
        f"{SAVED}/{saved}", json={"label": "Not Valid"}, headers=as_user(OWNER)
    )

    assert response.status_code == 422, response.text


async def test_a_name_you_already_use_is_refused(client, users, gateway):
    """One name, one saved key: otherwise the URL could not pick between them."""
    await _saved_id(client, label="main")

    response = await _save(client, label="main", secret=SECOND_KEY)

    assert response.status_code == 409, response.text
    assert "main" in response.json()["detail"]


async def test_a_rename_onto_a_used_name_is_refused(client, users, gateway):
    """Renaming meets the same uniqueness as adding."""
    await _saved_id(client, label="first")
    second = await _saved_id(client, label="second", secret=SECOND_KEY)

    response = await client.patch(
        f"{SAVED}/{second}", json={"label": "first"}, headers=as_user(OWNER)
    )

    assert response.status_code == 409, response.text


async def test_a_revoked_saved_keys_name_can_be_used_again(client, users, gateway):
    """Replacing a key by revoke-and-add keeps the same URL working."""
    first = await _saved_id(client, label="main")
    await client.delete(f"{SAVED}/{first}", headers=as_user(OWNER))

    response = await _save(client, label="main", secret=SECOND_KEY)

    assert response.status_code == 201, response.text


async def test_a_blank_name_takes_the_providers_and_is_numbered(client, users, gateway):
    """Nobody has to invent a name, and a second default never collides."""
    first = await _save(client, label=None)
    second = await _save(client, label=None, secret=SECOND_KEY)

    assert first.json()["label"] == "anthropic"
    assert second.json()["label"] == "anthropic_2"
