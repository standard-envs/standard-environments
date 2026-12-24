"""Workflow-mapped SE API keys: ownership checks, listing, and ON DELETE SET NULL."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.schema import CreateIndex, CreateTable

from ge_api import deps
from ge_api.db.tables.identity import ApiKey, ApiKeyEvent
from ge_api.routers import settings as settings_router
from ge_api.services import api_keys as api_key_service
from ge_core.ports.identity import Principal, Role

OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
ADMIN_OWNER = Principal(user_id="admin-owner", role=Role.ADMIN)
SHAREE = Principal(user_id="sharee", role=Role.CONTRIBUTOR)
STRANGER = Principal(user_id="stranger", role=Role.CONTRIBUTOR)
WORKFLOW_ID = UUID("11111111-1111-1111-1111-111111111111")
OTHER_WORKFLOW_ID = UUID("22222222-2222-2222-2222-222222222222")
NOW = datetime(2026, 12, 22, 1, 0, tzinfo=UTC)


def _sql(statement: sa.ClauseElement) -> str:
    """Compile a SQLAlchemy clause for Postgres with literal binds."""
    compiled = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    return " ".join(str(compiled).split())


def _key(
    prefix: str,
    *,
    user_id: str = OWNER.user_id,
    label: str = "laptop",
    workflow_id: UUID | None = WORKFLOW_ID,
) -> ApiKey:
    """Build an ApiKey row matching table constraints without a database."""
    return ApiKey(
        prefix=prefix,
        user_id=user_id,
        workflow_id=workflow_id,
        salt="0" * 32,
        key_hash="1" * 64,
        label=label,
        created_at=NOW,
        last_used_at=None,
        expires_at=NOW + timedelta(days=90),
        revoked_at=None,
    )


def _services() -> SimpleNamespace:
    """Minimal CoreServices stub for settings and trace key routes."""
    return SimpleNamespace(
        settings=SimpleNamespace(
            identity=SimpleNamespace(api_key_prefix="ge-sk-"),
            cheaperinference_byok_enabled=False,
            public_gateway_url=None,
        ),
        gateway_route_lifecycle=None,
        runner=None,
        runners={},
    )


def _app(
    principal: Principal,
    session: AsyncMock,
    *,
    durable_keys: bool = True,
) -> FastAPI:
    """Mount the settings router with overridden auth and mocked session."""
    app = FastAPI()
    app.state.services = _services()
    app.include_router(settings_router.router)
    app.dependency_overrides[deps.get_current_user] = lambda: principal
    app.dependency_overrides[deps.get_session] = lambda: session
    app.dependency_overrides[deps.get_services] = _services
    app.dependency_overrides[deps.durable_keys_accepted] = lambda: durable_keys
    return app


def _client(app: FastAPI) -> httpx.AsyncClient:
    """In-process HTTP client against the mounted test application."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


def _mock_session_for_issue(
    *,
    folder_found: bool,
    recent_count: int = 0,
) -> tuple[AsyncMock, list[object], list[str]]:
    """Build a mocked AsyncSession recording executed SQL and added ORM objects."""
    session = AsyncMock(spec=AsyncSession)
    added: list[object] = []
    executed_sql: list[str] = []

    class _Nested:
        """No-op async savepoint context manager."""

        async def __aenter__(self) -> None:
            """Enter savepoint."""
            return None

        async def __aexit__(self, *_args: object) -> None:
            """Exit savepoint."""
            return None

    session.begin_nested = lambda: _Nested()
    session.add = added.append

    async def _flush() -> None:
        """Populate server-default created_at on flushed ApiKey rows."""
        for obj in added:
            if isinstance(obj, ApiKey) and obj.created_at is None:
                obj.created_at = NOW

    session.flush = AsyncMock(side_effect=_flush)
    session.commit = AsyncMock()

    async def _scalar(statement: sa.ClauseElement) -> object:
        """Answer trace_folders ownership lookups."""
        sql = _sql(statement)
        executed_sql.append(sql)
        if "FROM trace_folders" in sql:
            return WORKFLOW_ID if folder_found else None
        return None

    async def _execute(statement: sa.ClauseElement, *_args: object) -> SimpleNamespace:
        """Answer advisory lock and hourly rate count queries."""
        sql = _sql(statement)
        executed_sql.append(sql)
        return SimpleNamespace(scalar_one=lambda: recent_count)

    session.scalar = AsyncMock(side_effect=_scalar)
    session.execute = AsyncMock(side_effect=_execute)
    return session, added, executed_sql


async def test_create_and_read_api_key_with_workflow_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Creating a key for an owned workflow stores and returns its workflow_id."""
    monkeypatch.setattr(
        api_key_service.DatabasePrincipalRepository,
        "locked_principal",
        AsyncMock(return_value=OWNER),
    )
    grant = AsyncMock(return_value=False)
    monkeypatch.setattr(settings_router, "grant_se_key", grant)
    session, added, executed_sql = _mock_session_for_issue(folder_found=True)
    app = _app(OWNER, session)

    async with _client(app) as client:
        response = await client.post(
            "/settings/api-keys",
            json={
                "label": "claude-laptop",
                "expires_in_days": 30,
                "workflow_id": str(WORKFLOW_ID),
            },
        )

    assert response.status_code == 201
    payload = response.json()
    assert payload["api_key"]["workflow_id"] == str(WORKFLOW_ID)
    assert payload["key"].startswith("ge-sk-")
    keys = [obj for obj in added if isinstance(obj, ApiKey)]
    events = [obj for obj in added if isinstance(obj, ApiKeyEvent)]
    assert len(keys) == 1
    assert keys[0].workflow_id == WORKFLOW_ID
    # It lasts until revoked, also when an older page still sends a number of days.
    assert payload["api_key"]["expires_at"] is None
    assert keys[0].expires_at is None
    assert grant.await_args.kwargs["expires_in_days"] is None
    assert len(events) == 1
    folder_checks = [sql for sql in executed_sql if "FROM trace_folders" in sql]
    assert len(folder_checks) == 1
    assert f"trace_folders.folder_id = '{WORKFLOW_ID}'" in folder_checks[0]
    assert f"trace_folders.owner_id = '{OWNER.user_id}'" in folder_checks[0]
    assert "FOR KEY SHARE" in folder_checks[0]


@pytest.mark.parametrize("caller", [STRANGER, SHAREE, ADMIN_OWNER])
async def test_create_api_key_for_unowned_workflow_returns_404(
    monkeypatch: pytest.MonkeyPatch, caller: Principal
) -> None:
    """Creating a key for another user's or missing workflow returns 404."""
    monkeypatch.setattr(
        api_key_service.DatabasePrincipalRepository,
        "locked_principal",
        AsyncMock(return_value=caller),
    )
    session, added, executed_sql = _mock_session_for_issue(folder_found=False)
    app = _app(caller, session)

    async with _client(app) as client:
        response = await client.post(
            "/settings/api-keys",
            json={
                "label": "stolen",
                "expires_in_days": 30,
                "workflow_id": str(WORKFLOW_ID),
            },
        )

    assert response.status_code == 404
    assert added == []
    folder_checks = [sql for sql in executed_sql if "FROM trace_folders" in sql]
    assert len(folder_checks) == 1
    assert f"trace_folders.owner_id = '{caller.user_id}'" in folder_checks[0]


async def test_create_api_key_without_workflow_id_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Omitting workflow_id skips trace_folders and returns workflow_id=None."""
    monkeypatch.setattr(
        api_key_service.DatabasePrincipalRepository,
        "locked_principal",
        AsyncMock(return_value=OWNER),
    )
    session, added, executed_sql = _mock_session_for_issue(folder_found=False)
    app = _app(OWNER, session)

    async with _client(app) as client:
        response = await client.post(
            "/settings/api-keys",
            json={"label": "plain-cli", "expires_in_days": 90},
        )

    assert response.status_code == 201
    assert response.json()["api_key"]["workflow_id"] is None
    assert not any("FROM trace_folders" in sql for sql in executed_sql)
    keys = [obj for obj in added if isinstance(obj, ApiKey)]
    assert len(keys) == 1 and keys[0].workflow_id is None
    assert keys[0].expires_at is not None


async def test_create_api_key_for_own_workflow_allowed_for_admin_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An admin who owns a workflow can create a key mapped to it."""
    monkeypatch.setattr(
        api_key_service.DatabasePrincipalRepository,
        "locked_principal",
        AsyncMock(return_value=ADMIN_OWNER),
    )
    session, _added, executed_sql = _mock_session_for_issue(folder_found=True)
    app = _app(ADMIN_OWNER, session)

    async with _client(app) as client:
        response = await client.post(
            "/settings/api-keys",
            json={
                "label": "admin-workflow",
                "expires_in_days": 30,
                "workflow_id": str(WORKFLOW_ID),
            },
        )

    assert response.status_code == 201
    assert response.json()["api_key"]["workflow_id"] == str(WORKFLOW_ID)
    folder_checks = [sql for sql in executed_sql if "FROM trace_folders" in sql]
    assert f"trace_folders.owner_id = '{ADMIN_OWNER.user_id}'" in folder_checks[0]


async def test_list_own_api_keys_includes_workflow_id() -> None:
    """GET /settings/api-keys returns each key's workflow_id or null."""
    session = AsyncMock(spec=AsyncSession)
    rows = [
        (_key("aaa111", label="wf-laptop", workflow_id=WORKFLOW_ID), True),
        (_key("ccc333", label="wf-desktop", workflow_id=WORKFLOW_ID), False),
        (_key("bbb222", label="plain-key", workflow_id=None), False),
    ]
    session.execute = AsyncMock(return_value=SimpleNamespace(all=lambda: rows))
    app = _app(OWNER, session)

    async with _client(app) as client:
        response = await client.get("/settings/api-keys")

    assert response.status_code == 200
    assert [
        (item["prefix"], item["workflow_id"], item["reaches_models"])
        for item in response.json()
    ] == [
        ("aaa111", str(WORKFLOW_ID), True),
        ("ccc333", str(WORKFLOW_ID), False),
        ("bbb222", None, False),
    ]


async def test_create_workflow_api_key_refuses_api_key_bearer() -> None:
    """Creating a workflow-mapped key requires a browser session (403)."""
    session = AsyncMock(spec=AsyncSession)
    app = _app(OWNER, session)
    headers = {"Authorization": "Bearer ge-sk-abc123.secret"}

    async with _client(app) as client:
        create_resp = await client.post(
            "/settings/api-keys",
            json={
                "label": "minted-by-key",
                "expires_in_days": 30,
                "workflow_id": str(WORKFLOW_ID),
            },
            headers=headers,
        )

    assert create_resp.status_code == 403


def test_api_keys_table_ddl_has_on_delete_set_null_and_partial_index() -> None:
    """Deleting a trace folder clears workflow_id via ON DELETE SET NULL."""
    table = ApiKey.__table__
    ddl = str(CreateTable(table).compile(dialect=postgresql.dialect()))
    assert "workflow_id UUID" in ddl
    assert (
        "FOREIGN KEY(workflow_id) REFERENCES trace_folders (folder_id) "
        "ON DELETE SET NULL"
    ) in ddl
    indexes = [
        str(CreateIndex(idx).compile(dialect=postgresql.dialect()))
        for idx in table.indexes
    ]
    assert any(
        "ix_api_keys_workflow_id" in idx and "WHERE workflow_id IS NOT NULL" in idx
        for idx in indexes
    )


def test_checked_in_openapi_includes_workflow_id() -> None:
    """Committed openapi.json exposes workflow_id without a per-folder list route."""
    import json
    from pathlib import Path

    doc = json.loads((Path(__file__).resolve().parents[1] / "openapi.json").read_text())
    schemas = doc["components"]["schemas"]
    assert "workflow_id" in schemas["ApiKeyCreate"]["properties"]
    assert "workflow_id" in schemas["ApiKeyRead"]["properties"]
    assert "/trace-folders/{folder_id}/api-keys" not in doc["paths"]
