"""Slack notifications: one message per run, posted when it starts and updated when it ends.
A Slack failure is logged, masked, and never fails the run or loses its pull request."""

from __future__ import annotations

import json
import logging

import httpx

from ge_core.plugin_step import StepContext

from ..graph.alert_triage.redact import redact
from .credentials import SLACK_TOKEN_SECRET, read_secret
from .settings import Settings

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://slack.com/api"
#: In the step's shared work folder: the message `before` posted, for `after` to update.
MESSAGE_FILE = "slack.json"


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

    def _call(self, method: str, **fields: str) -> dict[str, object] | None:
        """Call one method; its body when Slack says ok, else None."""
        response = self._http.post(f"/{method}", json={"channel": self._channel, **fields})
        body: dict[str, object] = response.json()
        if response.is_success and body.get("ok") is True:
            return body
        logger.warning("slack %s refused: %s %s", method, response.status_code, redact(str(body.get("error"))))
        return None

    def post(self, text: str) -> str | None:
        """Post a message and return its timestamp, which names it; None when Slack refused."""
        body = self._call("chat.postMessage", text=text)
        return str(body["ts"]) if body else None

    def update(self, ts: str, text: str) -> bool:
        """Replace the text of the message posted at `ts`."""
        return self._call("chat.update", ts=ts, text=text) is not None


def _slack(ctx: StepContext, settings: Settings) -> Slack:
    """Open the client with the bot token in Secret Manager."""
    return Slack(read_secret(ctx, SLACK_TOKEN_SECRET), settings.slack_channel)


def announce(ctx: StepContext, settings: Settings, text: str) -> None:
    """Post the run's opening message and keep its timestamp; any failure is logged."""
    try:
        ts = _slack(ctx, settings).post(text)
        if ts is not None:
            (ctx.work / MESSAGE_FILE).write_text(json.dumps({"ts": ts}))
    except Exception as error:
        logger.warning("slack post failed: %s", redact(f"{type(error).__name__}: {error}"))


def conclude(ctx: StepContext, settings: Settings, text: str) -> None:
    """Update the opening message with how the run ended, or post it fresh if there is none."""
    try:
        client = _slack(ctx, settings)
        kept = ctx.work / MESSAGE_FILE
        if kept.exists() and client.update(json.loads(kept.read_text())["ts"], text):
            return
        client.post(text)
    except Exception as error:
        logger.warning("slack update failed: %s", redact(f"{type(error).__name__}: {error}"))
