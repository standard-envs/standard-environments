"""The mail sources an admin edits in Settings › Plugins: one stored list, seeded from
`senders.toml`, and the label, filter and watch each source needs in Gmail."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
from typing import Any

from ge_core.plugin_trigger import (
    RENEW_AT_KEY,
    SourceCheck,
    SourceError,
    SourceRow,
    SourcesSaved,
    SourceSuggestion,
    SourcesView,
    StateEntry,
    TriggerContext,
)

from .gmail import Filter, GmailClient, GmailError
from .gmail.consent import FILTER_SCOPE, ConsentError
from .gmail.mailbox import gmail_client, stored_scopes
from .secret_store import SecretStore
from .senders import SENDERS, Sender, _dmarc, _passes, seed_rows, senders_from_rows
from .settings import load_settings

#: The plugin state key that holds the list, as the JSON of its toml rows.
STATE_KEY = "mail-sources"
#: The Pub/Sub topic Gmail publishes to, in the plugin's project (`plugin_trigger.tf`).
WATCH_TOPIC = "alert-triage-gmail"
#: Renew 3 days before Gmail's 7-day expiry so a refused sign-in covers a weekend.
RENEW_LEAD = timedelta(days=3)
#: State key holding when a failed renewal last posted to Slack (UTC ISO, "" when clear).
SLACK_ALERTED_AT_KEY = "renew-slack-alerted-at"
#: The fields a stored row may carry; anything else an admin sends is dropped.
FIELDS = (
    "address",
    "label",
    "source",
    "issue_pattern",
    "ref_pattern",
    "ignored_subjects",
    "merged_is_handled",
    "sites",
)
_SOURCE_NAME = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
_HOST = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$")


def stored_rows(state: Mapping[str, StateEntry]) -> list[dict[str, Any]]:
    """The saved list, or the shipped rows until an admin first saves one."""
    entry = state.get(STATE_KEY)
    return list(json.loads(entry.value)) if entry is not None else seed_rows(SENDERS)


def stored_senders(state: Mapping[str, StateEntry]) -> dict[str, Sender]:
    """The senders the intake and the renewal work from."""
    return senders_from_rows(stored_rows(state))


def _clean(row: Mapping[str, Any]) -> dict[str, Any]:
    """Check one row an admin sent and return it in the stored shape."""
    address = str(row.get("address", "")).strip().lower()
    if parseaddr(address)[1] != address or "@" not in address:
        raise SourceError("address", f"{address or 'an empty address'} is not one email address")
    label = str(row.get("label", "")).strip()
    if not label:
        raise SourceError("label", f"{address} needs a Gmail label")
    source = str(row.get("source", "")).strip()
    if not _SOURCE_NAME.fullmatch(source):
        raise SourceError("source", f"{source!r} is not a name like search-console (lowercase, dashes)")
    clean: dict[str, Any] = {"address": address, "label": label, "source": source}
    for name in ("issue_pattern", "ref_pattern"):
        pattern = str(row.get(name) or "").strip()
        if not pattern:
            continue
        try:
            compiled = re.compile(pattern)
        except re.error as error:
            raise SourceError(name, f"{name} for {address} does not compile: {error}") from error
        if compiled.groups < 1:
            raise SourceError(name, f"{name} for {address} needs one (group) that holds the issue")
        clean[name] = pattern
    if "ref_pattern" not in clean and "issue_pattern" not in clean:
        raise SourceError("issue_pattern", f"{address} needs an issue pattern so repeats share one run")
    ignored = row.get("ignored_subjects") or []
    if isinstance(ignored, str):
        ignored = [part for part in ignored.split(",")]
    clean["ignored_subjects"] = [str(part).strip() for part in ignored if str(part).strip()]
    clean["merged_is_handled"] = bool(row.get("merged_is_handled", True))
    sites = row.get("sites") or []
    if isinstance(sites, str):
        sites = sites.split(",")
    clean["sites"] = [str(site).strip().lower() for site in sites if str(site).strip()]
    bad = next((site for site in clean["sites"] if not _HOST.fullmatch(site)), None)
    if bad is not None:
        raise SourceError("sites", f"{bad!r} is not a host like standardenvs.com (no scheme or path)")
    return clean


def _checked_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Check every row and that no two share an address or a name."""
    cleaned = [_clean(row) for row in rows]
    for field in ("address", "source"):
        values = [row[field] for row in cleaned]
        repeated = next((value for value in values if values.count(value) > 1), None)
        if repeated is not None:
            raise SourceError(field, f"{repeated} is listed twice")
    return cleaned


def _display_check(name: str, ok: bool, detail: str) -> SourceCheck:
    """Share provider-approved text with legacy clients and the replicated display."""
    return SourceCheck(name, ok, detail, display_detail=detail)


def _view(gmail: GmailClient, rows: Sequence[Mapping[str, Any]], *, needs_sign_in: bool) -> SourcesView:
    """Each row with whether its label and filter exist, and its newest email's subject."""
    labels = {label.name: label.id for label in gmail.labels()}
    filters = gmail.filters()
    shown = []
    for row in rows:
        label_id = labels.get(row["label"])
        checks = [_display_check("label", label_id is not None, "" if label_id else "missing in Gmail")]
        labelled = any(_covers(f, row["address"], label_id) for f in filters)
        checks.append(_display_check("filter", labelled, "" if labelled else "no filter labels this sender"))
        latest = gmail.latest_from(row["address"])
        subject = gmail.metadata(latest)[0].get("subject", "") if latest else ""
        checks.append(_display_check("mail", latest is not None, subject or "no email from this sender yet"))
        shown.append(SourceRow({name: row.get(name) for name in FIELDS if name in row}, tuple(checks)))
    return SourcesView(tuple(shown), needs_sign_in)


def label_ids(gmail: GmailClient, senders: Mapping[str, Sender]) -> list[str]:
    """Resolve each sender's Gmail label, failing by name when one is missing."""
    ids = []
    for sender in senders.values():
        label_id = gmail.label_id(sender.label)
        if label_id is None:
            raise LookupError(f"Gmail has no label named {sender.label}")
        ids.append(label_id)
    return ids


def watch_senders(gmail: GmailClient, project: str, senders: Mapping[str, Sender]) -> tuple[int, datetime]:
    """Point Gmail's watch at every sender's label; return its history id and expiry."""
    return gmail.watch(f"projects/{project}/topics/{WATCH_TOPIC}", label_ids(gmail, senders))


def watch_state(state: Mapping[str, StateEntry], due_at: datetime) -> dict[str, str]:
    """The trigger state after a watch: next renewal time, clearing any alert."""
    entries = {RENEW_AT_KEY: due_at.isoformat()}
    alerted = state.get(SLACK_ALERTED_AT_KEY)
    if alerted is not None and alerted.value:
        entries[SLACK_ALERTED_AT_KEY] = ""
    return entries


def read_sources(context: TriggerContext) -> SourcesView:
    """The saved sources as Settings shows them; a refused sign-in lists them unchecked."""
    rows = stored_rows(context.state)
    with SecretStore(context.project, token=context.token) as secrets:
        try:
            missing = FILTER_SCOPE not in stored_scopes(secrets)
            with gmail_client(secrets) as gmail:
                return _view(gmail, rows, needs_sign_in=missing)
        except ConsentError as error:
            refused = (SourceCheck("sign-in", False, str(error), display_detail="Sign in again to check this source."),)
            shown = tuple(SourceRow({name: row.get(name) for name in FIELDS if name in row}, refused) for row in rows)
            return SourcesView(shown, needs_sign_in=True)


def _covers(found: Filter, address: str, label_id: str | None) -> bool:
    """Whether a filter labels all of the sender's mail, not only some subjects."""
    return found.only_from and found.sender == address and label_id in found.add_label_ids


def _apply_filters(gmail: GmailClient, before: Sequence[Mapping[str, Any]], after: Sequence[Mapping[str, Any]]) -> None:
    """Make each source's label and filter, and delete the filters of removed or relabelled sources."""
    filters = gmail.filters()
    for row in after:
        label_id = gmail.ensure_label(row["label"])
        if not any(_covers(f, row["address"], label_id) for f in filters):
            gmail.create_filter(row["address"], label_id)
    kept = {(row["address"], row["label"]) for row in after}
    labels = {label.name: label.id for label in gmail.labels()}
    for row in before:
        if (row["address"], row["label"]) in kept:
            continue
        removed_label = labels.get(row["label"])
        for found in filters:  # only a filter shaped like the ones saving makes; a hand-made one does more
            if _covers(found, row["address"], removed_label) and found.only_labels and len(found.add_label_ids) == 1:
                gmail.delete_filter(found.id)


def save_sources(context: TriggerContext, rows: Sequence[Mapping[str, Any]]) -> SourcesSaved:
    """Check the whole list, make Gmail match it, and renew the watch over its labels."""
    after = _checked_rows(rows)
    if not after:
        raise SourceError("address", "keep at least one source, or turn the plugin off instead")
    before = stored_rows(context.state)
    # Gmail changes before the API stores the list: if that store fails, the stored list and
    # renewal still agree, and saving again converges (filters found are kept, not doubled).
    try:
        with SecretStore(context.project, token=context.token) as secrets, gmail_client(secrets) as gmail:
            try:
                _apply_filters(gmail, before, after)
            except GmailError as error:
                if error.status == 403:
                    raise SourceError("", "Gmail refused to change filters: sign in again to grant it") from error
                raise
            watch_senders(gmail, context.project, senders_from_rows(after))
            # Review: "this save renews twice" was shown invalid: a renewal already running can put the old
            # labels back after this watch, so the worker's renewal from the saved list must come last.
            saved_state = {STATE_KEY: json.dumps(after), **watch_state(context.state, datetime.now(UTC))}
            return SourcesSaved(saved_state, _view(gmail, after, needs_sign_in=False))
    except ConsentError as error:
        raise SourceError("", f"Google refused the stored sign-in ({error}): sign in again") from error


def suggest_sources(context: TriggerContext) -> list[SourceSuggestion]:
    """Senders of recent automated mail that pass DMARC and are not sources yet."""
    settings = load_settings()
    known = {row["address"] for row in stored_rows(context.state)}
    with SecretStore(context.project, token=context.token) as secrets, gmail_client(secrets) as gmail:
        return _suggestions(gmail, settings.suggest_query, known)


def _suggestions(gmail: GmailClient, query: str, known: set[str]) -> list[SourceSuggestion]:
    """Walk the newest email from a sender not seen yet, one sender at a time, so the reads
    grow with the number of senders rather than the number of emails."""
    seen = set(known)
    found: list[SourceSuggestion] = []
    # No iteration cap: the real mailbox took 219 calls and 49 s for 109 senders, with a
    # 3,725-character query, well inside Gmail's limits; caps need a measured reason.
    while True:
        excluded = "".join(f" -from:{address}" for address in sorted(seen))
        latest = gmail.search_first(query + excluded)
        if latest is None:
            return found
        headers, received_at = gmail.metadata(latest)
        name, address = parseaddr(headers.get("from", ""))
        address = address.lower()
        if not address or address in seen:
            return found
        seen.add(address)
        domain = address.rpartition("@")[2]
        if not _passes(_dmarc(headers.get("authentication-results", "")), domain):
            continue
        label = name.strip() or domain
        source = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:40]
        if not _SOURCE_NAME.match(source):  # "A" or "1Password": give it the letter-first shape save asks
            source = f"source-{source}".strip("-")[:41]
        # The whole subject is only the form's starting value, so a repeat is a new problem after
        # the retry window (as Google Cloud's row), never silenced by a handled first notice.
        values = {
            "address": address,
            "label": label,
            "source": source,
            "issue_pattern": "^(.+)$",
            "merged_is_handled": False,
        }
        found.append(SourceSuggestion(values, f"{received_at:%Y-%m-%d} · {headers.get('subject', '')}"))
