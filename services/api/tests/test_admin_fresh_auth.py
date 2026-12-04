"""Fresh sign-in enforcement on destructive admin actions (STA-100 / TM-31)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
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


def _dep_calls(router, path: str, method: str) -> set[object]:
    """Return every dependency callable registered on one router endpoint."""
    for route in router.routes:
        if route.path == path and method in route.methods:
            return {dep.call for dep in route.dependant.dependencies}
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
    from unittest.mock import AsyncMock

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


def test_destructive_admin_routes_use_fresh_guards_while_cancels_and_previews_do_not():
    """The 4 destructive routes require fresh auth; cancels and previews stay open."""
    assert deps.require_fresh_admin in _dep_calls(
        run_purge.router, "/admin/runs/purge", "POST"
    )
    assert deps.require_fresh_admin in _dep_calls(
        forks.router, "/forks/{fork_task_id}/return-runs", "DELETE"
    )
    assert deps.require_fresh_owner in _dep_calls(
        people.router, "/admin/people/{user_id}/role", "PUT"
    )
    assert deps.require_fresh_owner in _dep_calls(
        compute_usage.router, "/admin/compute-usage/months/{month}/close", "POST"
    )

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
