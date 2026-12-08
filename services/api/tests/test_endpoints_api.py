"""Direct unit tests for the self-hosted endpoints HTTP router."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from uuid import UUID

import pytest
from endpoints_api_fakes import (
    _endpoint_row,
    _FakeSecrets,
    _FakeSession,
    _principal,
    _raise,
    _request,
    _ret,
    _services,
    _spy_endpoint_read,
)
from fastapi import HTTPException, status

from ge_api.db.tables import ModelEndpoint
from ge_api.routers import endpoints
from ge_api.schemas import (
    ConnectorDownload,
    EndpointCreate,
    EndpointUpdate,
)
from ge_api.services.endpoints import (
    EditSuperseded,
    EndpointForbidden,
    EndpointNotFound,
    EndpointRefused,
)
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus


async def test_update_user_endpoint_clears_key_and_detaches_failed_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clearing upstream_api_key with a failing current probe detaches stale routes."""
    endpoint_id = UUID(int=10)
    owned_row = _endpoint_row(endpoint_id=endpoint_id)
    updated_row = _endpoint_row(
        endpoint_id=endpoint_id,
        status_value=EndpointStatus.PENDING,
        upstream_key_secret_ref=None,
    )
    refreshed_row = _endpoint_row(
        endpoint_id=endpoint_id, status_value=EndpointStatus.DISCONNECTED
    )
    secrets = _FakeSecrets()
    session = _FakeSession()
    services = _services(secrets=secrets)
    transport = object()
    resolver = object()
    recorded: dict[str, object] = {}
    reads = _spy_endpoint_read(monkeypatch)

    async def fake_read(sess, *, endpoint_id: UUID, user_id: str) -> ModelEndpoint:
        """Record ownership lookup arguments and return *owned_row*."""
        recorded["read"] = (sess, endpoint_id, user_id)
        return owned_row

    async def fake_update(
        sess,
        sec,
        cfg,
        *,
        proxy,
        endpoint,
        label,
        public_url,
        upstream_api_key,
        clear_upstream_api_key,
    ):
        """Record forwarded update fields and return *updated_row*."""
        recorded["update"] = {
            "session": sess,
            "secrets": sec,
            "settings": cfg,
            "proxy": proxy,
            "endpoint": endpoint,
            "label": label,
            "public_url": public_url,
            "upstream_api_key": upstream_api_key,
            "clear_upstream_api_key": clear_upstream_api_key,
        }
        return updated_row, "old-up-ref", True

    def fake_snapshot(row: ModelEndpoint) -> str:
        """Verify snapshot captures *updated_row*."""
        assert row is updated_row
        return "snap-1"

    async def fake_refresh(
        sess, sec, cfg, proxy, row, *, transport, resolver, expected_routing
    ):
        """Record probe args and return a failing probe on *refreshed_row*."""
        del sess, sec, cfg, proxy
        recorded["refresh"] = {
            "row": row,
            "transport": transport,
            "resolver": resolver,
            "expected_routing": expected_routing,
        }
        return refreshed_row, SimpleNamespace(ok=False)

    async def fake_still_current(sess, row, installed) -> bool:
        """Record currency guard args and confirm current edit."""
        recorded["still_current"] = (sess, row, installed)
        return True

    async def fake_detach(sess, proxy, row, *, hidden_only: bool = False) -> None:
        """Record deployment detachment parameters."""
        recorded["detach"] = (sess, proxy, row, hidden_only)

    monkeypatch.setattr(endpoints, "read_endpoint", fake_read)
    monkeypatch.setattr(endpoints, "update_endpoint", fake_update)
    monkeypatch.setattr(endpoints, "routing_snapshot", fake_snapshot)
    monkeypatch.setattr(endpoints, "refresh_endpoint", fake_refresh)
    monkeypatch.setattr(endpoints, "edit_still_current", fake_still_current)
    monkeypatch.setattr(endpoints, "detach_stale_deployments", fake_detach)

    out = await endpoints.update_user_endpoint(
        endpoint_id,
        EndpointUpdate(upstream_api_key=None),
        _principal(),
        session,
        services,
        _request(endpoint_transport=transport, endpoint_resolver=resolver),
    )

    assert recorded["update"]["clear_upstream_api_key"] is True
    assert recorded["update"]["upstream_api_key"] is None
    assert secrets.deleted == ["old-up-ref"]
    assert session.events == ["commit"]
    assert recorded["refresh"] == {
        "row": updated_row,
        "transport": transport,
        "resolver": resolver,
        "expected_routing": "snap-1",
    }
    assert recorded["still_current"] == (session, refreshed_row, "snap-1")
    assert recorded["detach"] == (session, services.litellm_proxy, refreshed_row, False)
    assert [row for row, _ref, _out in reads] == [refreshed_row]
    assert out is reads[0][2]


async def test_create_user_endpoint_with_bundle_commits_and_builds_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Relay endpoint creation builds ConnectorRead and commits."""
    created_row = _endpoint_row(endpoint_id=UUID(int=20))
    bundle = SimpleNamespace(
        frpc_toml="serverAddr = 'relay.test'",
        relay_host="relay.test",
        relay_port=7000,
        assigned_port=19001,
        ca_pem="PEM-CA",
        ca_file_name="relay-ca.pem",
    )
    release = SimpleNamespace(
        version="0.99.0",
        assets={
            "linux-amd64": SimpleNamespace(
                platform="linux-amd64",
                url="https://dl.test/frpc-linux.tar.gz",
                sha256="deadbeef",
            )
        },
        binary_name=lambda platform: f"frpc-{platform}",
    )
    session = _FakeSession()
    services = _services()
    seen: dict[str, object] = {}
    reads = _spy_endpoint_read(monkeypatch)

    async def fake_create(
        sess,
        sec,
        cfg,
        *,
        proxy,
        user_id,
        label,
        access,
        local_port,
        public_url,
        upstream_api_key,
    ):
        """Record create_endpoint arguments and return *created_row* with *bundle*."""
        seen.update(
            {
                "sess": sess,
                "sec": sec,
                "cfg": cfg,
                "proxy": proxy,
                "user_id": user_id,
                "label": label,
                "access": access,
                "local_port": local_port,
                "public_url": public_url,
                "upstream_api_key": upstream_api_key,
            }
        )
        return created_row, bundle

    monkeypatch.setattr(endpoints, "create_endpoint", fake_create)
    monkeypatch.setattr(endpoints, "pinned_frp_release", lambda: release)
    monkeypatch.setattr(
        endpoints, "run_commands", lambda: {"linux": "./frpc -c frpc.toml"}
    )

    out = await endpoints.create_user_endpoint(
        EndpointCreate(
            label="Studio",
            access=EndpointAccess.RELAY,
            local_port=1234,
            upstream_api_key="tok-123",
        ),
        _principal("u-9"),
        session,
        services,
    )

    assert seen == {
        "sess": session,
        "sec": services.secrets,
        "cfg": services.settings,
        "proxy": services.litellm_proxy,
        "user_id": "u-9",
        "label": "Studio",
        "access": EndpointAccess.RELAY,
        "local_port": 1234,
        "public_url": None,
        "upstream_api_key": "tok-123",
    }
    assert session.events == ["commit"]
    assert [row for row, _ref, _out in reads] == [created_row]
    assert out.endpoint == reads[0][2]
    assert out.connector is not None
    assert out.connector.frpc_toml == "serverAddr = 'relay.test'"
    assert out.connector.run_commands == {"linux": "./frpc -c frpc.toml"}
    assert out.connector.relay_host == "relay.test"
    assert out.connector.relay_port == 7000
    assert out.connector.assigned_port == 19001
    assert out.connector.ca_pem == "PEM-CA"
    assert out.connector.ca_file_name == "relay-ca.pem"
    assert out.connector.frp_version == "0.99.0"
    assert out.connector.downloads == [
        ConnectorDownload(
            platform="linux-amd64",
            url="https://dl.test/frpc-linux.tar.gz",
            sha256="deadbeef",
            binary="frpc-linux-amd64",
        )
    ]


async def test_create_user_endpoint_without_bundle_returns_none_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Public URL endpoints return connector=None after committing."""
    created_row = _endpoint_row(
        access=EndpointAccess.PUBLIC_URL, public_url="https://llm.example.com"
    )
    session = _FakeSession()
    reads = _spy_endpoint_read(monkeypatch)
    monkeypatch.setattr(
        endpoints, "create_endpoint", lambda *a, **kw: _ret((created_row, None))
    )

    out = await endpoints.create_user_endpoint(
        EndpointCreate(
            label="Public",
            access=EndpointAccess.PUBLIC_URL,
            public_url="https://llm.example.com",
        ),
        _principal(),
        session,
        _services(),
    )

    assert session.events == ["commit"]
    assert out.connector is None
    assert [row for row, _ref, _out in reads] == [created_row]
    assert out.endpoint == reads[0][2]


async def test_create_user_endpoint_refused_returns_422_without_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EndpointRefused during create maps to HTTP 422 before committing."""
    session = _FakeSession()
    monkeypatch.setattr(
        endpoints,
        "create_endpoint",
        lambda *a, **kw: _raise(EndpointRefused("bad upstream host")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await endpoints.create_user_endpoint(
            EndpointCreate(access=EndpointAccess.RELAY, local_port=8000),
            _principal(),
            session,
            _services(),
        )

    assert exc_info.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert exc_info.value.detail == "bad upstream host"
    assert session.events == []


@pytest.mark.parametrize(
    "commit_exc",
    [RuntimeError("commit lost"), KeyboardInterrupt("interrupted")],
)
async def test_create_user_endpoint_commit_failure_logs_and_keeps_secret_refs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    commit_exc: BaseException,
) -> None:
    """An uncertain BaseException commit error logs both secret refs and re-raises."""
    created_row = _endpoint_row(
        endpoint_id=UUID(int=21),
        connector_secret_ref="conn-keep",
        upstream_key_secret_ref="up-keep",
    )
    secrets = _FakeSecrets()
    session = _FakeSession(commit_error=commit_exc)
    monkeypatch.setattr(
        endpoints, "create_endpoint", lambda *a, **kw: _ret((created_row, None))
    )

    with (
        caplog.at_level(logging.ERROR, logger=endpoints.logger.name),
        pytest.raises(type(commit_exc)),
    ):
        await endpoints.create_user_endpoint(
            EndpointCreate(access=EndpointAccess.RELAY, local_port=8000),
            _principal(),
            session,
            _services(secrets=secrets),
        )

    assert secrets.deleted == []
    assert "create commit failed" in caplog.text
    assert "conn-keep" in caplog.text
    assert "up-keep" in caplog.text


@pytest.mark.parametrize("include_revoked", [False, True])
async def test_list_user_endpoints_forwards_include_revoked(
    monkeypatch: pytest.MonkeyPatch,
    include_revoked: bool,
) -> None:
    """list_user_endpoints passes caller user_id and include_revoked filter."""
    rows = [
        _endpoint_row(endpoint_id=UUID(int=30)),
        _endpoint_row(endpoint_id=UUID(int=31)),
    ]
    seen: dict[str, object] = {}
    reads = _spy_endpoint_read(monkeypatch)

    async def fake_list(sess, *, user_id: str, include_revoked: bool):
        """Record list_endpoints args and return test rows."""
        seen.update(
            {"sess": sess, "user_id": user_id, "include_revoked": include_revoked}
        )
        return rows

    monkeypatch.setattr(endpoints, "list_endpoints", fake_list)
    session = _FakeSession()

    out = await endpoints.list_user_endpoints(
        _principal("u-list"), session, include_revoked=include_revoked
    )

    assert seen == {
        "sess": session,
        "user_id": "u-list",
        "include_revoked": include_revoked,
    }
    assert [row for row, _ref, _out in reads] == rows
    assert out == [item for _row, _ref, item in reads]


async def test_read_user_endpoint_and_ownership_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """read_user_endpoint serializes owned endpoints and maps 404/403."""
    endpoint_id = UUID(int=40)
    owned_row = _endpoint_row(endpoint_id=endpoint_id)
    reads = _spy_endpoint_read(monkeypatch)

    async def fake_read(sess, *, endpoint_id: UUID, user_id: str):
        """Return owned_row or raise NotFound/Forbidden by UUID."""
        del sess
        assert user_id == "u-own"
        if endpoint_id == UUID(int=40):
            return owned_row
        if endpoint_id == UUID(int=41):
            raise EndpointNotFound("missing")
        raise EndpointForbidden("other user")

    monkeypatch.setattr(endpoints, "read_endpoint", fake_read)

    out = await endpoints.read_user_endpoint(
        endpoint_id, _principal("u-own"), _FakeSession()
    )
    assert [row for row, _ref, _out in reads] == [owned_row]
    assert out is reads[0][2]

    for missing_id, code, detail in (
        (UUID(int=41), 404, "endpoint not found"),
        (UUID(int=42), 403, "that endpoint belongs to another user"),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await endpoints.read_user_endpoint(
                missing_id, _principal("u-own"), _FakeSession()
            )
        assert exc_info.value.status_code == code
        assert exc_info.value.detail == detail


async def test_update_user_endpoint_metadata_only_skips_probe_and_secret_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Metadata-only updates keep omitted fields as None and return without probing."""
    owned_row = _endpoint_row(endpoint_id=UUID(int=50), label="Old")
    updated_row = _endpoint_row(endpoint_id=UUID(int=50), label="New")
    secrets = _FakeSecrets()
    session = _FakeSession()
    seen: dict[str, object] = {}
    reads = _spy_endpoint_read(monkeypatch)

    monkeypatch.setattr(endpoints, "read_endpoint", lambda s, **kw: _ret(owned_row))

    async def fake_update(
        sess,
        sec,
        cfg,
        *,
        proxy,
        endpoint,
        label,
        public_url,
        upstream_api_key,
        clear_upstream_api_key,
    ):
        """Record forwarded update options and report routing_changed=False."""
        del sess, sec, cfg, proxy, endpoint
        seen.update(
            {
                "label": label,
                "public_url": public_url,
                "upstream_api_key": upstream_api_key,
                "clear_upstream_api_key": clear_upstream_api_key,
            }
        )
        return updated_row, None, False

    async def fail_refresh(*args, **kwargs):
        """Fail if refresh_endpoint runs when routing_changed is False."""
        raise AssertionError("refresh_endpoint must not run when routing_changed=False")

    monkeypatch.setattr(endpoints, "update_endpoint", fake_update)
    monkeypatch.setattr(endpoints, "refresh_endpoint", fail_refresh)

    out = await endpoints.update_user_endpoint(
        owned_row.endpoint_id,
        EndpointUpdate(label="New"),
        _principal(),
        session,
        _services(secrets=secrets),
        _request(),
    )

    assert seen == {
        "label": "New",
        "public_url": None,
        "upstream_api_key": None,
        "clear_upstream_api_key": False,
    }
    assert session.events == ["commit"]
    assert secrets.deleted == []
    assert [row for row, _ref, _out in reads] == [updated_row]
    assert out is reads[0][2]


async def test_update_user_endpoint_new_key_healthy_probe_skips_detach(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """New key forwards cleanly, tolerates delete errors, and skips detach on ok."""
    owned_row = _endpoint_row(
        endpoint_id=UUID(int=51), access=EndpointAccess.PUBLIC_URL
    )
    updated_row = _endpoint_row(
        endpoint_id=UUID(int=51), access=EndpointAccess.PUBLIC_URL
    )
    refreshed_row = _endpoint_row(
        endpoint_id=UUID(int=51),
        access=EndpointAccess.PUBLIC_URL,
        status_value=EndpointStatus.DISCONNECTED,
    )
    secrets = _FakeSecrets(fail_refs={"old-fail-ref"})
    session = _FakeSession()
    seen: dict[str, object] = {}
    reads = _spy_endpoint_read(monkeypatch)

    monkeypatch.setattr(endpoints, "read_endpoint", lambda s, **kw: _ret(owned_row))

    async def fake_update(
        sess,
        sec,
        cfg,
        *,
        proxy,
        endpoint,
        label,
        public_url,
        upstream_api_key,
        clear_upstream_api_key,
    ):
        """Record forwarded fields and return an old secret ref that fails delete."""
        del sess, sec, cfg, proxy, endpoint
        seen["update"] = (label, public_url, upstream_api_key, clear_upstream_api_key)
        return updated_row, "old-fail-ref", True

    async def fail_detach(*args, **kwargs):
        """Fail if stale detach runs on a healthy probe result."""
        raise AssertionError("unexpected detach")

    monkeypatch.setattr(endpoints, "update_endpoint", fake_update)
    monkeypatch.setattr(endpoints, "routing_snapshot", lambda row: "snap")
    monkeypatch.setattr(
        endpoints,
        "refresh_endpoint",
        lambda *a, **kw: _ret((refreshed_row, SimpleNamespace(ok=True))),
    )
    monkeypatch.setattr(endpoints, "detach_stale_deployments", fail_detach)

    with caplog.at_level(logging.ERROR, logger=endpoints.logger.name):
        out = await endpoints.update_user_endpoint(
            owned_row.endpoint_id,
            EndpointUpdate(
                public_url="https://new.example.com", upstream_api_key="new-secret"
            ),
            _principal(),
            session,
            _services(secrets=secrets),
            _request(),
        )

    assert seen["update"] == (None, "https://new.example.com", "new-secret", False)
    assert "secret cleanup pending for old-fail-ref" in caplog.text
    assert session.events == ["commit"]
    assert [row for row, _ref, _out in reads] == [refreshed_row]
    assert out is reads[0][2]


async def test_update_user_endpoint_refused_before_commit_rolls_back_with_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EndpointRefused in update_endpoint rolls back and raises 409."""
    owned_row = _endpoint_row(endpoint_id=UUID(int=52))
    session = _FakeSession()
    monkeypatch.setattr(endpoints, "read_endpoint", lambda s, **kw: _ret(owned_row))
    monkeypatch.setattr(
        endpoints,
        "update_endpoint",
        lambda *a, **kw: _raise(EndpointRefused("invalid url")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await endpoints.update_user_endpoint(
            owned_row.endpoint_id,
            EndpointUpdate(label="Nope"),
            _principal(),
            session,
            _services(),
            _request(),
        )

    assert exc_info.value.status_code == status.HTTP_409_CONFLICT
    assert exc_info.value.detail == "invalid url"
    assert session.events == ["rollback"]


async def test_update_user_endpoint_superseded_persists_partial_without_recheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EditSuperseded persists partial state and skips currency/detach checks."""
    owned_row = _endpoint_row(endpoint_id=UUID(int=53))
    updated_row = _endpoint_row(
        endpoint_id=UUID(int=53), status_value=EndpointStatus.PENDING
    )
    session = _FakeSession()
    reads = _spy_endpoint_read(monkeypatch)

    async def fail_current(*args, **kwargs):
        """Fail if edit_still_current runs on EditSuperseded."""
        raise AssertionError("edit_still_current must not run on EditSuperseded")

    async def fail_detach(*args, **kwargs):
        """Fail if detach_stale_deployments runs on EditSuperseded."""
        raise AssertionError("detach_stale_deployments must not run on EditSuperseded")

    monkeypatch.setattr(endpoints, "read_endpoint", lambda s, **kw: _ret(owned_row))
    monkeypatch.setattr(
        endpoints, "update_endpoint", lambda *a, **kw: _ret((updated_row, None, True))
    )
    monkeypatch.setattr(endpoints, "routing_snapshot", lambda row: "snap-race")
    monkeypatch.setattr(
        endpoints, "refresh_endpoint", lambda *a, **kw: _raise(EditSuperseded("newer"))
    )
    monkeypatch.setattr(endpoints, "edit_still_current", fail_current)
    monkeypatch.setattr(endpoints, "detach_stale_deployments", fail_detach)

    out = await endpoints.update_user_endpoint(
        owned_row.endpoint_id,
        EndpointUpdate(public_url="https://race.example.com"),
        _principal(),
        session,
        _services(),
        _request(),
    )

    assert session.events == ["commit", "commit"]
    assert [row for row, _ref, _out in reads] == [updated_row]
    assert out is reads[0][2]


@pytest.mark.parametrize(
    ("outcome", "still_current", "expect_detach_hidden"),
    [
        ("refused", True, True),
        ("refused", False, None),
        ("probe_failed", False, None),
    ],
)
async def test_update_user_endpoint_refresh_races_and_partial_commits(
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    still_current: bool,
    expect_detach_hidden: bool | None,
) -> None:
    """EndpointRefused/stale probe persist partial state and conditionally detach."""
    owned_row = _endpoint_row(endpoint_id=UUID(int=54))
    updated_row = _endpoint_row(
        endpoint_id=UUID(int=54), status_value=EndpointStatus.PENDING
    )
    refreshed_row = _endpoint_row(
        endpoint_id=UUID(int=54), status_value=EndpointStatus.DISCONNECTED
    )
    session = _FakeSession()
    detaches: list[tuple[ModelEndpoint, bool]] = []
    reads = _spy_endpoint_read(monkeypatch)

    monkeypatch.setattr(endpoints, "read_endpoint", lambda s, **kw: _ret(owned_row))
    monkeypatch.setattr(
        endpoints, "update_endpoint", lambda *a, **kw: _ret((updated_row, None, True))
    )
    monkeypatch.setattr(endpoints, "routing_snapshot", lambda row: "snap-race")

    async def fake_refresh(*args, **kwargs):
        """Raise EndpointRefused or return ok=False per case."""
        del args, kwargs
        if outcome == "refused":
            raise EndpointRefused("gateway down")
        return refreshed_row, SimpleNamespace(ok=False)

    async def fake_current(sess, row, snap) -> bool:
        """Verify expected row/snapshot arguments and return *still_current*."""
        assert sess is session and snap == "snap-race"
        expected_row = refreshed_row if outcome == "probe_failed" else updated_row
        assert row is expected_row
        return still_current

    async def fake_detach(sess, proxy, row, *, hidden_only: bool = False) -> None:
        """Record detachment call and hidden_only flag."""
        del sess, proxy
        detaches.append((row, hidden_only))

    monkeypatch.setattr(endpoints, "refresh_endpoint", fake_refresh)
    monkeypatch.setattr(endpoints, "edit_still_current", fake_current)
    monkeypatch.setattr(endpoints, "detach_stale_deployments", fake_detach)

    out = await endpoints.update_user_endpoint(
        owned_row.endpoint_id,
        EndpointUpdate(public_url="https://race.example.com"),
        _principal(),
        session,
        _services(),
        _request(),
    )

    if outcome == "probe_failed":
        assert session.events == ["commit"]
        assert [row for row, _ref, _out in reads] == [refreshed_row]
    else:
        assert session.events == ["commit", "commit"]
        assert [row for row, _ref, _out in reads] == [updated_row]
    assert out is reads[0][2]
    assert detaches == (
        [] if expect_detach_hidden is None else [(updated_row, expect_detach_hidden)]
    )


@pytest.mark.parametrize("has_studio_loads", [True, False])
async def test_revoke_user_endpoint_evicts_commits_and_destroys_secrets(
    monkeypatch: pytest.MonkeyPatch,
    has_studio_loads: bool,
) -> None:
    """Revoke serializes pre-destroy row, evicts studio load, commits, and wipes."""
    owned_row = _endpoint_row(endpoint_id=UUID(int=60))
    revoked_row = _endpoint_row(
        endpoint_id=UUID(int=60), status_value=EndpointStatus.REVOKED
    )
    studio_loads = {"job-1": object()} if has_studio_loads else None
    session = _FakeSession()
    services = _services()
    steps: list[str] = []
    reads = _spy_endpoint_read(monkeypatch)

    monkeypatch.setattr(endpoints, "read_endpoint", lambda s, **kw: _ret(owned_row))
    monkeypatch.setattr(
        endpoints, "revoke_endpoint", lambda *a, **kw: _ret(revoked_row)
    )

    async def fake_evict(sess, loads, eid: UUID) -> None:
        """Verify studio_loads dict lookup and pre-commit eviction order."""
        assert sess is session
        assert session.events == []
        assert eid == owned_row.endpoint_id
        assert loads == (studio_loads if has_studio_loads else {})
        steps.append("evict")

    async def fake_destroy(store, endpoint: ModelEndpoint) -> None:
        """Assert first commit already ran before destroying secrets."""
        assert session.events == ["commit"]
        assert store is services.secrets and endpoint is revoked_row
        revoked_row.upstream_key_secret_ref = None
        steps.append("destroy")

    monkeypatch.setattr(endpoints, "evict_job", fake_evict)
    monkeypatch.setattr(endpoints, "destroy_endpoint_secrets", fake_destroy)

    req = _request(studio_loads=studio_loads) if has_studio_loads else _request()
    out = await endpoints.revoke_user_endpoint(
        owned_row.endpoint_id, _principal(), session, services, req
    )

    assert steps == ["evict", "destroy"]
    assert session.events == ["commit", "commit"]
    assert reads == [(revoked_row, "secret-up", out)]
    assert out.has_upstream_key is True
    assert revoked_row.upstream_key_secret_ref is None


async def test_revoke_user_endpoint_refused_persists_partial_and_secret_error_logs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Revoke refusal partial-commits and maps 409; secret errors log safely."""
    owned_row = _endpoint_row(endpoint_id=UUID(int=61))
    revoked_row = _endpoint_row(
        endpoint_id=UUID(int=61), status_value=EndpointStatus.REVOKED
    )
    session_refused = _FakeSession()
    monkeypatch.setattr(endpoints, "read_endpoint", lambda s, **kw: _ret(owned_row))
    monkeypatch.setattr(
        endpoints,
        "revoke_endpoint",
        lambda *a, **kw: _raise(EndpointRefused("busy")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await endpoints.revoke_user_endpoint(
            owned_row.endpoint_id,
            _principal(),
            session_refused,
            _services(),
            _request(),
        )
    assert exc_info.value.status_code == status.HTTP_409_CONFLICT
    assert session_refused.events == ["commit"]

    session_ok = _FakeSession()
    reads = _spy_endpoint_read(monkeypatch)
    monkeypatch.setattr(
        endpoints, "revoke_endpoint", lambda *a, **kw: _ret(revoked_row)
    )
    monkeypatch.setattr(endpoints, "evict_job", lambda *a, **kw: _ret(None))
    monkeypatch.setattr(
        endpoints,
        "destroy_endpoint_secrets",
        lambda *a, **kw: _raise(RuntimeError("vault down")),
    )
    revoked_row.connector_secret_ref = None
    revoked_row.upstream_key_secret_ref = "up-left"
    handed_over: list[str] = []
    monkeypatch.setattr(endpoints, "start_gateway_cleanup", handed_over.extend)

    with caplog.at_level(logging.ERROR, logger=endpoints.logger.name):
        out = await endpoints.revoke_user_endpoint(
            owned_row.endpoint_id, _principal(), session_ok, _services(), _request()
        )

    assert [row for row, _ref, _out in reads] == [revoked_row]
    assert out is reads[0][2]
    assert session_ok.events == ["commit"]
    assert "secret cleanup pending" in caplog.text
    assert handed_over == ["up-left"]


async def test_refresh_user_endpoint_success_and_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """refresh_user_endpoint forwards transport/resolver and partial-commits on 409."""
    owned_row = _endpoint_row(endpoint_id=UUID(int=70))
    refreshed_row = _endpoint_row(
        endpoint_id=UUID(int=70), status_value=EndpointStatus.DISCONNECTED
    )
    transport = object()
    resolver = object()
    seen: dict[str, object] = {}
    reads = _spy_endpoint_read(monkeypatch)

    monkeypatch.setattr(endpoints, "read_endpoint", lambda s, **kw: _ret(owned_row))

    async def fake_refresh(sess, sec, cfg, proxy, row, *, transport, resolver):
        """Record probe transport/resolver and return *refreshed_row*."""
        del sess, sec, cfg, proxy, row
        seen.update({"transport": transport, "resolver": resolver})
        return refreshed_row, SimpleNamespace(ok=True)

    monkeypatch.setattr(endpoints, "refresh_endpoint", fake_refresh)
    out = await endpoints.refresh_user_endpoint(
        owned_row.endpoint_id,
        _principal(),
        _FakeSession(),
        _services(),
        _request(endpoint_transport=transport, endpoint_resolver=resolver),
    )
    assert seen == {"transport": transport, "resolver": resolver}
    assert [row for row, _ref, _out in reads] == [refreshed_row]
    assert out is reads[0][2]

    session_refused = _FakeSession()
    monkeypatch.setattr(
        endpoints,
        "refresh_endpoint",
        lambda *a, **kw: _raise(EndpointRefused("probe refused")),
    )
    with pytest.raises(HTTPException) as exc_info:
        await endpoints.refresh_user_endpoint(
            owned_row.endpoint_id,
            _principal(),
            session_refused,
            _services(),
            _request(),
        )
    assert exc_info.value.status_code == status.HTTP_409_CONFLICT
    assert session_refused.events == ["commit"]
