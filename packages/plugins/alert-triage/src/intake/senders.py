"""Which mail may start work: an exact sender address, proven by Gmail's own DMARC result."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from email.utils import parseaddr
from pathlib import Path

from .gmail import Message

GMAIL_AUTHSERV = "mx.google.com"


@dataclass(frozen=True)
class Sender:
    """One allowed address and the alert source it stands for."""

    address: str
    source: str
    ref_pattern: str
    label: str
    ignored_subjects: tuple[str, ...] = ()
    #: Reads the issue from the subject; without one the id in the email's links is the issue.
    issue_pattern: str | None = None
    #: Whether a merged pull request ends the issue, or a later alert is a new problem.
    merged_is_handled: bool = True


@dataclass(frozen=True)
class Verdict:
    """What the headers prove: `sender` is None for mail from anyone else."""

    sender: Sender | None
    passed: bool
    auth_result: str


def load_senders(path: Path) -> dict[str, Sender]:
    """Read the sender rows, keyed by lowercased address."""
    rows = tomllib.loads(path.read_text())["senders"]
    return {
        row["address"].lower(): Sender(
            row["address"].lower(),
            row["source"],
            row["ref_pattern"],
            row["label"],
            tuple(row.get("ignored_subjects", ())),
            row.get("issue_pattern"),
            row.get("merged_is_handled", True),
        )
        for row in rows
    }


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
    found = (re.search(sender.ref_pattern, link) for link in message.links)
    return next((match.group(1) for match in found if match), None)


def issue_of(message: Message, sender: Sender, ref: str | None) -> str | None:
    """The key every alert about one problem shares: its source and the issue it names."""
    # Review (Gitar, 2026-11-09): an email with no key does skip the log, but all 69 recorded
    # events have one, so a fallback key would guard a case production has not shown.
    value = ref
    if sender.issue_pattern:
        found = re.search(sender.issue_pattern, message.headers.get("subject", ""))
        value = found.group(1).strip() if found else None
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
