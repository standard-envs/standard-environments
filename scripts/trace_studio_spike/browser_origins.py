"""Validate the browser hosts that isolate one local fixture's cookies."""

import re
from urllib.parse import urlsplit


def validate_browser_origin(value: str, *, role: str) -> str:
    """Require a canonical HTTP origin on one role's per-run localhost host."""
    parsed = urlsplit(value)
    if (
        role not in {"app", "relay"}
        or parsed.scheme != "http"
        or parsed.hostname is None
        or re.fullmatch(
            rf"{role}\.[a-z0-9](?:[a-z0-9-]{{0,61}}[a-z0-9])?\.localhost",
            parsed.hostname,
        )
        is None
        or parsed.port is None
        or not 0 < parsed.port < 65536
        or value != f"http://{parsed.hostname}:{parsed.port}"
    ):
        raise ValueError("An exact per-run loopback browser origin is required.")
    return value


def validate_browser_origins(app_origin: str, relay_origin: str) -> None:
    """Keep distinct browser hosts inside the same per-run localhost site."""
    validate_browser_origin(app_origin, role="app")
    validate_browser_origin(relay_origin, role="relay")
    app_host = urlsplit(app_origin).hostname
    relay_host = urlsplit(relay_origin).hostname
    assert app_host is not None and relay_host is not None
    if app_host.partition(".")[2] != relay_host.partition(".")[2]:
        raise ValueError("Browser origins must share the same per-run localhost site.")
