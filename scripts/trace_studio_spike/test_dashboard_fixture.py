"""Check the synthetic dashboard write route without starting a server."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.routing import APIRoute

from scripts.trace_studio_spike.dashboard_fixture import create_dashboard


def _install_dashboard_stub(tmp_path: Path, monkeypatch) -> None:
    """Provide inert assets and an empty installed application to the fixture."""
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_bytes(
        b'<link href="/style.css"><script src="/app.js"></script>'
    )
    (web / "app.js").write_bytes(b'fetch("/api/")')
    (web / "style.css").write_bytes(b"/* synthetic */")
    dashboard = SimpleNamespace(
        __file__=str(tmp_path / "dashboard.py"),
        create_app=Mock(return_value=FastAPI()),
    )
    monkeypatch.setitem(
        sys.modules, "trace_to_skill", SimpleNamespace(dashboard=dashboard)
    )
    monkeypatch.setitem(sys.modules, "trace_to_skill.dashboard", dashboard)


def test_fixture_write_rejects_malformed_values_before_counting(
    tmp_path: Path, monkeypatch
) -> None:
    """Reject invalid and non-string bodies before the synthetic write count."""
    _install_dashboard_stub(tmp_path, monkeypatch)
    app = create_dashboard()
    route = next(
        route
        for route in app.routes
        if isinstance(route, APIRoute)
        and route.path == "/api/spike-write"
        and route.methods == {"POST"}
    )

    for payload in (None, [], {}, {"value": 7}):
        request = SimpleNamespace(json=AsyncMock(return_value=payload))
        with pytest.raises(HTTPException) as error:
            asyncio.run(route.endpoint(request))
        assert error.value.status_code == 400
        request.json.assert_awaited_once_with()

    invalid_json = SimpleNamespace(
        json=AsyncMock(side_effect=json.JSONDecodeError("invalid JSON", "{", 1))
    )
    with pytest.raises(HTTPException) as error:
        asyncio.run(route.endpoint(invalid_json))
    assert error.value.status_code == 400
    invalid_json.json.assert_awaited_once_with()

    valid_request = SimpleNamespace(json=AsyncMock(return_value={"value": "accepted"}))
    assert asyncio.run(route.endpoint(valid_request)) == {"write_count": 1}
    valid_request.json.assert_awaited_once_with()
