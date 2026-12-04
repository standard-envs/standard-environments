"""Fresh sign-in enforcement on destructive admin actions (STA-100 / TM-31)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from ge_api import deps
from ge_api.routers import (
    analyses,
    compute_usage,
    forks,
    jobs,
    people,
    run_groups,
    run_purge,
)
from ge_core.config import IdentityBackend, IdentitySettings, Settings
from ge_core.ports.identity import Principal, Role


def _request(
    *,
    backend: IdentityBackend = IdentityBackend.OIDC,
    window_seconds: int = 900,
) -> SimpleNamespace:
    """Build a minimal Request stand-in carrying the configured identity settings."""
    settings = Settings(
        identity=IdentitySettings(
            backend=backend,
            admin_fresh_auth_seconds=window_seconds,
        )
    )
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                services=SimpleNamespace(settings=settings, runner=None, runners={})
            )
        )
    )


def _walk_dep_calls(dependant) -> set[object]:
    """Collect every direct and nested dependency callable from a FastAPI dependant."""
    calls: set[object] = set()
    for dep in dependant.dependencies:
        calls.add(dep.call)
        calls.update(_walk_dep_calls(dep))
    return calls


def _dep_calls(router, path: str, method: str) -> set[object]:
    """Return every direct and nested dependency callable on one router endpoint."""
    for route in router.routes:
        if route.path == path and method in route.methods:
            return _walk_dep_calls(route.dependant)
    raise AssertionError(f"route {method} {path} not found")


def test_admin_fresh_auth_window_defaults_to_15_minutes_and_rejects_non_positive():
    """One setting holds the 15-minute default and refuses zero or negative values."""
    assert IdentitySettings().admin_fresh_auth_seconds == 900
    for invalid in (0, -60):
        with pytest.raises(ValidationError):
            IdentitySettings(admin_fresh_auth_seconds=invalid)


def test_fresh_admin_allows_within_window_and_refuses_stale_or_missing_auth_time(
    monkeypatch,
):
    """OIDC destructive admin actions need `auth_time` within the configured window."""
    now = datetime(2026, 12, 4, 17, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(deps, "_utcnow", lambda: now)
    request = _request(window_seconds=900)

    exact_boundary = Principal(
        user_id="admin-1",
        role=Role.ADMIN,
        authenticated_at=now - timedelta(seconds=900),
    )
    assert deps.require_fresh_admin(request, exact_boundary) == exact_boundary

    stale = Principal(
        user_id="admin-1",
        role=Role.ADMIN,
        authenticated_at=now - timedelta(seconds=901),
    )
    with pytest.raises(HTTPException) as exc:
        deps.require_fresh_admin(request, stale)
    assert exc.value.status_code == 403
    assert exc.value.detail == {
        "code": "reauthentication_required",
        "message": "Sign in again to complete this admin action.",
        "max_age_seconds": 900,
    }

    missing = Principal(user_id="admin-1", role=Role.DEV, authenticated_at=None)
    with pytest.raises(HTTPException) as missing_exc:
        deps.require_fresh_admin(request, missing)
    assert missing_exc.value.status_code == 403
    assert missing_exc.value.detail["code"] == "reauthentication_required"

    future = Principal(
        user_id="admin-1",
        role=Role.ADMIN,
        authenticated_at=now + timedelta(seconds=1),
    )
    with pytest.raises(HTTPException) as future_exc:
        deps.require_fresh_admin(request, future)
    assert future_exc.value.status_code == 403
    assert future_exc.value.detail["code"] == "reauthentication_required"


def test_fresh_owner_respects_custom_window_and_dev_header_mode(monkeypatch):
    """Custom windows govern `require_fresh_owner`, and local dev_header bypasses it."""
    now = datetime(2026, 12, 4, 17, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(deps, "_utcnow", lambda: now)

    custom = _request(window_seconds=120)
    stale = Principal(
        user_id="owner-1",
        role=Role.ADMIN,
        authenticated_at=now - timedelta(seconds=121),
    )
    with pytest.raises(HTTPException) as exc:
        deps.require_fresh_owner(custom, stale)
    assert exc.value.status_code == 403
    assert exc.value.detail["max_age_seconds"] == 120

    dev_req = _request(backend=IdentityBackend.DEV_HEADER, window_seconds=120)
    dev_owner = Principal(user_id="dev-admin", role=Role.ADMIN, authenticated_at=None)
    assert deps.require_fresh_owner(dev_req, dev_owner) == dev_owner


async def test_api_key_identity_has_no_auth_time_and_is_refused(monkeypatch):
    """API-key auth carries no `auth_time`, so `FreshAdmin` refuses it on OIDC."""
    from ge_core.adapters.api_key_identity import ApiKeyIdentity

    now = datetime(2026, 12, 4, 17, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(deps, "_utcnow", lambda: now)
    keys = AsyncMock()
    keys.authenticate.return_value = Principal(user_id="admin-1", role=Role.ADMIN)
    provider = ApiKeyIdentity(AsyncMock(), keys, "ge-sk-")

    principal = await provider.authenticate({"Authorization": "Bearer ge-sk-secret"})
    assert principal is not None
    assert principal.authenticated_at is None
    with pytest.raises(HTTPException) as exc:
        deps.require_fresh_admin(_request(), principal)
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "reauthentication_required"


def test_fresh_admin_and_owner_dependencies_enforce_roles_even_with_fresh_auth_time(
    monkeypatch,
):
    """FastAPI dependency resolution refuses insufficient roles even when fresh."""
    now = datetime(2026, 12, 4, 17, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(deps, "_utcnow", lambda: now)

    app = FastAPI()
    identity = AsyncMock()
    app.state.services = SimpleNamespace(
        settings=Settings(
            identity=IdentitySettings(
                backend=IdentityBackend.OIDC, admin_fresh_auth_seconds=900
            )
        ),
        identity=identity,
        runner=None,
        runners={},
    )

    @app.post("/fresh-admin")
    def _admin_action(principal: deps.FreshAdmin) -> dict[str, str]:
        """Minimal route gated by `FreshAdmin`."""
        return {"user_id": principal.user_id}

    @app.post("/fresh-owner")
    def _owner_action(principal: deps.FreshOwner) -> dict[str, str]:
        """Minimal route gated by `FreshOwner`."""
        return {"user_id": principal.user_id}

    client = TestClient(app)

    identity.authenticate.return_value = Principal(
        user_id="contrib-1", role=Role.CONTRIBUTOR, authenticated_at=now
    )
    contrib_resp = client.post("/fresh-admin")
    assert contrib_resp.status_code == 403
    assert "contributor" in contrib_resp.json()["detail"]

    identity.authenticate.return_value = Principal(
        user_id="dev-1", role=Role.DEV, authenticated_at=now
    )
    assert client.post("/fresh-admin").status_code == 200
    dev_owner_resp = client.post("/fresh-owner")
    assert dev_owner_resp.status_code == 403
    assert dev_owner_resp.json()["detail"] == "only the owner may access this resource"

    identity.authenticate.return_value = Principal(
        user_id="owner-1", role=Role.ADMIN, authenticated_at=now
    )
    assert client.post("/fresh-owner").status_code == 200

    identity.authenticate.return_value = Principal(
        user_id="owner-1",
        role=Role.ADMIN,
        authenticated_at=now - timedelta(seconds=901),
    )
    stale_owner_resp = client.post("/fresh-owner")
    assert stale_owner_resp.status_code == 403
    assert stale_owner_resp.json()["detail"]["code"] == "reauthentication_required"


def test_destructive_admin_routes_use_fresh_guards_while_cancels_and_previews_do_not():
    """The 4 destructive routes require fresh auth and role; cancels stay open."""
    admin_role_dep = deps.Admin.__metadata__[0].dependency
    for router, path, method in (
        (run_purge.router, "/admin/runs/purge", "POST"),
        (forks.router, "/forks/{fork_task_id}/return-runs", "DELETE"),
    ):
        calls = _dep_calls(router, path, method)
        assert deps.require_fresh_admin in calls
        assert admin_role_dep in calls

    for router, path, method in (
        (people.router, "/admin/people/{user_id}/role", "PUT"),
        (compute_usage.router, "/admin/compute-usage/months/{month}/close", "POST"),
    ):
        calls = _dep_calls(router, path, method)
        assert deps.require_fresh_owner in calls
        assert deps.require_owner in calls

    assert deps.require_fresh_admin not in _dep_calls(
        run_purge.router, "/admin/runs/purge/preview", "POST"
    )
    assert deps.require_fresh_admin not in _dep_calls(
        jobs.router, "/jobs/{job_id}/operator-cancel", "POST"
    )
    assert deps.require_fresh_admin not in _dep_calls(
        run_groups.router, "/run-groups/{group_id}/operator-cancel", "POST"
    )
    assert deps.require_fresh_admin not in _dep_calls(
        analyses.router, "/analyses/{analysis_id}/operator-cancel", "POST"
    )
    assert deps.require_fresh_owner not in _dep_calls(
        people.router, "/admin/people/invitations/{invitation_id}/revoke", "POST"
    )
