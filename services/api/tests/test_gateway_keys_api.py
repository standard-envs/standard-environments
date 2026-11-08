"""Gateway keys in Settings: who may make one and what the gateway hears."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import GatewayKey, GatewayKeyCredential, User
from ge_api.services.gateway_keys import sweep_gateway_keys
from ge_api.testing import as_user

KEYS = "/settings/gateway-keys"
PUBLIC = "https://gateway.example"
SAVED_KEY = "sk-ant-api03-gateway-keys-A9x_Kd3Qw8Ex2m"
NEW_KEY = "sk-ant-api03-gateway-keys-replaced-A9x_Kd3"


class _Gateway:
    """Records what the gateway was told, and refuses on request."""

    gateway_id = "https://gateway.test"

    def __init__(self) -> None:
        """Start with nothing said and nothing failing."""
        self.calls: list[tuple] = []
        self.down = False
        self.refuses: str | None = None
        self.retired: set[str] = set()
        self.refused_credentials: set[UUID] = set()
        self.reached: list[tuple[str, str | None]] = []

    @property
    def gateway_ids(self) -> frozenset[str]:
        """This gateway and any retired one this deployment can still reach."""
        return frozenset({self.gateway_id, *self.retired})

    def _say(self, *call: object) -> None:
        """Note one call, or fail as an unreachable gateway would."""
        if (
            self.down
            or call[0] == self.refuses
            or (len(call) > 1 and call[1] in self.refused_credentials)
        ):
            from ge_core.adapters.litellm_proxy import LiteLlmProxyError

            raise LiteLlmProxyError("LiteLLM was unreachable")
        self.calls.append(call)

    def names(self) -> list[str]:
        """The calls made so far, by name."""
        return [str(call[0]) for call in self.calls]

    async def register_gateway_credential(self, route, api_key) -> None:
        """Note a first registration and the key it carried."""
        self._say("register", route.credential_id, api_key.get_secret_value())

    async def replace_gateway_credential(
        self, route, api_key, *, gateway_id: str | None = None
    ) -> None:
        """Note a replacement, where it went and the key it carried."""
        self.reached.append(("replace", gateway_id))
        self._say("replace", route.credential_id, api_key.get_secret_value())

    async def retire_gateway_credential(
        self, route, *, gateway_id: str | None = None
    ) -> None:
        """Note the credential was blanked, and where."""
        self.reached.append(("retire", gateway_id))
        self._say("retire", route.credential_id)

    async def mint_gateway_key(
        self, route, *, key: str, alias: str, days: int, user_id: str
    ) -> str:
        """Note the mint and answer a token id derived from the text."""
        self._say("mint", route.credential_id, key, alias, days, user_id)
        return f"token-{key[-8:]}"

    async def revoke_gateway_key(
        self, token_id: str, *, gateway_id: str | None = None
    ) -> None:
        """Note the revoke, and where it went."""
        self.reached.append(("revoke", gateway_id))
        self._say("revoke", token_id)


@pytest.fixture
def gateway(api_app, monkeypatch) -> _Gateway:
    """This deployment with own-key routing on, a public URL and a recording gateway."""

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
    return fake


async def _saved(
    client, user: str, *, kind: str = "api_key", secret: str = SAVED_KEY
) -> UUID:
    """Save a credential through Settings, as the vault form does."""
    response = await client.post(
        "/settings/credentials",
        json={"provider": "anthropic", "kind": kind, "label": "main", "secret": secret},
        headers=as_user(user),
    )
    assert response.status_code == 201, response.text
    return UUID(response.json()["credential_id"])


async def _make(client, user: str, credential_id: UUID, **extra):
    """POST a create as *user*."""
    return await client.post(
        KEYS,
        json={"label": "beast", "credential_id": str(credential_id), **extra},
        headers=as_user(user),
    )


async def test_a_key_is_shown_once_and_never_stored(client, session, users, gateway):
    """The text comes back once; the list and the table hold only its last four."""
    user = users["contributor"]
    credential_id = await _saved(client, user)

    response = await _make(client, user, credential_id, expires_in_days=30)

    assert response.status_code == 201, response.text
    body = response.json()
    key = body["key"]
    assert key.startswith(f"sk-ge-gw-{credential_id.hex}-")
    assert body["gateway_key"]["last_four"] == key[-4:]
    assert {"name": "ANTHROPIC_BASE_URL", "value": PUBLIC} in body["env"]
    assert {"name": "ANTHROPIC_API_KEY", "value": key} in body["env"]
    assert {"name": "OPENAI_BASE_URL", "value": f"{PUBLIC}/v1"} in body["env"]

    listed = (await client.get(KEYS, headers=as_user(user))).json()
    assert listed["base_url"] == PUBLIC
    assert [item["key_id"] for item in listed["items"]] == [
        body["gateway_key"]["key_id"]
    ]
    assert listed["items"][0]["credential_label"] == "main"
    assert listed["items"][0]["provider"] == "anthropic"
    assert key not in json.dumps(listed)

    row = await session.scalar(sa.select(GatewayKey))
    stored = {c.name: str(getattr(row, c.name)) for c in GatewayKey.__table__.columns}
    assert key not in json.dumps(stored)
    assert row.expires_at - row.created_at == timedelta(days=30)
    assert gateway.names() == ["register", "mint"]
    assert gateway.calls[0][2] == SAVED_KEY
    assert gateway.calls[1][2:] == (key, f"ge-gw-key-{row.key_id}", 30, user)


async def test_the_picker_offers_only_saved_api_keys_the_gateway_can_call(
    client, users, gateway
):
    """Sign-ins and revoked keys are not offered, so the page cannot pick a refusal."""
    user = users["contributor"]
    wanted = await _saved(client, user)
    await _saved(
        client,
        user,
        kind="oauth_subscription",
        secret="sk-ant-oat01-gateway-keys-A9x_Kd3Qw8Ex2m",
    )
    gone = await _saved(client, user, secret=NEW_KEY)
    await client.delete(f"/settings/credentials/{gone}", headers=as_user(user))

    listed = (await client.get(KEYS, headers=as_user(user))).json()

    assert listed["enabled"] is True
    assert [item["credential_id"] for item in listed["credentials"]] == [str(wanted)]
    assert listed["credentials"][0]["provider"] == "anthropic"
    assert listed["credentials"][0]["label"] == "main"
    assert SAVED_KEY not in json.dumps(listed)


async def test_the_page_is_told_when_the_deployment_has_this_off(
    client, users, gateway, api_app
):
    """A switched-off deployment says so instead of asking for a saved key."""
    services = api_app.state.services
    api_app.state.services = dataclasses.replace(
        services,
        settings=services.settings.model_copy(
            update={"cheaperinference_byok_enabled": False}
        ),
    )
    listed = (await client.get(KEYS, headers=as_user(users["contributor"]))).json()
    assert listed["enabled"] is False


async def test_a_second_key_on_one_credential_registers_nothing_new(
    client, users, gateway
):
    """The catch-all entries are written once per saved key."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    assert (await _make(client, user, credential_id)).status_code == 201
    assert (await _make(client, user, credential_id)).status_code == 201
    assert gateway.names() == ["register", "mint", "mint"]


async def test_a_sign_in_cannot_back_a_key(client, users, gateway):
    """Only an API key reaches the gateway; the gateway hears nothing."""
    user = users["contributor"]
    credential_id = await _saved(
        client,
        user,
        kind="oauth_subscription",
        secret="sk-ant-oat01-gateway-keys-A9x_Kd3Qw8Ex2m",
    )
    response = await _make(client, user, credential_id)
    assert response.status_code == 409, response.text
    assert gateway.calls == []


async def test_another_persons_credential_is_refused(client, users, gateway):
    """A key is minted only on the caller's own saved key, admin included."""
    credential_id = await _saved(client, users["contributor"])
    response = await _make(client, users["admin"], credential_id)
    assert response.status_code == 403, response.text
    assert gateway.calls == []


async def test_a_missing_credential_is_not_found(client, users, gateway):
    """A credential that does not exist is a 404."""
    response = await _make(client, users["contributor"], uuid4())
    assert response.status_code == 404, response.text


async def test_a_revoked_credential_is_refused(client, users, gateway):
    """A revoked saved key backs nothing new."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    revoked = await client.delete(
        f"/settings/credentials/{credential_id}", headers=as_user(user)
    )
    assert revoked.status_code == 200, revoked.text
    response = await _make(client, user, credential_id)
    assert response.status_code == 409, response.text
    assert gateway.names() == []


async def test_the_deployment_switch_gates_creation(client, users, gateway, api_app):
    """With user-funded routing off, nothing new is made."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    services = api_app.state.services
    api_app.state.services = dataclasses.replace(
        services,
        settings=services.settings.model_copy(
            update={"cheaperinference_byok_enabled": False}
        ),
    )
    response = await _make(client, user, credential_id)
    assert response.status_code == 409, response.text
    assert gateway.calls == []


@pytest.mark.parametrize(("method", "path"), [("post", KEYS), ("delete", f"{KEYS}/x")])
async def test_a_cli_key_cannot_manage_gateway_keys(client, users, method, path):
    """A leaked CLI key mints nothing."""
    headers = {"Authorization": "Bearer ge-sk-dev-contributor"}
    kwargs = {"json": {"label": "x", "credential_id": str(uuid4())}}
    if method == "delete":
        kwargs = {}
    response = await getattr(client, method)(path, headers=headers, **kwargs)
    assert response.status_code == 403, response.text


async def test_expired_and_revoked_keys_leave_the_list(client, session, users, gateway):
    """Only keys that still work are listed."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    first = (await _make(client, user, credential_id)).json()["gateway_key"]["key_id"]
    await _make(client, user, credential_id)
    await session.execute(
        sa.update(GatewayKey)
        .where(GatewayKey.key_id == UUID(first))
        .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
    )
    await session.commit()
    listed = (await client.get(KEYS, headers=as_user(user))).json()["items"]
    assert len(listed) == 1
    assert listed[0]["key_id"] != first


async def test_revoke_tells_the_gateway_and_is_owner_only(
    client, session, users, gateway
):
    """Another person's key is a 404, and a revoked key cannot be revoked again."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    made = (await _make(client, user, credential_id)).json()
    key_id, key = made["gateway_key"]["key_id"], made["key"]

    foreign = await client.delete(f"{KEYS}/{key_id}", headers=as_user(users["admin"]))
    assert foreign.status_code == 404, foreign.text
    assert "revoke" not in gateway.names()

    done = await client.delete(f"{KEYS}/{key_id}", headers=as_user(user))
    assert done.status_code == 204, done.text
    assert gateway.calls[-1] == ("revoke", f"token-{key[-8:]}")
    assert (await client.get(KEYS, headers=as_user(user))).json()["items"] == []
    again = await client.delete(f"{KEYS}/{key_id}", headers=as_user(user))
    assert again.status_code == 404, again.text


async def test_a_revoke_the_gateway_refused_changes_nothing(client, users, gateway):
    """The page never says a key is dead while it still works."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    key_id = (await _make(client, user, credential_id)).json()["gateway_key"]["key_id"]
    gateway.down = True

    response = await client.delete(f"{KEYS}/{key_id}", headers=as_user(user))

    assert response.status_code == 502, response.text
    gateway.down = False
    listed = (await client.get(KEYS, headers=as_user(user))).json()["items"]
    assert [item["key_id"] for item in listed] == [key_id]


async def test_replacing_a_saved_key_moves_its_gateway_keys_to_the_new_one(
    client, users, gateway
):
    """The key text keeps working and the gateway holds the new secret."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    await _make(client, user, credential_id)

    response = await client.patch(
        f"/settings/credentials/{credential_id}",
        json={"secret": NEW_KEY},
        headers=as_user(user),
    )

    assert response.status_code == 200, response.text
    assert gateway.calls[-1] == ("replace", credential_id, NEW_KEY)
    assert gateway.names().count("register") == 1
    assert len((await client.get(KEYS, headers=as_user(user))).json()["items"]) == 1


async def test_a_saved_key_with_no_gateway_keys_tells_the_gateway_nothing(
    client, users, gateway
):
    """Editing or revoking a credential nobody made a key on costs no gateway call."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    edited = await client.patch(
        f"/settings/credentials/{credential_id}",
        json={"secret": NEW_KEY},
        headers=as_user(user),
    )
    assert edited.status_code == 200, edited.text
    revoked = await client.delete(
        f"/settings/credentials/{credential_id}", headers=as_user(user)
    )
    assert revoked.status_code == 200, revoked.text
    assert gateway.calls == []


async def test_revoking_a_saved_key_kills_its_keys_before_blanking_it(
    client, session, users, gateway
):
    """Keys go first, then the value is blanked; the list empties at once."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    tokens = [
        f"token-{(await _make(client, user, credential_id)).json()['key'][-8:]}"
        for _ in range(2)
    ]

    response = await client.delete(
        f"/settings/credentials/{credential_id}", headers=as_user(user)
    )

    assert response.status_code == 200, response.text
    assert response.json()["revoked_at"] is not None
    calls = gateway.calls[3:]
    assert sorted(call[1] for call in calls[:2]) == sorted(tokens)
    assert [call[0] for call in calls] == ["revoke", "revoke", "retire"]
    assert (await client.get(KEYS, headers=as_user(user))).json()["items"] == []
    row = await session.get(GatewayKeyCredential, credential_id)
    await session.refresh(row)
    assert row.retired_at is not None


async def test_a_failed_replace_still_answers_and_the_sweep_repairs_it(
    client, session, users, gateway, api_app
):
    """The edit is saved even with the gateway down; the sweep carries it over."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    await _make(client, user, credential_id)
    gateway.down = True

    response = await client.patch(
        f"/settings/credentials/{credential_id}",
        json={"secret": NEW_KEY},
        headers=as_user(user),
    )

    assert response.status_code == 200, response.text
    gateway.down = False
    before = len(gateway.calls)
    assert await sweep_gateway_keys(
        session, gateway, api_app.state.services.secrets, limit=100
    )
    await session.commit()
    assert gateway.calls[before:] == [("replace", credential_id, NEW_KEY)]
    assert not await sweep_gateway_keys(
        session, gateway, api_app.state.services.secrets, limit=100
    )


async def test_a_failed_mint_is_remembered_so_a_revoke_clears_the_gateway(
    client, users, gateway
):
    """The saved key already reached the gateway, so a later revoke must retire it."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    gateway.refuses = "mint"

    failed = await _make(client, user, credential_id)

    assert failed.status_code == 502, failed.text
    gateway.refuses = None
    revoked = await client.delete(
        f"/settings/credentials/{credential_id}", headers=as_user(user)
    )
    assert revoked.status_code == 200, revoked.text
    assert gateway.names() == ["register", "retire"]


async def test_a_retry_after_a_failed_registration_registers_again(
    client, users, gateway
):
    """A row with nothing confirmed on the gateway must not skip registration."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    gateway.refuses = "register"
    assert (await _make(client, user, credential_id)).status_code == 502
    gateway.refuses = None

    response = await _make(client, user, credential_id)

    assert response.status_code == 201, response.text
    assert gateway.names() == ["register", "mint"]


async def test_a_failed_registration_is_still_retired_on_revoke(client, users, gateway):
    """Part of a registration may have landed, so a revoke clears it either way."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    gateway.refuses = "register"
    assert (await _make(client, user, credential_id)).status_code == 502
    gateway.refuses = None

    await client.delete(f"/settings/credentials/{credential_id}", headers=as_user(user))

    assert gateway.names() == ["retire"]


async def test_a_failed_credential_revoke_is_finished_by_the_sweep(
    client, session, users, gateway, api_app
):
    """Keys are revoked and the value blanked on the next pass, then never again."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    key = (await _make(client, user, credential_id)).json()["key"]
    gateway.down = True

    response = await client.delete(
        f"/settings/credentials/{credential_id}", headers=as_user(user)
    )

    assert response.status_code == 200, response.text
    gateway.down = False
    before = len(gateway.calls)
    assert await sweep_gateway_keys(
        session, gateway, api_app.state.services.secrets, limit=100
    )
    await session.commit()
    assert gateway.calls[before:] == [
        ("revoke", f"token-{key[-8:]}"),
        ("retire", credential_id),
    ]
    assert not await sweep_gateway_keys(
        session, gateway, api_app.state.services.secrets, limit=100
    )


async def test_a_key_is_revoked_on_the_gateway_that_minted_it(client, users, gateway):
    """PR 1650 review: after a cutover the key still lives on the retired gateway."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    made = (await _make(client, user, credential_id)).json()
    old = gateway.gateway_id
    gateway.gateway_id, gateway.retired = "https://new.gateway.test", {old}

    response = await client.delete(
        f"{KEYS}/{made['gateway_key']['key_id']}", headers=as_user(user)
    )

    assert response.status_code < 300, response.text
    assert gateway.reached == [("revoke", old)]


async def test_a_saved_key_on_a_retired_gateway_is_retired_there(
    client, users, gateway
):
    """PR 1650 review: a credential revoke reaches the gateway that holds the key."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    assert (await _make(client, user, credential_id)).status_code == 201
    old = gateway.gateway_id
    gateway.gateway_id, gateway.retired = "https://new.gateway.test", {old}

    await client.delete(f"/settings/credentials/{credential_id}", headers=as_user(user))

    assert gateway.reached == [("revoke", old), ("retire", old)]


async def test_keys_of_an_owner_who_cannot_sign_in_are_revoked_by_the_sweep(
    client, session, users, gateway, api_app
):
    """PR 1650 review: someone removed from the app can no longer revoke their keys."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    key = (await _make(client, user, credential_id)).json()["key"]
    await session.execute(
        sa.update(User).where(User.user_id == user).values(is_active=False)
    )
    await session.commit()
    before = len(gateway.calls)
    secrets = api_app.state.services.secrets

    assert await sweep_gateway_keys(session, gateway, secrets, limit=100) == 1
    await session.commit()

    assert gateway.calls[before:] == [("revoke", f"token-{key[-8:]}")]
    assert not await sweep_gateway_keys(session, gateway, secrets, limit=100)


async def test_saved_keys_that_keep_failing_do_not_hide_the_rest(
    client, session, users, gateway, api_app
):
    """PR 1650 review: the sweep's bound must not keep picking the same failing row."""
    user = users["contributor"]
    saved = [await _saved(client, user, secret=f"{SAVED_KEY}-{n}") for n in range(2)]
    for credential_id in saved:
        assert (await _make(client, user, credential_id)).status_code == 201
    gateway.down = True
    for credential_id in saved:
        await client.delete(
            f"/settings/credentials/{credential_id}", headers=as_user(user)
        )
    gateway.down = False
    failing, healthy = sorted(saved)
    gateway.refused_credentials = {failing}

    for _ in range(40):
        await sweep_gateway_keys(
            session, gateway, api_app.state.services.secrets, limit=1
        )
        await session.commit()

    assert ("retire", healthy) in gateway.calls


async def test_no_key_is_made_without_an_address_to_call(
    client, users, gateway, api_app
):
    """PR 1650 review: a key shown once with nowhere to send it is a dead key."""
    services = api_app.state.services
    meter = services.settings.meter.model_copy(
        update={"litellm_public_base_url": None, "litellm_runtime_base_url": None}
    )
    api_app.state.services = dataclasses.replace(
        services, settings=services.settings.model_copy(update={"meter": meter})
    )
    user = users["contributor"]
    credential_id = await _saved(client, user)

    response = await _make(client, user, credential_id)

    assert response.status_code == 409, response.text
    assert gateway.names() == []
    assert (await client.get(KEYS, headers=as_user(user))).json()["enabled"] is False


async def test_every_gateway_holding_a_saved_key_hears_its_replace_and_revoke(
    client, users, gateway
):
    """PR 1650 review: a key made after a cutover must not strand the older copy."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    assert (await _make(client, user, credential_id)).status_code == 201
    old, new = gateway.gateway_id, "https://new.gateway.test"
    gateway.gateway_id, gateway.retired = new, {old}
    assert (await _make(client, user, credential_id)).status_code == 201
    gateway.reached.clear()

    replaced = await client.patch(
        f"/settings/credentials/{credential_id}",
        json={"secret": NEW_KEY},
        headers=as_user(user),
    )

    assert replaced.status_code == 200, replaced.text
    assert set(gateway.reached) == {("replace", old), ("replace", new)}
    gateway.reached.clear()

    await client.delete(f"/settings/credentials/{credential_id}", headers=as_user(user))

    assert {"retire"} == {name for name, _ in gateway.reached if name != "revoke"}
    assert {place for name, place in gateway.reached if name == "retire"} == {old, new}


async def test_a_key_stays_listed_until_the_gateway_has_revoked_it(
    client, session, users, gateway, api_app
):
    """PR 1650 review: a failed credential revoke must not hide a key still live."""
    user = users["contributor"]
    credential_id = await _saved(client, user)
    made = (await _make(client, user, credential_id)).json()
    gateway.down = True

    await client.delete(f"/settings/credentials/{credential_id}", headers=as_user(user))

    listed = (await client.get(KEYS, headers=as_user(user))).json()
    assert [item["key_id"] for item in listed["items"]] == [
        made["gateway_key"]["key_id"]
    ]
    gateway.down = False
    await sweep_gateway_keys(
        session, gateway, api_app.state.services.secrets, limit=100
    )
    await session.commit()
    assert (await client.get(KEYS, headers=as_user(user))).json()["items"] == []
