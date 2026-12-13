"""HTTP tests for an absent plugin's launch-options response."""

from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from ge_api.deps import get_current_user, get_services, get_session
from ge_api.routers import analyses
from ge_api.services.plugin_runs import LaunchOptions, PluginRunRefused
from ge_core.ports.identity import Principal, Role


@pytest.fixture
def app() -> FastAPI:
    """Mount the router with a contributor and mocked dependencies."""
    application = FastAPI()
    application.include_router(analyses.router)
    application.dependency_overrides[get_current_user] = lambda: Principal(
        user_id="contributor", role=Role.CONTRIBUTOR
    )
    application.dependency_overrides[get_session] = lambda: object()
    application.dependency_overrides[get_services] = lambda: object()
    return application


@pytest.mark.asyncio
@pytest.mark.parametrize("flag, expected", [("true", 204), ("false", 404), (None, 404)])
async def test_unknown_plugin_only_returns_empty_when_opted_in(
    monkeypatch, app: FastAPI, flag: str | None, expected: int
) -> None:
    """Default clients keep the 404; opting in gets an empty 204."""
    monkeypatch.setattr(
        analyses,
        "launch_options",
        AsyncMock(side_effect=PluginRunRefused("missing", code="unknown_plugin")),
    )
    params = {"plugin": "trace-to-skill"}
    if flag is not None:
        params["empty_if_absent"] = flag
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/analyses/launch-options", params=params)

    assert response.status_code == expected
    if expected == 204:
        assert response.content == b""
    else:
        assert response.json() == {
            "detail": {"code": "unknown_plugin", "message": "missing"}
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code, expected", [("forbidden", 403), ("target_missing", 404), ("other", 409)]
)
async def test_opt_in_does_not_hide_other_refusals(
    monkeypatch, app: FastAPI, code: str, expected: int
) -> None:
    """The option only changes unknown_plugin responses."""
    monkeypatch.setattr(
        analyses,
        "launch_options",
        AsyncMock(side_effect=PluginRunRefused("no", code=code)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/analyses/launch-options?empty_if_absent=true")
    assert response.status_code == expected
    assert response.json() == {"detail": {"code": code, "message": "no"}}


@pytest.mark.asyncio
async def test_opt_in_keeps_available_plugin_options(monkeypatch, app: FastAPI) -> None:
    """An installed plugin keeps its launch options."""
    monkeypatch.setattr(
        analyses,
        "launch_options",
        AsyncMock(return_value=LaunchOptions("task-qa", "0.2.0", (), "not_picked")),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/analyses/launch-options?plugin=task-qa&empty_if_absent=true"
        )
    assert response.status_code == 200
    assert response.json() == {
        "plugin": "task-qa",
        "version": "0.2.0",
        "targets": [],
        "refusal": "not_picked",
    }


@pytest.mark.asyncio
async def test_opt_in_keeps_authentication_refusal(app: FastAPI) -> None:
    """Authentication still runs before a plugin's absence can be returned."""

    def refused() -> None:
        """Refuse the current caller."""
        raise HTTPException(status_code=401, detail="not signed in")

    app.dependency_overrides[get_current_user] = refused
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/analyses/launch-options?empty_if_absent=true")
    assert response.status_code == 401
    assert response.json() == {"detail": "not signed in"}
