"""One notice: read what is new since the cursor, keep the alerts that pass, and say where the cursor moves."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from ge_core.plugin_trigger import TriggerBatch, TriggerContext, TriggerEvent, TriggerMessage

from .gmail import GmailClient, HistoryExpired, MessageGone, QuotaExceeded
from .gmail.mailbox import gmail_client
from .labels import NO_ACTION
from .record import PullStates, no_run_reason, past_attempts
from .secret_store import SecretStore
from .senders import alert_ref, check, issue_of
from .sources import label_ids, stored_senders

logger = logging.getLogger(__name__)

# The cursor's time is stamped after its read, so a re-list reaches back past that gap;
# anything it finds twice is dropped by the stored message id.
_RELIST_MARGIN = timedelta(hours=1)

# Gmail's allowance is per mailbox per minute (`totalQueryCostPerMinutePerUser`), so a read it
# cut short is taken up again a minute later.
_QUOTA_WINDOW_SECONDS = 60.0


def _added(
    gmail: GmailClient, cursor: int, read_at: datetime, label_ids: Sequence[str]
) -> tuple[dict[str, int | None], int]:
    """Return the messages added under the labels, oldest first, each with the history record it
    was added at (none after a re-list), and the next cursor."""
    try:
        histories = [gmail.added_since(cursor, label_id) for label_id in label_ids]
    except HistoryExpired:
        next_cursor = gmail.history_id()  # read first, so nothing lands between this and the list
        listed: dict[str, int | None] = {}
        for label_id in label_ids:
            listed.update(dict.fromkeys(gmail.message_ids(label_id, after=read_at - _RELIST_MARGIN)))
        return listed, next_cursor
    added: dict[str, int] = {}
    for history in histories:
        for message_id, record in history.added_at.items():
            added[message_id] = min(record, added.get(message_id, record))
    by_record = sorted(added.items(), key=lambda item: item[1])
    ordered: dict[str, int | None] = dict(by_record)
    # Each read covers its label only up to its own id, so the lowest is what all of them cover.
    return ordered, min((history.history_id for history in histories), default=cursor)


def _label(gmail: GmailClient, message_id: str) -> None:
    """Mark mail that starts no run; a failed label must not hold up the alerts behind it."""
    try:
        gmail.label(message_id, NO_ACTION)
    except QuotaExceeded:
        raise  # the read stops here and takes this mail up again, so it is labeled then
    except Exception as error:
        logger.warning("labeling alert mail %s failed: %s", message_id, type(error).__name__)


def ingest(context: TriggerContext, messages: Sequence[TriggerMessage]) -> TriggerBatch:
    """Handle one batch of notices (pointers, so their bodies are ignored); any failure leaves the stored
    cursor alone, so Pub/Sub's redelivery retries it."""
    try:
        return _read(context)
    except QuotaExceeded:
        # Refused before any mail could be kept (the listing itself): read again once the allowance is back.
        logger.warning("gmail's allowance ran out before the alert mail was listed")
        return TriggerBatch(retry_after=_QUOTA_WINDOW_SECONDS)


def _read(context: TriggerContext) -> TriggerBatch:
    """Read the mail added since the cursor; a read Gmail's allowance cuts short keeps what it read."""
    senders = stored_senders(context.state)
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
        retry_after: float | None = None
        for read, (message_id, record_id) in enumerate(ids.items()):
            try:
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
                        "alert mail %s from %s failed DMARC: %s",
                        message_id,
                        verdict.sender.address,
                        verdict.auth_result,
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
                            "sites": list(verdict.sender.sites),
                        },
                        issue,
                    )
                )
            except QuotaExceeded:
                if record_id is None:
                    raise  # a re-list has no record to stop at, so it is read again whole
                # Keep what was read: stop at the last record before this message's, and never past what
                # every label's listing covered. Both are ids Gmail gave; mail at this record is read again.
                logger.warning("gmail's allowance ran out with %d of %d alert mails unread", len(ids) - read, len(ids))
                before = [record for record in list(ids.values())[:read] if record is not None and record < record_id]
                next_cursor = min(max(before, default=int(stored.value)), next_cursor)
                retry_after = _QUOTA_WINDOW_SECONDS
                break
    if retry_after and next_cursor <= int(stored.value):
        return TriggerBatch(tuple(events), retry_after=retry_after)  # nothing new to store
    # The cursor never moves back: the standalone store keeps the greater of the two.
    return TriggerBatch(tuple(events), {key: str(max(int(stored.value), next_cursor))}, retry_after)
