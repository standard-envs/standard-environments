"""Slack notifications: one message per run, posted when it starts and updated when it ends.
A Slack failure is logged, masked, and never fails the run or loses its pull request."""

from __future__ import annotations

import json
import logging

from ge_core.plugin_step import StepContext

from ..graph.alert_triage.redact import redact
from ..intake.slack import DEFAULT_BASE_URL, Slack, escape
from ..intake.slack_actions import CLOSE, RUN_AGAIN
from .credentials import SLACK_TOKEN_SECRET, read_secret
from .settings import Settings

logger = logging.getLogger(__name__)

__all__ = ["DEFAULT_BASE_URL", "MESSAGE_FILE", "Slack", "announce", "buttons", "conclude", "escape"]

#: In the step's shared work folder: the message `before` posted, for `after` to update.
MESSAGE_FILE = "slack.json"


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


#: Slack refuses a section whose text is longer (Block Kit "Section block" reference).
SECTION_LIMIT = 3000


def _fits_section(text: str) -> str:
    """The text, cut to Slack's section limit with an ellipsis when it is longer."""
    return text if len(text) <= SECTION_LIMIT else text[: SECTION_LIMIT - 1] + "…"


def buttons(ctx: StepContext, text: str) -> list[dict[str, object]]:
    """The text plus "Run again" and "Close as no action", naming this run for the API."""
    value = json.dumps({"plugin": ctx.plugin, "analysis_id": str(ctx.analysis_id)})
    pressed = [(RUN_AGAIN, "Run again", "primary"), (CLOSE, "Close as no action", None)]
    elements = [
        {"type": "button", "action_id": action, "text": {"type": "plain_text", "text": label}, "value": value}
        | ({"style": style} if style else {})
        for action, label, style in pressed
    ]
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": _fits_section(text)}},
        {"type": "actions", "block_id": "needs-you", "elements": elements},
    ]


def conclude(ctx: StepContext, settings: Settings, text: str, *, ask: bool = False) -> None:
    """Update the opening message with how the run ended, or post it fresh if there is none;
    `ask` adds the two buttons a "Needs you" ending offers."""
    blocks = buttons(ctx, text) if ask else None
    try:
        client = _slack(ctx, settings)
        kept = ctx.work / MESSAGE_FILE
        if kept.exists() and client.update(json.loads(kept.read_text())["ts"], text, blocks):
            return
        client.post(text, blocks)
    except Exception as error:
        logger.warning("slack update failed: %s", redact(f"{type(error).__name__}: {error}"))
