"""Slack notifications: one message per run, posted when it starts and updated when it ends.
A Slack failure is logged, masked, and never fails the run or loses its pull request."""

from __future__ import annotations

import json
import logging

from ge_core.plugin_step import StepContext

from ..graph.alert_triage.redact import redact
from ..intake.slack import DEFAULT_BASE_URL, Slack, escape
from .credentials import SLACK_TOKEN_SECRET, read_secret
from .settings import Settings

logger = logging.getLogger(__name__)

__all__ = ["DEFAULT_BASE_URL", "MESSAGE_FILE", "Slack", "announce", "conclude", "escape"]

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
