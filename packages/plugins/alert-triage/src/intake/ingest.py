"""One notice: read what is new since the cursor, keep the alerts that pass, and say where the cursor moves."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ge_core.plugin_trigger import TriggerBatch, TriggerContext, TriggerEvent, TriggerMessage

from .gmail import GmailClient, HistoryExpired, MessageGone
from .gmail.mailbox import gmail_client
from .labels import NO_ACTION
from .record import PullStates, no_run_reason, past_attempts
from .secret_store import SecretStore
from .senders import Sender, alert_ref, check, issue_of, load_senders

logger = logging.getLogger(__name__)

#: The alert senders: an exact address, proven by Gmail's own DMARC result.
SENDERS = Path(__file__).with_name("senders.toml")

# The cursor's time is stamped after its read, so a re-list reaches back past that gap;
# anything it finds twice is dropped by the stored message id.
_RELIST_MARGIN = timedelta(hours=1)


def label_ids(gmail: GmailClient, senders: dict[str, Sender]) -> list[str]:
    """Resolve each sender's Gmail label, failing by name when one is missing."""
    ids = []
    for sender in senders.values():
        label_id = gmail.label_id(sender.label)
        if label_id is None:
            raise LookupError(f"Gmail has no label named {sender.label}")
        ids.append(label_id)
    return ids


def _added(gmail: GmailClient, cursor: int, read_at: datetime, label_ids: Sequence[str]) -> tuple[list[str], int]:
    """Return message ids added under the labels and the next cursor."""
    ids: dict[str, None] = {}
    try:
        histories = [gmail.added_since(cursor, label_id) for label_id in label_ids]
    except HistoryExpired:
        next_cursor = gmail.history_id()  # read first, so nothing lands between this and the list
        for label_id in label_ids:
            ids.update(dict.fromkeys(gmail.message_ids(label_id, after=read_at - _RELIST_MARGIN)))
        return list(ids), next_cursor
    for history in histories:
        ids.update(dict.fromkeys(history.message_ids))
    # Each read covers its label only up to its own id, so the lowest is what all of them cover.
    return list(ids), min((history.history_id for history in histories), default=cursor)


def _label(gmail: GmailClient, message_id: str) -> None:
    """Mark mail that starts no run; a failed label must not hold up the alerts behind it."""
    try:
        gmail.label(message_id, NO_ACTION)
    except Exception as error:
        logger.warning("labeling alert mail %s failed: %s", message_id, type(error).__name__)


def ingest(context: TriggerContext, messages: Sequence[TriggerMessage]) -> TriggerBatch:
    """Handle one batch of notices (pointers, so their bodies are ignored); any failure leaves the stored
    cursor alone, so Pub/Sub's redelivery retries it."""
    senders = load_senders(SENDERS)
    with SecretStore(context.project, token=context.token) as secrets, gmail_client(secrets) as gmail:
        mailbox = gmail.address()
        watched = label_ids(gmail, senders)
        key = f"gmail-history:{mailbox}"
        stored = context.state.get(key)
        if stored is None:
            # The first notice only sets where the cursor starts: mail before it is not read.
            return TriggerBatch(state={key: str(gmail.history_id())})
        ids, next_cursor = _added(gmail, int(stored.value), stored.updated_at, watched)
        events = []
        started: set[str] = set()
        pull_state = PullStates(secrets)
        now = datetime.now(UTC)
        for message_id in ids:
            try:
                message = gmail.message(message_id)
            except MessageGone:
                # Deleted since the listing: nothing to read, and a retry could not bring it back.
                logger.info("alert mail %s is gone from the mailbox", message_id)
                continue
            verdict = check(message, senders)
            if verdict.sender is None:
                continue
            if not verdict.passed:
                logger.warning(
                    "alert mail %s from %s failed DMARC: %s", message_id, verdict.sender.address, verdict.auth_result
                )
                continue
            ref = alert_ref(message, verdict.sender)
            issue = issue_of(message, verdict.sender, ref)
            record = context.issues.get(issue) if issue else None
            if record is not None and record.event_key == message_id:
                # A refused launch leaves the cursor behind; launching this again only returns its old run.
                # Review note: after a Slack "Run again" the latest key is `<id>~again~<run>`, so this
                # misses, but `(plugin, event_key)` is unique and launch_event returns the existing run
                # for a key it has seen, so the original message cannot start a second run.
                logger.info("alert mail %s already started its run", message_id)
                continue
            why = "another email in this batch names it" if issue in started else None
            why = why or no_run_reason(record, verdict.sender, pull_state, now)
            if why:
                logger.info("alert mail %s starts no run: %s", message_id, why)
                _label(gmail, message_id)
                continue
            if issue:
                started.add(issue)
            events.append(
                TriggerEvent(
                    message_id,
                    {
                        "gmail_message_id": message_id,
                        "mailbox": mailbox,
                        "sender": verdict.sender.address,
                        "auth_result": verdict.auth_result,
                        "source": verdict.sender.source,
                        "source_ref": ref,
                        **({"history": earlier} if (earlier := past_attempts(record)) else {}),
                        "subject": message.headers.get("subject", ""),
                        "received_at": message.received_at.isoformat(),
                        "text": message.text,
                        "links": message.links,
                    },
                    issue,
                )
            )
    # The cursor never moves back: the standalone store keeps the greater of the two.
    return TriggerBatch(tuple(events), {key: str(max(int(stored.value), next_cursor))})
