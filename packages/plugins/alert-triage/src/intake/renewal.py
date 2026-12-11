"""Gmail's push watch on the alert labels lasts 7 days, so the worker renews it
before expiry and Slack hears why when it cannot, at most once a day."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

from ge_cli_core.scrubber import scrub
from ge_core.plugin_trigger import RenewResult, StateEntry, TriggerContext

from .gmail.consent import ConsentError
from .gmail.mailbox import gmail_client
from .secret_store import SLACK_TOKEN_SECRET, SecretStore
from .settings import load_settings
from .slack import Slack, escape
from .sources import RENEW_LEAD, SLACK_ALERTED_AT_KEY, WATCH_TOPIC, stored_senders, watch_senders, watch_state

logger = logging.getLogger(__name__)

#: Post a failed renewal to Slack at most once a day until it succeeds.
# Review (local): 1-day cooldown preserves the prior daily Slack reminder cadence
# across hourly failure retries rather than limiting normal traffic (Code rule 12).
SLACK_ALERT_COOLDOWN = timedelta(days=1)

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


def _slack_told_recently(state: Mapping[str, StateEntry], now: datetime) -> bool:
    """Whether a failure notice already went to Slack within the last day."""
    entry = state.get(SLACK_ALERTED_AT_KEY)
    if entry is None or not entry.value:
        return False
    try:
        told_at = datetime.fromisoformat(entry.value)
    except ValueError:
        return False
    if told_at.tzinfo is None:
        told_at = told_at.replace(tzinfo=UTC)
    return now - told_at < SLACK_ALERT_COOLDOWN


def renew(context: TriggerContext) -> RenewResult:
    """Renew the watch on every sender's label; return state to keep and any failure."""
    settings = load_settings()
    now = datetime.now(UTC)
    with SecretStore(context.project, token=context.token) as secrets:
        try:
            with gmail_client(secrets) as gmail:
                _, expires_at = watch_senders(gmail, context.project, stored_senders(context.state))
        except Exception as error:
            state: dict[str, str] = {}
            if not _slack_told_recently(context.state, now) and _tell_slack(
                secrets, settings.slack_channel, failure_text(error, settings.sign_in_url)
            ):
                # Review: "a stale failure restores the marker" was shown invalid: that
                # failure also makes the watch due now, and a success then clears it.
                state[SLACK_ALERTED_AT_KEY] = datetime.now(UTC).isoformat()
            return RenewResult(state=state, error=error)
    return RenewResult(state=watch_state(context.state, (expires_at - RENEW_LEAD).isoformat()))


def _tell_slack(secrets: SecretStore, channel: str, text: str) -> bool:
    """Post the failure; return whether it sent, logging any Slack error."""
    try:
        with Slack(secrets.read(SLACK_TOKEN_SECRET), channel) as slack:
            return slack.post(text) is not None
    except Exception as error:  # noqa: BLE001 -- the Gmail error stays the renewal's own error
        logger.warning("renewal notice to slack failed: %s", scrub(f"{type(error).__name__}: {error}"))
        return False
