"""frps asks the plugin; the plugin answers from the endpoint registry (144)."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_endpoints_api import FakeServer
from test_live_changes import _heard, _sent

from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.db.tables import ModelEndpoint
from ge_api.deps import get_session
from ge_api.services.endpoints import reconcile_relay_lapses
from ge_api.testing import as_user, seed_dev_users
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.config import RelaySettings

PLUGIN = "plugin-secret-xyz"
RELAY_OWNER = "dev-contributor"


def _fake_ca(tmp_path) -> str:
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n")
    return str(ca)


@pytest.fixture(autouse=True)
def relay_services(api_app, tmp_path):
    services = api_app.state.services
    settings = services.settings.model_copy(
        update={
            "relay": RelaySettings(
                public_host="relay.example.com",
                port_range="24000-24001",
                plugin_token=PLUGIN,
                tls_ca_file=_fake_ca(tmp_path),
            )
        }
    )
    api_app.state.services = dataclasses.replace(
        services, settings=settings, secrets=LocalFileSecretStore(tmp_path / "secrets")
    )


def _op(op: str, **content: Any) -> dict[str, Any]:
    return {"version": "0.1.0", "op": op, "content": content}


def _proxy_op(
    op: str, user: str, token: str, run_id: str = "r1", **content: Any
) -> dict[str, Any]:
    """The real frps shape: `user` is a nested UserInfo, unlike Login."""
    return _op(
        op, user={"user": user, "metas": {"token": token}, "run_id": run_id}, **content
    )


async def _backdate_heartbeat(session, endpoint_id: str, minutes: int) -> None:
    from datetime import UTC, datetime
    from uuid import UUID

    from ge_api.db.tables import ModelEndpoint

    row = await session.get(ModelEndpoint, UUID(endpoint_id))
    row.last_seen_at = datetime.now(UTC) - timedelta(minutes=minutes)
    await session.commit()


async def _registered(client: httpx.AsyncClient, user_id: str) -> tuple[str, str, int]:
    created = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1234},
        headers=as_user(user_id),
    )
    assert created.status_code == 201, created.text
    body = created.json()
    token = next(
        line.split('"')[1]
        for line in body["connector"]["frpc_toml"].splitlines()
        if line.startswith("token = ")
    )
    user = next(
        line.split('"')[1]
        for line in body["connector"]["frpc_toml"].splitlines()
        if line.startswith("user = ")
    )
    return user, token, body["connector"]["assigned_port"]


@pytest.fixture
async def lapsed_bound_relay(api_app, client, isolated_engine, monkeypatch):
    """Bind a real relay in an isolated database whose HTTP requests commit."""
    factory = async_sessionmaker(isolated_engine, autoflush=SESSION_AUTOFLUSH)
    async with factory.begin() as seed:
        await seed_dev_users(seed)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory)
    monkeypatch.delitem(api_app.dependency_overrides, get_session)

    user, token, port = await _registered(client, RELAY_OWNER)
    bind = _proxy_op(
        "NewProxy", user, token, proxy_name="models", proxy_type="tcp", remote_port=port
    )
    assert (await client.post(f"/relay/plugin/{PLUGIN}", json=bind)).json()[
        "reject"
    ] is False
    (row,) = (
        await client.get("/settings/endpoints", headers=as_user(RELAY_OWNER))
    ).json()
    assert row["status"] == "connected"
    async with factory() as writer:
        await _backdate_heartbeat(writer, row["endpoint_id"], minutes=4)
    return factory, user, token, port


async def test_plugin_path_secret_gates_the_route(client: httpx.AsyncClient) -> None:
    wrong = await client.post("/relay/plugin/nope", json=_op("Ping"))
    assert wrong.status_code == 404
    unknown = await client.post(
        f"/relay/plugin/{PLUGIN}",
        json=_op("Login", user="deadbeef", metas={"token": "x"}),
    )
    assert unknown.status_code == 200
    assert unknown.json()["reject"] is True


async def test_one_token_authorises_exactly_its_port(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    user, token, port = await _registered(client, users["contributor"])
    plugin = f"/relay/plugin/{PLUGIN}"

    login = await client.post(
        plugin, json=_op("Login", user=user, metas={"token": token})
    )
    assert login.json() == {
        "reject": False,
        "reject_reason": "",
        "unchange": True,
        "content": None,
    }
    bad_token = await client.post(
        plugin, json=_op("Login", user=user, metas={"token": token + "x"})
    )
    assert bad_token.json()["reject"] is True

    wrong_port = await client.post(
        plugin,
        json=_proxy_op(
            "NewProxy",
            user,
            token,
            proxy_name=f"{user}.models",
            proxy_type="tcp",
            remote_port=port + 1,
        ),
    )
    assert wrong_port.json()["reject"] is True
    assert "assigned relay port" in wrong_port.json()["reject_reason"]
    not_tcp = await client.post(
        plugin,
        json=_proxy_op(
            "NewProxy",
            user,
            token,
            proxy_name=f"{user}.models",
            proxy_type="http",
            remote_port=port,
        ),
    )
    assert not_tcp.json()["reject"] is True

    bound = await client.post(
        plugin,
        json=_proxy_op(
            "NewProxy",
            user,
            token,
            proxy_name=f"{user}.models",
            proxy_type="tcp",
            remote_port=port,
        ),
    )
    assert bound.json()["reject"] is False
    listed = await client.get(
        "/settings/endpoints", headers=as_user(users["contributor"])
    )
    (row,) = listed.json()
    assert row["status"] == "connected" and row["last_seen_at"] is not None

    closed = await client.post(
        plugin,
        json=_proxy_op("CloseProxy", user, token, proxy_name=f"{user}.models"),
    )
    assert closed.json()["reject"] is False
    listed = await client.get(
        "/settings/endpoints", headers=as_user(users["contributor"])
    )
    assert listed.json()[0]["status"] == "disconnected"

    # Revoked endpoints can no longer log in, even with the old token.
    await client.delete(
        f"/settings/endpoints/{row['endpoint_id']}",
        headers=as_user(users["contributor"]),
    )
    after = await client.post(
        plugin, json=_op("Login", user=user, metas={"token": token})
    )
    assert after.json()["reject"] is True


async def test_two_endpoints_sharing_a_short_id_are_told_apart_by_token(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app
) -> None:
    """Each token authenticates a colliding short ID only for its assigned port."""
    from ge_api.services.relay_slots import allocate_slot
    from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, PortRange

    first_owner, twin_owner = users["contributor"], users["lab"]
    user, token_a, port_a = await _registered(client, first_owner)
    first = (
        await client.get("/settings/endpoints", headers=as_user(first_owner))
    ).json()[0]
    twin_id = UUID(first["endpoint_id"].replace("-", "")[:8] + "cafe" * 6)
    token_b = "twin-token-" + "b" * 24
    store = api_app.state.services.secrets
    session.add(
        ModelEndpoint(
            endpoint_id=twin_id,
            user_id=twin_owner,
            label="twin",
            access=EndpointAccess.RELAY,
            status=EndpointStatus.PENDING,
            connector_secret_ref=await store.put(token_b),
        )
    )
    await session.flush()
    port_b = await allocate_slot(
        session,
        endpoint_id=twin_id,
        port_range=PortRange.parse(api_app.state.services.settings.relay.port_range),
    )
    assert port_a != port_b
    await session.commit()

    plugin = f"/relay/plugin/{PLUGIN}"
    as_twin = await client.post(
        plugin, json=_op("Login", user=user, metas={"token": token_b})
    )
    assert as_twin.json()["reject"] is False
    as_first = await client.post(
        plugin, json=_op("Login", user=user, metas={"token": token_a})
    )
    assert as_first.json()["reject"] is False
    for owner in (first_owner, twin_owner):
        (row,) = (
            await client.get("/settings/endpoints", headers=as_user(owner))
        ).json()
        assert row["status"] == "pending" and row["last_seen_at"] is None

    for token, own_port, other_port in (
        (token_a, port_a, port_b),
        (token_b, port_b, port_a),
    ):
        crossed = _proxy_op(
            "NewProxy",
            user,
            token,
            proxy_name="models",
            proxy_type="tcp",
            remote_port=other_port,
        )
        rejected = (await client.post(plugin, json=crossed)).json()
        assert rejected["reject"] is True, "a relay token must reject the twin's port"
        assert (
            rejected["reject_reason"]
            == "remote port does not match the assigned relay port"
        )
        bind = _proxy_op(
            "NewProxy",
            user,
            token,
            proxy_name="models",
            proxy_type="tcp",
            remote_port=own_port,
        )
        assert (await client.post(plugin, json=bind)).json()["reject"] is False

    for owner, port in ((first_owner, port_a), (twin_owner, port_b)):
        (row,) = (
            await client.get("/settings/endpoints", headers=as_user(owner))
        ).json()
        assert row["relay_port"] == port and row["status"] == "connected"
        assert row["last_seen_at"] is not None
    wrong = await client.post(
        plugin, json=_op("Login", user=user, metas={"token": "neither"})
    )
    assert wrong.json()["reject"] is True


async def test_a_reconnect_takes_the_old_catalog_off_the_run_surface_until_refreshed(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    from ge_core.adapters.self_hosted_probe import HttpResponse

    class Server:
        async def request(
            self, method, url, *, headers, resolved_ip, server_hostname, json_body=None
        ):
            path = "/" + url.split("://", 1)[1].partition("/")[2]
            if (method, path) == ("GET", "/api/v1/models"):
                body = {"models": [{"type": "llm", "key": "m", "loaded_instances": []}]}
                return HttpResponse(200, json.dumps(body).encode())
            return HttpResponse(404, b"{}")

    api_app.state.endpoint_transport = Server()
    try:
        user, token, port = await _registered(client, users["contributor"])
        headers = as_user(users["contributor"])
        plugin = f"/relay/plugin/{PLUGIN}"
        bind = _proxy_op(
            "NewProxy",
            user,
            token,
            proxy_name=f"{user}.models",
            proxy_type="tcp",
            remote_port=port,
        )
        assert (await client.post(plugin, json=bind)).json()["reject"] is False
        (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
        refreshed = await client.post(
            f"/settings/endpoints/{row['endpoint_id']}/refresh", headers=headers
        )
        assert (
            refreshed.status_code == 200
            and refreshed.json()["last_probe_at"] is not None
        )

        closed = _proxy_op("CloseProxy", user, token, proxy_name=f"{user}.models")
        assert (await client.post(plugin, json=closed)).json()["reject"] is False
        assert (await client.post(plugin, json=bind)).json()["reject"] is False
        (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
        assert row["status"] == "connected" and row["last_probe_at"] is None
        judges = await client.get("/judges/models", headers=headers)
        source = next(s for s in judges.json()["sources"] if s["id"] == "self-hosted")
        assert source["models"] == []
    finally:
        api_app.state.endpoint_transport = None


async def test_a_replaced_connectors_close_does_not_disconnect_its_successor(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    user, token, port = await _registered(client, users["contributor"])
    headers = as_user(users["contributor"])
    plugin = f"/relay/plugin/{PLUGIN}"

    def bind(run_id: str) -> dict[str, Any]:
        return _proxy_op(
            "NewProxy",
            user,
            token,
            run_id=run_id,
            proxy_name=f"{user}.models",
            proxy_type="tcp",
            remote_port=port,
        )

    def close(run_id: str) -> dict[str, Any]:
        return _proxy_op(
            "CloseProxy", user, token, run_id=run_id, proxy_name=f"{user}.models"
        )

    assert (await client.post(plugin, json=bind("old"))).json()["reject"] is False
    assert (await client.post(plugin, json=bind("new"))).json()["reject"] is False
    # The old connector closes after its replacement bound the port.
    assert (await client.post(plugin, json=close("old"))).json()["reject"] is False
    (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
    assert row["status"] == "connected"
    ping = _proxy_op("Ping", user, token, run_id="new")
    assert (await client.post(plugin, json=ping)).json()["reject"] is False
    (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
    assert row["status"] == "connected"
    # The live connector's own close still disconnects.
    assert (await client.post(plugin, json=close("new"))).json()["reject"] is False
    (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
    assert row["status"] == "disconnected"


@pytest.mark.parametrize("reconciled", [False, True])
async def test_a_silent_connector_loss_reads_as_disconnected(
    client: httpx.AsyncClient, users: dict[str, str], session, reconciled: bool
) -> None:
    """Only the bound connector can recover a silent lapse before or after reconcile."""
    user, token, port = await _registered(client, users["contributor"])
    headers = as_user(users["contributor"])
    plugin = f"/relay/plugin/{PLUGIN}"
    bind = _proxy_op(
        "NewProxy",
        user,
        token,
        proxy_name=f"{user}.models",
        proxy_type="tcp",
        remote_port=port,
    )
    assert (await client.post(plugin, json=bind)).json()["reject"] is False
    (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
    assert row["status"] == "connected"

    # Three missed heartbeats and no CloseProxy: the read says so.
    await _backdate_heartbeat(session, row["endpoint_id"], minutes=4)
    if reconciled:
        assert await reconcile_relay_lapses(session, now=datetime.now(UTC)) == 1
        await session.commit()
    (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
    assert row["status"] == "disconnected"
    # A client whose proxy is not the bound one cannot heartbeat for it.
    stranger = _proxy_op("Ping", user, token, run_id="other")
    assert (await client.post(plugin, json=stranger)).json()["reject"] is False
    (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
    assert row["status"] == "disconnected"
    # The bound connector's heartbeat brings it back.
    owner = _proxy_op("Ping", user, token, run_id="r1")
    assert (await client.post(plugin, json=owner)).json()["reject"] is False
    (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
    assert row["status"] == "connected"


# Review finding (relay test file size) shown invalid: repository rules set no
# per-file limit, and a new cap requires a dated incident.
@pytest.mark.parametrize("op", ["Ping", "NewProxy"])
async def test_a_relay_recovery_before_reconcile_wakes_its_owner(
    client, isolated_engine, lapsed_bound_relay, op: str
) -> None:
    """A recovery wakes the owner once even if the stored status never changed."""
    factory, user, token, port = lapsed_bound_relay
    headers = as_user(RELAY_OWNER)
    plugin = f"/relay/plugin/{PLUGIN}"
    before = (await client.get("/settings/endpoints", headers=headers)).json()
    assert [row["status"] for row in before] == ["disconnected"]
    ping = _proxy_op("Ping", user, token)
    recovery = (
        ping
        if op == "Ping"
        else _proxy_op(
            "NewProxy",
            user,
            token,
            proxy_name="models",
            proxy_type="tcp",
            remote_port=port,
        )
    )
    async with _heard(isolated_engine) as heard, factory() as check:
        assert (await client.post(plugin, json=recovery)).json()["reject"] is False
        assert await _sent(check, heard) == [f"endpoints:{RELAY_OWNER}"]
        after = (await client.get("/settings/endpoints", headers=headers)).json()
        assert [row["status"] for row in after] == ["connected"]
        assert (await client.post(plugin, json=ping)).json()["reject"] is False
        assert await _sent(check, heard) == []


@pytest.mark.parametrize("reconciled", [False, True], ids=["before", "after"])
async def test_login_without_a_run_id_does_not_restore_a_lapsed_relay(
    client, isolated_engine, lapsed_bound_relay, reconciled: bool
) -> None:
    """Login authenticates without making a stale proxy live or notifying its owner."""
    factory, user, token, _ = lapsed_bound_relay
    headers = as_user(RELAY_OWNER)
    if reconciled:
        async with factory.begin() as writer:
            assert await reconcile_relay_lapses(writer, now=datetime.now(UTC)) == 1
    (before,) = (await client.get("/settings/endpoints", headers=headers)).json()
    assert before["status"] == "disconnected"
    login = _op("Login", user=user, metas={"token": token})
    async with _heard(isolated_engine) as heard, factory() as check:
        accepted = await client.post(f"/relay/plugin/{PLUGIN}", json=login)
        assert accepted.json()["reject"] is False
        (after,) = (await client.get("/settings/endpoints", headers=headers)).json()
        assert (after["status"], await _sent(check, heard)) == ("disconnected", [])
        assert after["last_seen_at"] == before["last_seen_at"]


@pytest.mark.parametrize("transition", ["close", "failed-probe"])
async def test_a_heartbeat_does_not_reverse_a_close_or_failed_probe(
    client: httpx.AsyncClient,
    users: dict[str, str],
    session,
    api_app,
    monkeypatch,
    transition: str,
) -> None:
    """A close or failed probe clears the lapse marker and stays disconnected."""
    user, token, port = await _registered(client, users["contributor"])
    headers = as_user(users["contributor"])
    plugin = f"/relay/plugin/{PLUGIN}"
    bind = _proxy_op(
        "NewProxy",
        user,
        token,
        proxy_name=f"{user}.models",
        proxy_type="tcp",
        remote_port=port,
    )
    assert (await client.post(plugin, json=bind)).json()["reject"] is False
    (endpoint,) = (await client.get("/settings/endpoints", headers=headers)).json()
    endpoint_url = f"/settings/endpoints/{endpoint['endpoint_id']}"
    await _backdate_heartbeat(session, endpoint["endpoint_id"], minutes=4)
    assert await reconcile_relay_lapses(session, now=datetime.now(UTC)) == 1
    await session.commit()

    if transition == "close":
        close = _proxy_op("CloseProxy", user, token, proxy_name=f"{user}.models")
        assert (await client.post(plugin, json=close)).json()["reject"] is False
    else:
        monkeypatch.setattr(
            api_app.state, "endpoint_transport", FakeServer({}), raising=False
        )
        refreshed = await client.post(f"{endpoint_url}/refresh", headers=headers)
        assert refreshed.status_code == 200, refreshed.text
        assert refreshed.json()["probe_reason"]
        assert refreshed.json()["status"] == "disconnected"

    ping = _proxy_op("Ping", user, token)
    assert (await client.post(plugin, json=ping)).json()["reject"] is False
    assert (await client.get(endpoint_url, headers=headers)).json()[
        "status"
    ] == "disconnected"


async def test_a_fast_reconnect_with_a_new_session_drops_the_old_catalog(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    from ge_core.adapters.self_hosted_probe import HttpResponse

    class Server:
        async def request(
            self, method, url, *, headers, resolved_ip, server_hostname, json_body=None
        ):
            path = "/" + url.split("://", 1)[1].partition("/")[2]
            if (method, path) == ("GET", "/api/v1/models"):
                body = {"models": [{"type": "llm", "key": "m", "loaded_instances": []}]}
                return HttpResponse(200, json.dumps(body).encode())
            return HttpResponse(404, b"{}")

    api_app.state.endpoint_transport = Server()
    try:
        user, token, port = await _registered(client, users["contributor"])
        headers = as_user(users["contributor"])
        plugin = f"/relay/plugin/{PLUGIN}"

        def bind(run_id: str) -> dict[str, Any]:
            return _proxy_op(
                "NewProxy",
                user,
                token,
                run_id=run_id,
                proxy_name=f"{user}.models",
                proxy_type="tcp",
                remote_port=port,
            )

        assert (await client.post(plugin, json=bind("first"))).json()["reject"] is False
        (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
        refreshed = await client.post(
            f"/settings/endpoints/{row['endpoint_id']}/refresh", headers=headers
        )
        assert refreshed.json()["last_probe_at"] is not None
        # The connector crashed and came back inside RELAY_LIVE: no CloseProxy,
        # still effectively connected, but a new frp session.
        assert (await client.post(plugin, json=bind("second"))).json()[
            "reject"
        ] is False
        (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
        assert row["status"] == "connected" and row["last_probe_at"] is None
    finally:
        api_app.state.endpoint_transport = None


class _OneModelServer:
    """A relay-reached server listing one model; `on_list` runs before one listing."""

    def __init__(self) -> None:
        """No hook until a test sets one."""
        self.on_list: Callable[[], Awaitable[None]] | None = None

    async def request(
        self, method, url, *, headers, resolved_ip, server_hostname, json_body=None
    ):
        """Answer the model listing, after `on_list` once if set; other paths 404."""
        from ge_core.adapters.self_hosted_probe import HttpResponse

        path = "/" + url.split("://", 1)[1].partition("/")[2]
        if (method, path) == ("GET", "/api/v1/models"):
            hook, self.on_list = self.on_list, None
            if hook is not None:
                await hook()
            body = {"models": [{"type": "llm", "key": "m", "loaded_instances": []}]}
            return HttpResponse(200, json.dumps(body).encode())
        return HttpResponse(404, b"{}")


async def test_a_probe_older_than_a_reconnect_does_not_redate_the_catalog(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """A probe taken before a new frp session binds read the old connector, so a refresh
    carrying it yields instead of dating that catalog fresh again."""
    from ge_api.services.endpoints import (
        ProbeSuperseded,
        probe_now,
        read_endpoint,
        refresh_endpoint,
    )

    server = _OneModelServer()
    api_app.state.endpoint_transport = server
    try:
        user, token, port = await _registered(client, users["contributor"])
        plugin = f"/relay/plugin/{PLUGIN}"

        def bind(run_id: str) -> dict[str, Any]:
            """A NewProxy for this endpoint's relay port from connector *run_id*."""
            return _proxy_op(
                "NewProxy",
                user,
                token,
                run_id=run_id,
                proxy_name=f"{user}.models",
                proxy_type="tcp",
                remote_port=port,
            )

        assert (await client.post(plugin, json=bind("first"))).json()["reject"] is False
        headers = as_user(users["contributor"])
        (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
        services = api_app.state.services
        endpoint = await read_endpoint(
            session, endpoint_id=UUID(row["endpoint_id"]), user_id=users["contributor"]
        )
        probed = await probe_now(
            endpoint, services.settings, services.secrets, None, server
        )
        assert (await client.post(plugin, json=bind("second"))).json()[
            "reject"
        ] is False
        with pytest.raises(ProbeSuperseded):
            await refresh_endpoint(
                session,
                services.secrets,
                services.settings,
                services.litellm_proxy,
                endpoint,
                transport=server,
                prior_probe=probed,
            )
    finally:
        api_app.state.endpoint_transport = None


async def test_a_rebind_while_a_refresh_probes_leaves_the_catalog_undated(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """A drop and rebind under the same run id while a refresh probes is newer than what
    the probe read, so the refresh keeps the rebind's stamp and dates nothing."""
    server = _OneModelServer()
    api_app.state.endpoint_transport = server
    try:
        user, token, port = await _registered(client, users["contributor"])
        headers = as_user(users["contributor"])
        plugin = f"/relay/plugin/{PLUGIN}"
        bind = _proxy_op(
            "NewProxy",
            user,
            token,
            proxy_name=f"{user}.models",
            proxy_type="tcp",
            remote_port=port,
        )
        closed = _proxy_op("CloseProxy", user, token, proxy_name=f"{user}.models")
        assert (await client.post(plugin, json=bind)).json()["reject"] is False
        (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
        refresh = f"/settings/endpoints/{row['endpoint_id']}/refresh"
        assert (await client.post(refresh, headers=headers)).status_code == 200
        probed_at = sa.select(ModelEndpoint.probed_at).where(
            ModelEndpoint.endpoint_id == UUID(row["endpoint_id"])
        )
        stamps: list[datetime | None] = []

        async def rebind() -> None:
            """The connector drops and binds again, same run id, mid-probe."""
            assert (await client.post(plugin, json=closed)).json()["reject"] is False
            assert (await client.post(plugin, json=bind)).json()["reject"] is False
            stamps.append(await session.scalar(probed_at))

        server.on_list = rebind
        refreshed = await client.post(refresh, headers=headers)
        assert refreshed.status_code == 200, refreshed.text
        assert refreshed.json()["last_probe_at"] is None
        assert await session.scalar(probed_at) == stamps[0]
    finally:
        api_app.state.endpoint_transport = None


async def test_a_revoked_endpoints_connector_is_refused_at_login_and_bind(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    user, token, port = await _registered(client, users["contributor"])
    headers = as_user(users["contributor"])
    plugin = f"/relay/plugin/{PLUGIN}"
    login = _op("Login", user=user, metas={"token": token})
    assert (await client.post(plugin, json=login)).json()["reject"] is False
    (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
    revoked = await client.delete(
        f"/settings/endpoints/{row['endpoint_id']}", headers=headers
    )
    assert revoked.status_code == 200 and revoked.json()["status"] == "revoked"

    # The same token, replayed: the row is revoked and its secret destroyed.
    assert (await client.post(plugin, json=login)).json()["reject"] is True
    bind = _proxy_op(
        "NewProxy",
        user,
        token,
        proxy_name=f"{user}.models",
        proxy_type="tcp",
        remote_port=port,
    )
    assert (await client.post(plugin, json=bind)).json()["reject"] is True
    ping = _proxy_op("Ping", user, token)
    assert (await client.post(plugin, json=ping)).json()["reject"] is True


def test_access_log_never_carries_the_plugin_secret() -> None:
    import logging

    from ge_api.main import RedactRelayPluginPath

    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1", "POST", "/relay/plugin/plugin-secret-xyz", "1.1", 200),
        None,
    )
    assert RedactRelayPluginPath().filter(record)
    assert "plugin-secret-xyz" not in record.getMessage()
    assert "/relay/plugin/[redacted]" in record.getMessage()


async def test_work_and_user_connections_need_the_endpoint_token(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    user, token, _ = await _registered(client, users["contributor"])
    plugin = f"/relay/plugin/{PLUGIN}"
    ok = await client.post(
        plugin, json=_proxy_op("NewWorkConn", user, token, run_id="r1")
    )
    assert ok.json()["reject"] is False
    bad = await client.post(
        plugin, json=_proxy_op("NewUserConn", user, token + "x", proxy_name="m")
    )
    assert bad.json()["reject"] is True


async def test_a_proxy_name_that_is_not_models_is_refused(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """The assigned port carries one named proxy; anything else binds nothing."""
    user, token, port = await _registered(client, users["contributor"])
    plugin = f"/relay/plugin/{PLUGIN}"

    extra = await client.post(
        plugin,
        json=_proxy_op(
            "NewProxy",
            user,
            token,
            proxy_name="extra",
            proxy_type="tcp",
            remote_port=port,
        ),
    )
    assert extra.json()["reject"] is True
    assert "proxy name" in extra.json()["reject_reason"]
    (row,) = (
        await client.get("/settings/endpoints", headers=as_user(users["contributor"]))
    ).json()
    assert row["status"] != "connected"
    assert row["last_seen_at"] is None

    # The bare name is the other accepted spelling, and it does connect.
    bound = await client.post(
        plugin,
        json=_proxy_op(
            "NewProxy",
            user,
            token,
            proxy_name="models",
            proxy_type="tcp",
            remote_port=port,
        ),
    )
    assert bound.json()["reject"] is False
    (row,) = (
        await client.get("/settings/endpoints", headers=as_user(users["contributor"]))
    ).json()
    assert row["status"] == "connected"


async def test_a_relay_user_that_is_not_eight_hex_never_reaches_a_row(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """The short-id shape is checked before the LIKE: a wildcard matches nobody."""
    user, token, _ = await _registered(client, users["contributor"])
    plugin = f"/relay/plugin/{PLUGIN}"

    for wildcard in ("%" * 7, "_" * 8):
        answer = await client.post(
            plugin, json=_op("Login", user=wildcard, metas={"token": token})
        )
        assert answer.json()["reject"] is True, wildcard
        assert answer.json()["reject_reason"] == "unknown relay user or token"

    # The same token under the endpoint's real short id is accepted.
    ok = await client.post(plugin, json=_op("Login", user=user, metas={"token": token}))
    assert ok.json()["reject"] is False


async def test_a_bind_is_dated_after_its_connector_authenticates(
    client: httpx.AsyncClient,
    users: dict[str, str],
    session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reconnect stamp follows the awaited token lookup, so a probe that started
    while the lookup ran is older than the bind and yields to it."""
    from ge_api.services import relay_plugin

    user, token, port = await _registered(client, users["contributor"])
    real_authenticated = relay_plugin._authenticated
    looked_up: list[datetime] = []

    async def authenticated(*args, **kwargs):
        """The real lookup, noting when it returned."""
        endpoint = await real_authenticated(*args, **kwargs)
        looked_up.append(datetime.now(UTC))
        return endpoint

    monkeypatch.setattr(relay_plugin, "_authenticated", authenticated)
    bind = _proxy_op(
        "NewProxy",
        user,
        token,
        proxy_name=f"{user}.models",
        proxy_type="tcp",
        remote_port=port,
    )
    assert (await client.post(f"/relay/plugin/{PLUGIN}", json=bind)).json()[
        "reject"
    ] is False
    headers = as_user(users["contributor"])
    (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
    stamp = await session.scalar(
        sa.select(ModelEndpoint.probed_at).where(
            ModelEndpoint.endpoint_id == UUID(row["endpoint_id"])
        )
    )
    assert stamp is not None and stamp >= looked_up[-1]


async def test_a_relay_refresh_locks_the_row_it_rereads(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """The post-probe re-read takes the row lock, so a reconnect cannot commit between
    that read and the refresh's write and then be overwritten by it."""
    server = _OneModelServer()
    api_app.state.endpoint_transport = server
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        """Keep each SQL statement the refresh sends."""
        statements.append(statement)

    engine = (await session.connection()).sync_engine
    try:
        user, token, port = await _registered(client, users["contributor"])
        headers = as_user(users["contributor"])
        bind = _proxy_op(
            "NewProxy",
            user,
            token,
            proxy_name=f"{user}.models",
            proxy_type="tcp",
            remote_port=port,
        )
        assert (await client.post(f"/relay/plugin/{PLUGIN}", json=bind)).json()[
            "reject"
        ] is False
        (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
        sa.event.listen(engine, "before_cursor_execute", record)
        refresh = f"/settings/endpoints/{row['endpoint_id']}/refresh"
        assert (await client.post(refresh, headers=headers)).status_code == 200
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
        api_app.state.endpoint_transport = None
    assert any("FROM model_endpoints" in s and "FOR UPDATE" in s for s in statements), (
        statements
    )


async def test_a_reconnect_voids_a_catalog_committed_after_its_lookup(
    client: httpx.AsyncClient,
    users: dict[str, str],
    session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refresh that dates the catalog after the reconnect read a null one still
    loses it: the reconnect re-reads the row under its lock before deciding."""
    from ge_api.services import relay_plugin

    user, token, port = await _registered(client, users["contributor"])

    def bind(run_id: str) -> dict[str, Any]:
        """A NewProxy for this connector run."""
        return _proxy_op(
            "NewProxy",
            user,
            token,
            run_id=run_id,
            proxy_name=f"{user}.models",
            proxy_type="tcp",
            remote_port=port,
        )

    assert (await client.post(f"/relay/plugin/{PLUGIN}", json=bind("r1"))).json()[
        "reject"
    ] is False
    real_authenticated = relay_plugin._authenticated

    async def authenticated(db, *args, **kwargs):
        """The real lookup, then a refresh committing its catalog date behind it."""
        endpoint = await real_authenticated(db, *args, **kwargs)
        await (await db.connection()).execute(
            sa.update(ModelEndpoint)
            .where(ModelEndpoint.endpoint_id == endpoint.endpoint_id)
            .values(last_probe_at=sa.func.now())
        )
        return endpoint

    monkeypatch.setattr(relay_plugin, "_authenticated", authenticated)
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        """Keep each SQL statement the reconnect sends."""
        statements.append(statement)

    engine = (await session.connection()).sync_engine
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        reconnect = await client.post(f"/relay/plugin/{PLUGIN}", json=bind("r2"))
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert reconnect.json()["reject"] is False
    # The write above shares the reconnect's connection; only the lock proves it waits.
    assert any("FROM model_endpoints" in s and "FOR UPDATE" in s for s in statements), (
        statements
    )
    headers = as_user(users["contributor"])
    (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
    dated = await session.scalar(
        sa.select(ModelEndpoint.last_probe_at).where(
            ModelEndpoint.endpoint_id == UUID(row["endpoint_id"])
        )
    )
    assert dated is None


async def test_a_bind_never_moves_a_newer_probe_date_back(
    client: httpx.AsyncClient,
    users: dict[str, str],
    session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refresh that dated `probed_at` past the bind's stamp keeps that date, so a
    probe started before it still yields; the bind clears the catalog either way."""
    from ge_api.services import relay_plugin

    user, token, port = await _registered(client, users["contributor"])

    def bind(run_id: str) -> dict[str, Any]:
        """A NewProxy for this connector run."""
        return _proxy_op(
            "NewProxy",
            user,
            token,
            run_id=run_id,
            proxy_name=f"{user}.models",
            proxy_type="tcp",
            remote_port=port,
        )

    assert (await client.post(f"/relay/plugin/{PLUGIN}", json=bind("r1"))).json()[
        "reject"
    ] is False
    real_authenticated = relay_plugin._authenticated
    later = sa.func.clock_timestamp() + sa.text("interval '1 hour'")

    async def authenticated(db, *args, **kwargs):
        """The real lookup, then a refresh committing a later probe date behind it."""
        endpoint = await real_authenticated(db, *args, **kwargs)
        await (await db.connection()).execute(
            sa.update(ModelEndpoint)
            .where(ModelEndpoint.endpoint_id == endpoint.endpoint_id)
            .values(probed_at=later, last_probe_at=later)
        )
        return endpoint

    monkeypatch.setattr(relay_plugin, "_authenticated", authenticated)
    assert (await client.post(f"/relay/plugin/{PLUGIN}", json=bind("r2"))).json()[
        "reject"
    ] is False
    headers = as_user(users["contributor"])
    (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
    probed_at, last_probe_at = (
        await session.execute(
            sa.select(ModelEndpoint.probed_at, ModelEndpoint.last_probe_at).where(
                ModelEndpoint.endpoint_id == UUID(row["endpoint_id"])
            )
        )
    ).one()
    assert last_probe_at is None
    assert probed_at > datetime.now(UTC)


async def test_a_bind_is_dated_after_its_lock_wait(
    client: httpx.AsyncClient,
    users: dict[str, str],
    session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bind reads the clock once it holds the row, so a refresh it waited behind
    is never dated after it."""
    from sqlalchemy.ext.asyncio import AsyncSession

    user, token, port = await _registered(client, users["contributor"])
    real_refresh = AsyncSession.refresh
    locked: list[datetime] = []

    async def refresh(self, instance, *args, **kwargs):
        """The real refresh, noting when a locking one returned."""
        await real_refresh(self, instance, *args, **kwargs)
        if kwargs.get("with_for_update"):
            locked.append(datetime.now(UTC))

    monkeypatch.setattr(AsyncSession, "refresh", refresh)
    bind = _proxy_op(
        "NewProxy",
        user,
        token,
        proxy_name=f"{user}.models",
        proxy_type="tcp",
        remote_port=port,
    )
    assert (await client.post(f"/relay/plugin/{PLUGIN}", json=bind)).json()[
        "reject"
    ] is False
    headers = as_user(users["contributor"])
    (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
    seen = await session.scalar(
        sa.select(ModelEndpoint.last_seen_at).where(
            ModelEndpoint.endpoint_id == UUID(row["endpoint_id"])
        )
    )
    assert locked and seen is not None and seen >= locked[-1]


@pytest.mark.parametrize("op", ["Login", "Ping", "CloseProxy"])
async def test_a_replaced_runs_late_op_spares_the_bind_that_overtook_it(
    client: httpx.AsyncClient,
    users: dict[str, str],
    session,
    monkeypatch: pytest.MonkeyPatch,
    op: str,
) -> None:
    """A login, heartbeat or close looked up before a new run bound checks ownership
    on the committed row, so the old run neither extends nor ends the new binding."""
    from ge_api.services import relay_plugin
    from ge_core.models.self_hosted import EndpointStatus

    user, token, port = await _registered(client, users["contributor"])
    bind = _proxy_op(
        "NewProxy",
        user,
        token,
        run_id="r1",
        proxy_name=f"{user}.models",
        proxy_type="tcp",
        remote_port=port,
    )
    assert (await client.post(f"/relay/plugin/{PLUGIN}", json=bind)).json()[
        "reject"
    ] is False
    real_authenticated = relay_plugin._authenticated
    bound: list[datetime] = []

    async def authenticated(db, *args, **kwargs):
        """The real lookup, then run r2 binding behind it a minute ago."""
        endpoint = await real_authenticated(db, *args, **kwargs)
        written = await (await db.connection()).execute(
            sa.update(ModelEndpoint)
            .where(ModelEndpoint.endpoint_id == endpoint.endpoint_id)
            .values(
                relay_run_id="r2",
                status=EndpointStatus.CONNECTED,
                last_seen_at=sa.func.clock_timestamp() - sa.text("interval '1 minute'"),
            )
            .returning(ModelEndpoint.last_seen_at)
        )
        bound.append(written.scalar_one())
        return endpoint

    monkeypatch.setattr(relay_plugin, "_authenticated", authenticated)
    late = (
        _op("Login", user=user, metas={"token": token}, run_id="r1")
        if op == "Login"
        else _proxy_op(op, user, token, run_id="r1", proxy_name=f"{user}.models")
    )
    assert (await client.post(f"/relay/plugin/{PLUGIN}", json=late)).json()[
        "reject"
    ] is False
    headers = as_user(users["contributor"])
    (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
    run, status, seen = (
        await session.execute(
            sa.select(
                ModelEndpoint.relay_run_id,
                ModelEndpoint.status,
                ModelEndpoint.last_seen_at,
            ).where(ModelEndpoint.endpoint_id == UUID(row["endpoint_id"]))
        )
    ).one()
    assert (run, status, seen) == ("r2", EndpointStatus.CONNECTED, bound[-1])


@pytest.mark.parametrize("op", ["Login", "Ping", "CloseProxy"])
async def test_every_writing_op_rereads_the_row_under_its_lock(
    client: httpx.AsyncClient, users: dict[str, str], session, op: str
) -> None:
    """Like a bind, a login, heartbeat or close decides on the row it locked, so a
    reconnect committed during its lookup is the one it sees."""
    user, token, _ = await _registered(client, users["contributor"])
    request = (
        _op("Login", user=user, metas={"token": token}, run_id="r1")
        if op == "Login"
        else _proxy_op(op, user, token, proxy_name=f"{user}.models")
    )
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        """Keep each SQL statement the operation sends."""
        statements.append(statement)

    engine = (await session.connection()).sync_engine
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        response = await client.post(f"/relay/plugin/{PLUGIN}", json=request)
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert response.json()["reject"] is False
    assert any("FROM model_endpoints" in s and "FOR UPDATE" in s for s in statements), (
        statements
    )
