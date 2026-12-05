"""Validate the browser hosts that isolate one local fixture's cookies."""

import re
from dataclasses import dataclass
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


@dataclass(frozen=True, slots=True)
class SyntheticHttpsProfile:
    """Approve one synthetic admin harness destination and session generation."""

    relay_origin: str
    session_id: str
    generation: int

    def __post_init__(self) -> None:
        """Require a canonical HTTPS Cloud Run origin and unambiguous session path."""
        if (
            re.fullmatch(
                r"https://[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
                r"(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*\.run\.app",
                self.relay_origin,
            )
            is None
            or re.fullmatch(r"[A-Za-z0-9_-]+", self.session_id) is None
            or type(self.generation) is not int
            or self.generation <= 0
        ):
            raise ValueError(
                "An exact synthetic HTTPS relay and generation are required."
            )

    @property
    def app_origin(self) -> str:
        """Bind the intercepted synthetic browser harness to the approved app origin."""
        return "https://dev.standardenvs.com"

    @property
    def launcher_url(self) -> str:
        """Name the sole TLS trusted-parent upgrade destination."""
        return (
            self.relay_origin.replace("https://", "wss://", 1)
            + f"/launcher/{self.session_id}/{self.generation}"
        )
