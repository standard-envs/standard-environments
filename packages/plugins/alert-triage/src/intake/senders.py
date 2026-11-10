"""Which mail may start work: an exact sender address, proven by Gmail's own DMARC result."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from email.utils import parseaddr
from pathlib import Path
from typing import Any

from .gmail import Message

GMAIL_AUTHSERV = "mx.google.com"
#: The shipped senders, which the stored list in Settings starts from.
SENDERS = Path(__file__).with_name("senders.toml")


@dataclass(frozen=True)
class Sender:
    """One allowed address and the alert source it stands for."""

    address: str
    source: str
    #: Finds the issue or incident id in the email's links; a source without one names
    #: its issue by `issue_pattern` alone.
    ref_pattern: str | None
    label: str
    ignored_subjects: tuple[str, ...] = ()
    #: Reads the issue from the subject; without one the id in the email's links is the issue.
    issue_pattern: str | None = None
    #: Whether a merged pull request ends the issue, or a later alert is a new problem.
    merged_is_handled: bool = True
    #: The hosts triage may read for this source's alerts (each with its subdomains).
    sites: tuple[str, ...] = ()


@dataclass(frozen=True)
class Verdict:
    """What the headers prove: `sender` is None for mail from anyone else."""

    sender: Sender | None
    passed: bool
    auth_result: str


def seed_rows(path: Path) -> list[dict[str, Any]]:
    """The rows `senders.toml` ships, which the stored list starts from."""
    return list(tomllib.loads(path.read_text())["senders"])


def senders_from_rows(rows: Iterable[Mapping[str, Any]]) -> dict[str, Sender]:
    """Build sender rows (the toml shape, also the stored list's), keyed by address."""
    return {
        row["address"].lower(): Sender(
            row["address"].lower(),
            row["source"],
            row.get("ref_pattern") or None,
            row["label"],
            tuple(row.get("ignored_subjects", ())),
            row.get("issue_pattern") or None,
            row.get("merged_is_handled", True),
            tuple(row.get("sites", ())),
        )
        for row in rows
    }


def load_senders(path: Path) -> dict[str, Sender]:
    """Read the sender rows of a toml file, keyed by lowercased address."""
    return senders_from_rows(seed_rows(path))


def _dmarc(authentication_results: str) -> str:
    """Return the DMARC clause of a header Gmail wrote, or an empty string."""
    server, _, clauses = authentication_results.partition(";")
    if server.strip().lower() != GMAIL_AUTHSERV:
        return ""
    found = (clause.strip() for clause in clauses.split(";"))
    return next((clause for clause in found if clause.lower().startswith("dmarc=")), "")


def _passes(dmarc: str, domain: str) -> bool:
    """Return whether a DMARC clause is a pass for exactly `domain`."""
    words = dmarc.lower().split()
    return bool(words) and words[0] == "dmarc=pass" and f"header.from={domain}" in words


def alert_ref(message: Message, sender: Sender) -> str | None:
    """Return the issue or incident id in the email's links, if one is there."""
    if sender.ref_pattern is None:
        return None
    pattern = sender.ref_pattern
    found = (re.search(pattern, link) for link in message.links)
    return next((match.group(1) for match in found if match and match.group(1)), None)


def issue_of(message: Message, sender: Sender, ref: str | None) -> str | None:
    """The key every alert about one problem shares: its source and the issue it names."""
    # Review (Gitar, 2026-11-09): an email with no key does skip the log, but all 69 recorded
    # events have one, so a fallback key would guard a case production has not shown.
    value = ref
    if sender.issue_pattern:
        found = re.search(sender.issue_pattern, message.headers.get("subject", ""))
        value = (found.group(1) or "").strip() if found else None  # an optional group may match nothing
    return f"{sender.source}:{value}" if value else None


def check(message: Message, senders: dict[str, Sender]) -> Verdict:
    """Judge one message by its From address and Gmail's DMARC result."""
    address = parseaddr(message.headers.get("from", ""))[1].lower()
    dmarc = _dmarc(message.headers.get("authentication-results", ""))
    sender = senders.get(address)
    subject = message.headers.get("subject", "")
    if sender is None or any(part in subject for part in sender.ignored_subjects):
        return Verdict(sender=None, passed=False, auth_result=dmarc)
    domain = address.rpartition("@")[2]
    return Verdict(sender=sender, passed=_passes(dmarc, domain), auth_result=dmarc)
