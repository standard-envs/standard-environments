"""Post why the worker refused a launch to the plugin's Slack channel, once per new
reason, so alerts held behind an unusable credential are reported (STA-446)."""

from __future__ import annotations

from ge_core.plugin_trigger import TriggerContext

from .secret_store import SLACK_TOKEN_SECRET, SecretStore
from .settings import load_settings
from .slack import Slack, escape

__all__ = ["on_refused", "refused_text"]


def refused_text(reason: str) -> str:
    """The Slack post: alerts are held until the refusal is fixed, then its reason."""
    return "\n".join(
        [
            "*Alert triage* · new alerts are not starting runs. They are held and start"
            " with the next alert mail after this is fixed.",
            escape(reason),
        ]
    )


def on_refused(context: TriggerContext, reason: str) -> None:
    """Post *reason* to the plugin's channel; when Slack refuses the post this raises,
    so the worker fails the batch and tells it again when Pub/Sub redelivers it."""
    settings = load_settings()
    with (
        SecretStore(context.project, token=context.token) as secrets,
        Slack(secrets.read(SLACK_TOKEN_SECRET), settings.slack_channel) as slack,
    ):
        # Review finding (post once across redeliveries) shown invalid: storing the reason
        # first would lose a post that fails, and Slack's post takes no idempotency key,
        # so a failed write after it repeats one notice.
        if slack.post(refused_text(reason)) is None:
            raise RuntimeError("slack refused the refused-launch notice")
