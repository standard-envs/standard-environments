"""The two buttons on a "Needs you" message: close the alert as needing no action, or
run it again with the last attempt as history. The API hands each allowed press here."""

from __future__ import annotations

from ge_core.plugin_trigger import IssueRecord, SlackAnswer, SlackPress, TriggerContext, TriggerEvent

from .gmail.mailbox import gmail_client
from .labels import NO_ACTION, replaced_by
from .record import past_attempts
from .secret_store import SecretStore

#: The `action_id`s the closing step puts on its buttons.
RUN_AGAIN, CLOSE = "run_again", "close"


def on_slack(context: TriggerContext, press: SlackPress) -> SlackAnswer:
    """Answer one press; the reply line names who pressed, so the channel sees it."""
    message_id = str(press.verdict["gmail_message_id"])
    if press.action == CLOSE:
        with SecretStore(context.project, token=context.token) as secrets, gmail_client(secrets) as gmail:
            gmail.label(message_id, NO_ACTION, remove=replaced_by(NO_ACTION))
        why = f"closed as no action from Slack by {press.user}"
        return SlackAnswer(
            f"Closed as no action by <@{press.user}>.", outcome={"label": NO_ACTION, "why": why, "handled": True}
        )
    if press.action == RUN_AGAIN:
        last = IssueRecord(False, press.ended_at, press.outcome, press.event_key)
        verdict = {**press.verdict, "history": past_attempts(last)}
        again = TriggerEvent(f"{message_id}~again~{press.analysis_id}", verdict, press.issue)
        return SlackAnswer(f"Running again, started by <@{press.user}>.", event=again)
    return SlackAnswer(f"Nothing is done for {press.action!r}.")
