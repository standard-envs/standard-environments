"""The Slack Web API client the step and the intake share: one bot token, one channel.
The intake runs in the worker, so this module needs only httpx and ge_core's scrubber."""

from __future__ import annotations

import logging

import httpx

from ge_cli_core.scrubber import scrub

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://slack.com/api"


def escape(text: str) -> str:
    """Escape the three characters Slack reads as markup, so alert text cannot mention or link."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class Slack:
    """The two Web API calls a run needs, over one bot token."""

    def __init__(
        self,
        token: str,
        channel: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        """Bind the bot token and the channel; `transport` stands in for the network in tests."""
        self._channel = channel
        self._http = httpx.Client(
            base_url=base_url, transport=transport, timeout=30.0, headers={"Authorization": f"Bearer {token}"}
        )

    def __enter__(self) -> Slack:
        """Use as a context manager, so the HTTP client is closed."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Close the HTTP client."""
        self._http.close()

    def _call(self, method: str, **fields: object) -> dict[str, object] | None:
        """Call one method; its body when Slack says ok, else None."""
        response = self._http.post(f"/{method}", json={"channel": self._channel, **fields})
        body: dict[str, object] = response.json()
        if response.is_success and body.get("ok") is True:
            return body
        logger.warning("slack %s refused: %s %s", method, response.status_code, scrub(str(body.get("error"))))
        return None

    def post(self, text: str, blocks: list[dict[str, object]] | None = None) -> str | None:
        """Post a message and return its timestamp, which names it; None when Slack refused."""
        body = self._call("chat.postMessage", text=text, **({"blocks": blocks} if blocks else {}))
        return str(body["ts"]) if body else None

    def update(self, ts: str, text: str, blocks: list[dict[str, object]] | None = None) -> bool:
        """Replace the text of the message posted at `ts`, with `blocks` when given."""
        return self._call("chat.update", ts=ts, text=text, **({"blocks": blocks} if blocks else {})) is not None
