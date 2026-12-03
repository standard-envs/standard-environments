"""Direct unit tests for the self-hosted endpoints HTTP router."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException, status
from starlette.requests import Request

from ge_api.db.tables import EndpointModel, ModelEndpoint
from ge_api.routers import endpoints
from ge_api.schemas import (
    EndpointCreate,
    EndpointModelDeclare,
    EndpointModelSamplingSet,
    EndpointUpdate,
)
from ge_api.services.endpoint_reads import endpoint_model_read, endpoint_read
from ge_api.services.endpoints import (
    EditSuperseded,
    EndpointForbidden,
    EndpointNotFound,
    EndpointRefused,
)
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus
from ge_core.ports.identity import Principal, Role


class _FakeSession:
    """In-memory AsyncSession recording commit/rollback order and failures."""

    def __init__(self, *, commit_error: BaseException | None = None) -> None:
        self.events: list[str] = []
        self._commit_error = commit_error

    async def commit(self) -> None:
        """Record commit or raise the injected failure."""
        self.events.append("commit")
        if self._commit_error is not None:
            raise self._commit_error

    async def rollback(self) -> None:
        """Record rollback."""
        self.events.append("rollback")


class _FakeSecrets:
    """In-memory secret store recording deletions and optional delete errors."""

    def __init__(self, *, fail_refs: set[str] | None = None) -> None:
        self.deleted: list[str] = []
        self._fail_refs = fail_refs or set()

    async def delete(self, ref: str) -> None:
        """Delete a secret ref or fail for configured sentinel refs."""
        if ref in self._fail_refs:
            raise RuntimeError(f"boom deleting {ref}")
        self.deleted.append(ref)


def _principal(user_id: str = "contrib-1") -> Principal:
    """Return a contributor principal for router handler calls."""
    return Principal(user_id=user_id, role=Role.CONTRIBUTOR)


def _request(**state: object) -> Request:
    """Build a minimal Starlette Request whose app.state exposes *state*."""
    app = SimpleNamespace(state=SimpleNamespace(**state))
    return Request({"type": "http", "app": app})


def _services(
    *,
    secrets: _FakeSecrets | None = None,
    proxy: object | None = None,
    settings: object | None = None,
) -> SimpleNamespace:
    """Build a lightweight CoreServices stand-in with only endpoint-relevant attrs."""
    return SimpleNamespace(
        secrets=secrets or _FakeSecrets(),
        settings=settings or SimpleNamespace(name="cfg"),
        litellm_proxy=proxy or SimpleNamespace(base_url="http://proxy.test"),
    )


def _endpoint_row(
    *,
    endpoint_id: UUID | None = None,
    user_id: str = "contrib-1",
    label: str = "Local Box",
    access: EndpointAccess = EndpointAccess.RELAY,
    status_value: EndpointStatus = EndpointStatus.CONNECTED,
    public_url: str | None = None,
    connector_secret_ref: str | None = "secret-conn",
    upstream_key_secret_ref: str | None = "secret-up",
) -> ModelEndpoint:
    """Build a detached ModelEndpoint ORM row without database state."""
    return ModelEndpoint(
        endpoint_id=endpoint_id or uuid4(),
        user_id=user_id,
        label=label,
        access=access,
        public_url=public_url,
        status=status_value,
        created_at=datetime(2026, 11, 1, tzinfo=UTC),
        last_seen_at=datetime(2026, 11, 1, 1, tzinfo=UTC),
        anthropic_dialect=False,
        connector_secret_ref=connector_secret_ref,
        upstream_key_secret_ref=upstream_key_secret_ref,
        models=[],
        slot=None,
    )


def _model_row(endpoint: ModelEndpoint, *, alias: str = "sh-model") -> EndpointModel:
    """Build a detached EndpointModel ORM row attached to *endpoint*."""
    row = EndpointModel(
        model_id="qwen-coder",
        display_name="Qwen Coder",
        gateway_alias=alias,
        seen_at=endpoint.created_at,
        loaded=True,
        quantization_unrecognized=True,
    )
    endpoint.models = [row]
    return row


async def test_update_user_endpoint_clears_key_and_detaches_failed_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clearing upstream_api_key with a failing current probe detaches stale routes."""
    endpoint_id = UUID(int=10)
    owned_row = _endpoint_row(
        endpoint_id=endpoint_id, status_value=EndpointStatus.CONNECTED
    )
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

    async def fake_read(sess, *, endpoint_id: UUID, user_id: str) -> ModelEndpoint:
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
        assert row is updated_row
        return "snap-1"

    async def fake_refresh(
        sess, sec, cfg, proxy, row, *, transport, resolver, expected_routing
    ):
        recorded["refresh"] = {
            "row": row,
            "transport": transport,
            "resolver": resolver,
            "expected_routing": expected_routing,
        }
        return refreshed_row, SimpleNamespace(ok=False)

    async def fake_still_current(sess, row, installed) -> bool:
        recorded["still_current"] = (sess, row, installed)
        return True

    async def fake_detach(sess, proxy, row, *, hidden_only: bool = False) -> None:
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
    assert recorded["refresh"]["row"] is updated_row
    assert recorded["refresh"]["expected_routing"] == "snap-1"
    assert recorded["refresh"]["transport"] is transport
    assert recorded["refresh"]["resolver"] is resolver
    assert recorded["detach"] == (session, services.litellm_proxy, refreshed_row, False)
    assert out == endpoint_read(refreshed_row)
    assert out != endpoint_read(updated_row)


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
    release = endpoints.pinned_frp_release()
    session = _FakeSession()
    services = _services()
    seen: dict[str, object] = {}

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
    assert out.endpoint == endpoint_read(created_row)
    assert out.connector is not None
    assert out.connector.frpc_toml == bundle.frpc_toml
    assert out.connector.run_commands == dict(endpoints.run_commands())
    assert out.connector.relay_host == bundle.relay_host
    assert out.connector.relay_port == bundle.relay_port
    assert out.connector.assigned_port == bundle.assigned_port
    assert out.connector.ca_pem == bundle.ca_pem
    assert out.connector.ca_file_name == bundle.ca_file_name
    assert out.connector.frp_version == release.version
    expected_downloads = [
        (asset.platform, asset.url, asset.sha256, release.binary_name(asset.platform))
        for asset in release.assets.values()
    ]
    actual_downloads = [
        (d.platform, d.url, d.sha256, d.binary) for d in out.connector.downloads
    ]
    assert actual_downloads == expected_downloads


async def test_create_user_endpoint_without_bundle_returns_none_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Public URL endpoints return connector=None after committing."""
    created_row = _endpoint_row(
        access=EndpointAccess.PUBLIC_URL, public_url="https://llm.example.com"
    )
    session = _FakeSession()

    async def fake_create(*args, **kwargs):
        del args, kwargs
        return created_row, None

    monkeypatch.setattr(endpoints, "create_endpoint", fake_create)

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
    assert out.endpoint == endpoint_read(created_row)


async def test_create_user_endpoint_refused_returns_422_without_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EndpointRefused during create maps to HTTP 422 before committing."""
    session = _FakeSession()

    async def fake_create(*args, **kwargs):
        del args, kwargs
        raise EndpointRefused("bad upstream host")

    monkeypatch.setattr(endpoints, "create_endpoint", fake_create)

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

    async def fake_create(*args, **kwargs):
        del args, kwargs
        return created_row, None

    monkeypatch.setattr(endpoints, "create_endpoint", fake_create)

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
    """list_user_endpoints passes the caller user_id and include_revoked filter."""
    rows = [
        _endpoint_row(endpoint_id=UUID(int=30)),
        _endpoint_row(endpoint_id=UUID(int=31)),
    ]
    seen: dict[str, object] = {}

    async def fake_list(sess, *, user_id: str, include_revoked: bool):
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
    assert out == [endpoint_read(row) for row in rows]


async def test_read_user_endpoint_and_ownership_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """read_user_endpoint serializes owned endpoints and maps 404/403."""
    endpoint_id = UUID(int=40)
    owned_row = _endpoint_row(endpoint_id=endpoint_id)

    async def fake_read(sess, *, endpoint_id: UUID, user_id: str):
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
    assert out == endpoint_read(owned_row)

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
    assert out == endpoint_read(updated_row)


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
        del sess, sec, cfg, proxy, endpoint
        seen["update"] = (label, public_url, upstream_api_key, clear_upstream_api_key)
        return updated_row, "old-fail-ref", True

    monkeypatch.setattr(endpoints, "update_endpoint", fake_update)
    monkeypatch.setattr(endpoints, "routing_snapshot", lambda row: "snap")
    monkeypatch.setattr(
        endpoints,
        "refresh_endpoint",
        lambda *a, **kw: _ret((refreshed_row, SimpleNamespace(ok=True))),
    )
    monkeypatch.setattr(
        endpoints,
        "detach_stale_deployments",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("unexpected detach")),
    )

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
    assert out == endpoint_read(refreshed_row)


async def test_update_user_endpoint_refused_before_commit_rolls_back_with_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EndpointRefused in update_endpoint rolls back and raises 409."""
    owned_row = _endpoint_row(endpoint_id=UUID(int=52))
    session = _FakeSession()
    monkeypatch.setattr(endpoints, "read_endpoint", lambda s, **kw: _ret(owned_row))

    async def fail_update(*args, **kwargs):
        del args, kwargs
        raise EndpointRefused("invalid url")

    monkeypatch.setattr(endpoints, "update_endpoint", fail_update)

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


@pytest.mark.parametrize(
    ("outcome", "still_current", "expect_detach_hidden"),
    [
        ("superseded", True, None),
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
    """EditSuperseded/EndpointRefused/stale probe persist partial state cleanly."""
    owned_row = _endpoint_row(endpoint_id=UUID(int=53))
    updated_row = _endpoint_row(
        endpoint_id=UUID(int=53), status_value=EndpointStatus.PENDING
    )
    refreshed_row = _endpoint_row(
        endpoint_id=UUID(int=53), status_value=EndpointStatus.DISCONNECTED
    )
    session = _FakeSession()
    detaches: list[tuple[ModelEndpoint, bool]] = []

    monkeypatch.setattr(endpoints, "read_endpoint", lambda s, **kw: _ret(owned_row))
    monkeypatch.setattr(
        endpoints, "update_endpoint", lambda *a, **kw: _ret((updated_row, None, True))
    )
    monkeypatch.setattr(endpoints, "routing_snapshot", lambda row: "snap-race")

    async def fake_refresh(*args, **kwargs):
        del args, kwargs
        if outcome == "superseded":
            raise EditSuperseded("newer edit")
        if outcome == "refused":
            raise EndpointRefused("gateway down")
        return refreshed_row, SimpleNamespace(ok=False)

    async def fake_current(sess, row, snap) -> bool:
        assert sess is session and snap == "snap-race"
        expected_row = refreshed_row if outcome == "probe_failed" else updated_row
        assert row is expected_row
        return still_current

    async def fake_detach(sess, proxy, row, *, hidden_only: bool = False) -> None:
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
        assert out == endpoint_read(refreshed_row)
    else:
        assert session.events == ["commit", "commit"]
        assert out == endpoint_read(updated_row)
    if expect_detach_hidden is None:
        assert detaches == []
    else:
        assert detaches == [(updated_row, expect_detach_hidden)]


@pytest.mark.parametrize("has_studio_loads", [True, False])
async def test_revoke_user_endpoint_evicts_commits_and_destroys_secrets(
    monkeypatch: pytest.MonkeyPatch,
    has_studio_loads: bool,
) -> None:
    """Revoke reads revoked row, evicts studio load, commits, and destroys secrets."""
    owned_row = _endpoint_row(endpoint_id=UUID(int=60))
    revoked_row = _endpoint_row(
        endpoint_id=UUID(int=60), status_value=EndpointStatus.REVOKED
    )
    studio_loads = {"job-1": object()} if has_studio_loads else None
    session = _FakeSession()
    services = _services()
    steps: list[str] = []

    monkeypatch.setattr(endpoints, "read_endpoint", lambda s, **kw: _ret(owned_row))
    monkeypatch.setattr(
        endpoints, "revoke_endpoint", lambda *a, **kw: _ret(revoked_row)
    )

    async def fake_evict(sess, loads, eid: UUID) -> None:
        assert sess is session
        assert eid == owned_row.endpoint_id
        assert loads == (studio_loads if has_studio_loads else {})
        steps.append("evict")

    expected_before_destroy = endpoint_read(revoked_row)

    async def fake_destroy(store, endpoint: ModelEndpoint) -> None:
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
    assert out == expected_before_destroy
    assert out != endpoint_read(revoked_row)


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
    monkeypatch.setattr(
        endpoints, "revoke_endpoint", lambda *a, **kw: _ret(revoked_row)
    )
    monkeypatch.setattr(endpoints, "evict_job", lambda *a, **kw: _ret(None))
    monkeypatch.setattr(
        endpoints,
        "destroy_endpoint_secrets",
        lambda *a, **kw: _raise(RuntimeError("vault down")),
    )

    with caplog.at_level(logging.ERROR, logger=endpoints.logger.name):
        out = await endpoints.revoke_user_endpoint(
            owned_row.endpoint_id, _principal(), session_ok, _services(), _request()
        )

    assert out == endpoint_read(revoked_row)
    assert session_ok.events == ["commit"]
    assert "secret cleanup pending" in caplog.text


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

    monkeypatch.setattr(endpoints, "read_endpoint", lambda s, **kw: _ret(owned_row))

    async def fake_refresh(sess, sec, cfg, proxy, row, *, transport, resolver):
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
    assert out == endpoint_read(refreshed_row)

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


async def test_declare_user_endpoint_model_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """declare_user_endpoint_model commits on success and maps 404/409."""
    endpoint = _endpoint_row(endpoint_id=UUID(int=80))
    model = _model_row(endpoint)
    session = _FakeSession()

    monkeypatch.setattr(endpoints, "read_endpoint", lambda s, **kw: _ret(endpoint))
    monkeypatch.setattr(
        endpoints, "declare_model_quantization", lambda *a, **kw: _ret(model)
    )

    out = await endpoints.declare_user_endpoint_model(
        endpoint.endpoint_id,
        model.gateway_alias,
        EndpointModelDeclare(declared_quantization="Q4_K_M"),
        _principal(),
        session,
    )
    assert session.events == ["commit"]
    assert out == endpoint_model_read(model, endpoint)

    for err, expected_code, expected_detail in (
        (EndpointNotFound("missing"), 404, "model not found"),
        (EndpointRefused("already known"), 409, "already known"),
    ):
        err_session = _FakeSession()
        monkeypatch.setattr(
            endpoints,
            "declare_model_quantization",
            lambda *a, _err=err, **kw: _raise(_err),
        )
        with pytest.raises(HTTPException) as exc_info:
            await endpoints.declare_user_endpoint_model(
                endpoint.endpoint_id,
                model.gateway_alias,
                EndpointModelDeclare(declared_quantization=None),
                _principal(),
                err_session,
            )
        assert exc_info.value.status_code == expected_code
        assert exc_info.value.detail == expected_detail
        assert err_session.events == []


async def test_set_user_endpoint_model_sampling_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """set_user_endpoint_model_sampling commits on success, 404/409 on failure."""
    endpoint = _endpoint_row(endpoint_id=UUID(int=90))
    model = _model_row(endpoint)
    resolver = object()
    seen: dict[str, object] = {}
    session = _FakeSession()

    monkeypatch.setattr(endpoints, "read_endpoint", lambda s, **kw: _ret(endpoint))

    async def fake_set(sess, sec, cfg, proxy, ep, *, gateway_alias, sampling, resolver):
        del sess, sec, cfg, proxy, ep
        seen.update(
            {"alias": gateway_alias, "sampling": sampling, "resolver": resolver}
        )
        return model

    monkeypatch.setattr(endpoints, "set_model_sampling", fake_set)
    body = EndpointModelSamplingSet(sampling={"temperature": 0.4})

    out = await endpoints.set_user_endpoint_model_sampling(
        endpoint.endpoint_id,
        model.gateway_alias,
        body,
        _request(endpoint_resolver=resolver),
        _principal(),
        session,
        _services(),
    )
    assert seen == {
        "alias": model.gateway_alias,
        "sampling": body.values(),
        "resolver": resolver,
    }
    assert session.events == ["commit"]
    assert out == endpoint_model_read(model, endpoint)

    for err, expected_code, expected_events in (
        (EndpointNotFound("missing"), 404, []),
        (EndpointRefused("rejected"), 409, ["commit"]),
    ):
        err_session = _FakeSession()
        monkeypatch.setattr(
            endpoints,
            "set_model_sampling",
            lambda *a, _err=err, **kw: _raise(_err),
        )
        with pytest.raises(HTTPException) as exc_info:
            await endpoints.set_user_endpoint_model_sampling(
                endpoint.endpoint_id,
                model.gateway_alias,
                body,
                _request(),
                _principal(),
                err_session,
                _services(),
            )
        assert exc_info.value.status_code == expected_code
        assert err_session.events == expected_events


async def test_certify_user_endpoint_judge_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """certify_user_endpoint_judge forwards judge_transport and maps 404/409."""
    endpoint = _endpoint_row(endpoint_id=UUID(int=100))
    model = _model_row(endpoint)
    judge_transport = object()
    seen: dict[str, object] = {}

    monkeypatch.setattr(endpoints, "read_endpoint", lambda s, **kw: _ret(endpoint))

    async def fake_certify(sess, proxy, ep, *, gateway_alias_value, transport):
        del sess, proxy, ep
        seen.update({"alias": gateway_alias_value, "transport": transport})
        return model, SimpleNamespace(ok=True)

    monkeypatch.setattr(endpoints, "certify_endpoint_judge", fake_certify)

    out = await endpoints.certify_user_endpoint_judge(
        endpoint.endpoint_id,
        model.gateway_alias,
        _principal(),
        _FakeSession(),
        _services(),
        _request(judge_transport=judge_transport),
    )
    assert seen == {"alias": model.gateway_alias, "transport": judge_transport}
    assert out == endpoint_model_read(model, endpoint)

    for err, expected_code, expected_detail in (
        (EndpointNotFound("missing"), 404, "model not found"),
        (EndpointRefused("bad judge"), 409, "bad judge"),
    ):
        monkeypatch.setattr(
            endpoints,
            "certify_endpoint_judge",
            lambda *a, _err=err, **kw: _raise(_err),
        )
        with pytest.raises(HTTPException) as exc_info:
            await endpoints.certify_user_endpoint_judge(
                endpoint.endpoint_id,
                model.gateway_alias,
                _principal(),
                _FakeSession(),
                _services(),
                _request(),
            )
        assert exc_info.value.status_code == expected_code
        assert exc_info.value.detail == expected_detail


async def _ret(value):
    """Awaitable helper returning *value* for terse monkeypatches."""
    return value


async def _raise(exc: BaseException):
    """Awaitable helper raising *exc* for terse monkeypatches."""
    raise exc
