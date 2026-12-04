"""Validate the browser hosts that isolate one local fixture's cookies."""

import re
from typing import Literal
from urllib.parse import urlsplit


def validate_browser_origin(value: str, *, role: Literal["app", "relay"]) -> str:
    """Require a canonical HTTP origin on one role's per-run localhost host."""
    parsed = urlsplit(value)
    port = parsed.port if parsed.port is not None else 80
    origin = f"http://{parsed.hostname}" + (f":{port}" if port != 80 else "")
    if (
        role not in {"app", "relay"}
        or parsed.scheme != "http"
        or parsed.hostname is None
        or re.fullmatch(
            rf"{role}\.[a-z0-9](?:[a-z0-9-]{{0,61}}[a-z0-9])?\.localhost",
            parsed.hostname,
        )
        is None
        or not 0 < port < 65536
        or value not in {origin, f"http://{parsed.hostname}:{port}"}
    ):
        raise ValueError("An exact per-run loopback browser origin is required.")
    return origin


def validate_browser_origins(app_origin: str, relay_origin: str) -> tuple[str, str]:
    """Keep distinct browser hosts inside the same per-run localhost site."""
    app_origin = validate_browser_origin(app_origin, role="app")
    relay_origin = validate_browser_origin(relay_origin, role="relay")
    app_host = urlsplit(app_origin).hostname
    relay_host = urlsplit(relay_origin).hostname
    assert app_host is not None and relay_host is not None
    if app_host.partition(".")[2] != relay_host.partition(".")[2]:
        raise ValueError("Browser origins must share the same per-run localhost site.")
    return app_origin, relay_origin
