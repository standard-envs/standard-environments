"""Shared synthetic relay authorities and bounded Starlette helpers."""

import asyncio
import json
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from scripts.trace_studio_spike.relay import (
    Binding,
    LocalRelay,
    create_page_app,
    create_relay,
)

APP_ORIGIN = "http://app.synthetic-run.localhost:9091"
RELAY_ORIGIN = "http://relay.synthetic-run.localhost:9092"
RELAY_HOST = "relay.synthetic-run.localhost:9092"
SESSION_ID = "local-session"
GENERATION = 1
SESSION_PATH = f"/{SESSION_ID}/{GENERATION}"
TERMINAL = f"/terminal{SESSION_PATH}"
LAUNCHER = f"/launcher{SESSION_PATH}"
COOKIE = f"/dashboard-cookie{SESSION_PATH}"
LAUNCHER_TOKEN = "synthetic-launcher-token"
BOOTSTRAP_TOKEN = "synthetic-bootstrap-token"
APP_HEADERS = {"origin": APP_ORIGIN}
BOOTSTRAP_HEADERS = {**APP_HEADERS, "X-Trace-Studio-Bootstrap": BOOTSTRAP_TOKEN}


@pytest.fixture
def studio() -> Iterator[tuple[LocalRelay, TestClient, TestClient]]:
    """Pair in-process ASGI clients around a single synthetic authority."""
    relay = LocalRelay(
        binding=Binding(user_id="synthetic-owner", session_id=SESSION_ID, generation=1),
        app_origin=APP_ORIGIN,
        relay_origin=RELAY_ORIGIN,
        launcher_token=LAUNCHER_TOKEN,
    )
    with (
        TestClient(
            create_page_app(relay, bootstrap_token=BOOTSTRAP_TOKEN),
            base_url=APP_ORIGIN,
        ) as page,
        TestClient(
            create_relay(relay),
            base_url=RELAY_ORIGIN,
            headers={"host": RELAY_HOST},
        ) as client,
    ):
        yield relay, page, client


async def _wait_connected(event: asyncio.Event) -> None:
    """Fail a mocked readiness wait promptly if its handler never signals it."""
    await asyncio.wait_for(event.wait(), timeout=0.5)


async def _receive_text(socket: Any) -> str:
    """Bound a Starlette test socket read and preserve close exceptions."""
    message = await asyncio.wait_for(socket._send_rx.receive(), timeout=0.5)
    socket._raise_on_close(message)
    return message["text"]


async def _receive_json(socket: Any) -> Any:
    """Decode one JSON frame using the same bounded receive path."""
    return json.loads(await _receive_text(socket))


def _tickets(page: TestClient) -> dict[str, str]:
    """Get fresh, purpose-specific tickets from the disposable browser app."""
    issued = page.post("/tickets", headers=BOOTSTRAP_HEADERS)
    assert issued.is_success
    return issued.json()


def _dashboard_cookie(studio: tuple[LocalRelay, TestClient, TestClient]) -> str:
    """Exchange a real dashboard ticket for the request's cookie header."""
    _relay, page, client = studio
    response = client.post(
        COOKIE,
        headers=APP_HEADERS,
        json={"ticket": _tickets(page)["dashboard_ticket"]},
    )
    assert response.is_success
    return response.headers["set-cookie"].split(";", 1)[0]
