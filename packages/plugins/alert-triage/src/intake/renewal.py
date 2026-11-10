"""The daily keepalive: Gmail's push watch on the alert labels lasts 7 days, so the worker's
sweep renews it, and Slack hears why when it cannot, with the way back when the sign-in lapsed."""

from __future__ import annotations

import logging

from ge_core.plugin_trigger import TriggerContext
from ge_core.scrubber import scrub

from .gmail.consent import ConsentError
from .gmail.mailbox import gmail_client
from .secret_store import SLACK_TOKEN_SECRET, SecretStore
from .settings import load_settings
from .slack import Slack, escape
from .sources import WATCH_TOPIC, stored_senders, watch_senders

logger = logging.getLogger(__name__)

__all__ = ["WATCH_TOPIC", "failure_text", "renew"]


def failure_text(error: Exception, sign_in_url: str) -> str:
    """What Slack is told: the reason, and the sign-in link when Google refused the stored token."""
    lines = [
        "*Alert triage* · the Gmail watch could not be renewed, so new alerts will stop arriving.",
        escape(f"{type(error).__name__}: {error}"),
    ]
    if isinstance(error, ConsentError):
        lines.append(f"Sign in again: {sign_in_url}")
    return "\n".join(lines)


def renew(context: TriggerContext) -> int:
    """Renew the watch on every sender's label and return the history id it starts at; a
    failure is posted to Slack and raised, so the sweep's run shows it too."""
    settings = load_settings()
    with SecretStore(context.project, token=context.token) as secrets:
        try:
            with gmail_client(secrets) as gmail:
                return watch_senders(gmail, context.project, stored_senders(context.state))
        except Exception as error:
            _tell_slack(secrets, settings.slack_channel, failure_text(error, settings.sign_in_url))
            raise


def _tell_slack(secrets: SecretStore, channel: str, text: str) -> None:
    """Post the failure; a notice that cannot be sent is logged, so the renewal's own
    error stays the one the sweep raises."""
    try:
        with Slack(secrets.read(SLACK_TOKEN_SECRET), channel) as slack:
            slack.post(text)
    except Exception as error:  # noqa: BLE001 -- the Gmail error is re-raised by the caller
        logger.warning("renewal notice to slack failed: %s", scrub(f"{type(error).__name__}: {error}"))
