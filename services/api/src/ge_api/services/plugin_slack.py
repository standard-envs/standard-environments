"""A press of a button on a triggered run's Slack message: Slack signs it, the plugin's
`[slack]` table says who may press, and the plugin's own function answers it."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Analysis, AnalysisEvent
from ge_api.services.plugin_events import load_issue_records, load_trigger_state
from ge_api.services.plugin_runs import PluginRunRefused
from ge_core.plugin_trigger import (
    SlackAnswer,
    SlackPress,
    TriggerContext,
    TriggerEvent,
    load_slack_action,
)
from ge_core.run_plugins import Plugin

#: Slack's own replay window: a signature older than five minutes is refused.
REPLAY_SECONDS = 300
#: Where a press's `response_url` points; anything else is not answered.
RESPONSE_HOST = "https://hooks.slack.com/"


def signature_matches(
    secret: str, stamp: str, claimed: str, body: bytes, now: float
) -> bool:
    """True when `claimed` is Slack's `v0=` HMAC-SHA256 of `v0:<stamp>:<body>`, signed
    within the replay window."""
    try:
        signed_at = int(stamp) if stamp.isascii() and stamp.isdigit() else None
    except ValueError:  # past Python's digit limit: not a time Slack sends
        signed_at = None
    if signed_at is None or abs(now - signed_at) > REPLAY_SECONDS:
        return False
    return hmac.compare_digest(slack_signature(secret, stamp, body), claimed)


def slack_signature(secret: str, stamp: str, body: bytes) -> str:
    """Slack's `v0=` signature over *body* at *stamp*: what the check expects, and what
    tests sign with."""
    signed = f"v0:{stamp}:".encode() + body
    return "v0=" + hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class Press:
    """The fields of one `block_actions` payload the API acts on."""

    plugin: str
    analysis_id: UUID
    action: str
    user: str
    response_url: str
    text: str


def read_press(body: bytes) -> Press | None:
    """The press in a form-encoded interaction body, or None when it is not ours."""
    try:
        payload = json.loads(parse_qs(body.decode())["payload"][0])
        [button] = payload["actions"]
        value = json.loads(button["value"])
        return Press(
            plugin=str(value["plugin"]),
            analysis_id=UUID(str(value["analysis_id"])),
            action=str(button["action_id"]),
            user=str(payload["user"]["id"]),
            response_url=_slack_url(str(payload["response_url"])),
            text=str(payload.get("message", {}).get("text", "")),
        )
    except (KeyError, ValueError, TypeError):
        return None


def _slack_url(url: str) -> str:
    """The `response_url`, refused when it does not point at Slack's own hooks host."""
    if not url.startswith(RESPONSE_HOST):
        raise ValueError("response_url is not Slack's")
    return url


#: Launches a new run for an event the plugin returned, in the given session.
Launch = Callable[[AsyncSession, str, TriggerEvent], Awaitable[Any]]


@dataclass(frozen=True)
class Reply:
    """What Slack is sent back: the line, and whether it replaces the buttons (an
    answered press) or only the presser sees it (a press that did nothing)."""

    text: str
    done: bool

    def message(self, original: str) -> dict[str, object]:
        """The `response_url` body: the original and the line, or the line alone."""
        if self.done:
            return {"replace_original": True, "text": f"{original}\n{self.text}"}
        return {
            "replace_original": False,
            "response_type": "ephemeral",
            "text": self.text,
        }


async def answer_press(
    session: AsyncSession,
    found: Plugin,
    press: Press,
    *,
    project: str,
    token: Callable[[], str],
    launch: Launch,
) -> Reply:
    """Hand an allowed press to the plugin and keep what it answered: launch its event,
    merge its outcome fields and the press into the run's event row."""
    spec = found.manifest.slack
    action = load_slack_action(found)
    if spec is None or action is None:
        return Reply("This plugin has no Slack buttons.", done=False)
    if press.user not in spec.allowed_users:
        return Reply(
            "Only the admins this plugin names may use these buttons.", done=False
        )
    found_row = (
        await session.execute(
            sa.select(AnalysisEvent, Analysis.ended_at)
            .join(Analysis, Analysis.analysis_id == AnalysisEvent.analysis_id)
            .where(
                AnalysisEvent.analysis_id == press.analysis_id,
                AnalysisEvent.plugin == found.name,
            )
            # Presses on one run answer one at a time, so no write undoes another.
            .with_for_update(of=AnalysisEvent)
        )
    ).first()
    if found_row is None:
        return Reply("That run is gone.", done=False)
    row, ended_at = found_row
    if ended_at is None:
        # The buttons are posted before the result is filed, and filing would overwrite
        # whatever a press records, so a press waits until the run has ended.
        return Reply(
            "This run is still being filed. Press again in a moment.", done=False
        )
    context = TriggerContext(
        found.name,
        project,
        await load_trigger_state(session, found.name),
        token,
        await load_issue_records(session, found.name),
    )
    pressed = SlackPress(
        press.action,
        press.user,
        str(press.analysis_id),
        row.event_key,
        row.verdict,
        row.issue,
        row.outcome,
        ended_at,
    )
    # Review note: a repeat press is answered again, on purpose. Run again's key is
    # unique, so a second press returns the same run; Close sets the same label; and
    # a later deliberate press (Run again after a failed rerun) must not be refused.
    answer: SlackAnswer = await asyncio.to_thread(action, context, pressed)
    if answer.event is not None:
        try:
            started = await launch(session, found.name, answer.event)
        except PluginRunRefused as refused:
            return Reply(f"No new run: {refused}", done=False)
        kept_key = await session.scalar(
            sa.select(AnalysisEvent.event_key).where(
                AnalysisEvent.analysis_id == started.analysis_id
            )
        )
        if kept_key != answer.event.key:
            # A queued run of the issue (this one, still being filed) took the launch.
            return Reply(
                f"Nothing new started: run {started.analysis_id} of this issue is "
                "still being filed. Press again once it ends.",
                done=False,
            )
    row.outcome = _kept(row.outcome, answer.outcome, press)
    await session.commit()
    return Reply(answer.reply, done=True)


def _kept(
    outcome: Mapping[str, Any] | None, merged: Mapping[str, Any], press: Press
) -> dict[str, Any]:
    """The stored outcome with the plugin's fields merged and the press recorded."""
    kept = {**(outcome or {}), **merged}
    presses = list(kept.get("slack_presses", []))
    at = datetime.now(UTC).isoformat()
    presses.append({"action": press.action, "user": press.user, "at": at})
    kept["slack_presses"] = presses
    return kept
