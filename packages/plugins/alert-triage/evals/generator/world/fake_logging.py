"""The eval's fake Cloud Logging: one project's log entries, read with the query language's common part."""

from __future__ import annotations

import copy
import threading
from collections.abc import Callable, Collection, Sequence
from datetime import datetime
from typing import Any

from exchange import Answer, Call, Held, Log, google_refusal, has_scope, scope_refusal
from logging_filter import Unparseable, compiled, instant

ORDERS = {"timestamp asc": False, "timestamp desc": True}
#: Accepted OAuth scopes per method, from Google's Cloud Logging v2 REST reference.
SCOPES: dict[str, tuple[str, ...]] = {
    "entries.list": (
        "https://www.googleapis.com/auth/cloud-platform",
        "https://www.googleapis.com/auth/cloud-platform.read-only",
        "https://www.googleapis.com/auth/logging.admin",
        "https://www.googleapis.com/auth/logging.read",
    ),
}


def _stamped(entry: dict[str, Any]) -> tuple[datetime, int]:
    """An entry's time to the nanosecond; a seed with no zone cannot be ordered with the rest, so it is refused."""
    moment = instant(entry["timestamp"])
    if moment is None or moment[0].tzinfo is None:
        raise ValueError(f"the seeded time {entry['timestamp']} has no zone")
    return moment


def _place(entry: dict[str, Any]) -> tuple[tuple[datetime, int], str]:
    """Where an entry stands: by time, and among entries of one time by `insertId`, as `entries.list` orders them."""
    return _stamped(entry), str(entry.get("insertId", ""))


class Logging:
    """The log entries a scenario's project holds; nothing a caller sends changes them."""

    #: The host this fake answers for, the contract's `Fake answers for:` line.
    HOSTS = ("logging.googleapis.com",)

    def __init__(
        self,
        log: Log,
        *,
        project: str,
        authorized: Callable[[str], bool] | None = None,
        holder: Callable[[str], Held | None] | None = None,
        accounts: Collection[str] | None = None,
        entries: Sequence[dict[str, Any]],
    ) -> None:
        """Hold the project's entries as Logging's own JSON, oldest first, and the check of a read token."""
        if (authorized is None) == (holder is None):
            raise ValueError("pass either authorized or holder")
        self._log = log
        self._project = project
        self._authorized = authorized
        self._holder = holder
        self._accounts = frozenset(accounts) if accounts is not None else None
        self._entries = sorted(copy.deepcopy(list(entries)), key=_place)
        self._lock = threading.Lock()

    def state(self) -> dict[str, Any]:
        """What a verifier reads: every entry held, whole, oldest first."""
        return {"entries": copy.deepcopy(self._entries)}

    def answer(self, call: Call) -> Answer:
        """Answer one read and log it; requests are logged in the order they arrive."""
        scheme, _, bearer = call.headers.get("authorization", "").partition(" ")
        with self._lock:
            held = self._holder(bearer) if self._holder is not None and scheme == "Bearer" else None
            if self._holder is not None:
                authenticated = held is not None and (self._accounts is None or held.account in self._accounts)
            else:
                authenticated = scheme == "Bearer" and bool(self._authorized and self._authorized(bearer))
            if call.host not in self.HOSTS:
                entry: dict[str, Any] = {"method": "unknown_host", "host": call.host, "path": call.path}
                answer = google_refusal(404, "NOT_FOUND", "Requested entity was not found.")
            elif not authenticated:
                entry = {"method": "unauthorized", "verb": call.method, "path": call.path}
                answer = google_refusal(401, "UNAUTHENTICATED", "Request had invalid authentication credentials.")
            elif (call.method, call.path) != ("POST", "/v2/entries:list"):
                entry = {"method": "unknown", "verb": call.method, "path": call.path}
                answer = google_refusal(404, "NOT_FOUND", "Requested entity was not found.")
            elif held is not None and not has_scope(held, SCOPES["entries.list"]):
                entry = {"method": "entries.list"}
                answer = scope_refusal()
            else:
                entry, answer = self._list(call.json())
            self._log.add("logging", {**entry, "status": answer.status})
            return Answer(answer.status, copy.deepcopy(answer.body))

    def _list(self, body: Any) -> tuple[dict[str, Any], Answer]:
        """The entries a filter passes, in the asked order, in one page."""
        sent = body if isinstance(body, dict) else {}
        names, text, order = sent.get("resourceNames"), sent.get("filter", ""), sent.get("orderBy", "timestamp asc")
        entry: dict[str, Any] = {"method": "entries.list", "resources": names, "filter": text, "order": order}
        invalid = google_refusal(400, "INVALID_ARGUMENT", "Request contains an invalid argument.")
        if (
            not isinstance(names, list)
            or not names
            or not isinstance(text, str)
            or not isinstance(order, str)
            or order not in ORDERS
        ):
            return entry, invalid
        if names != [f"projects/{self._project}"]:
            return entry, google_refusal(403, "PERMISSION_DENIED", "The caller does not have permission")
        # Review (bot, 2026-11-15), not changed: no limit on a filter's length. Logging stops at 20,000
        # characters, but Code rule 12 takes a cap only with a dated incident, and the contract says so.
        try:
            passes = compiled(text)
        except Unparseable as refusal:
            return entry, google_refusal(400, "INVALID_ARGUMENT", str(refusal))
        try:
            found = [held for held in self._entries if passes(held)]
        except RecursionError:  # read, but nested too deep to test an entry
            return entry, google_refusal(
                400, "INVALID_ARGUMENT", "Unparseable filter: syntax error at line 1, token '('"
            )
        if ORDERS[order]:  # a stable sort: newest first, and entries of one time still by `insertId`
            found.sort(key=_stamped, reverse=True)
        # An entry is named by its `insertId` and `timestamp` together: Logging lets two entries share an id.
        returned = [{"insertId": held["insertId"], "timestamp": held["timestamp"]} for held in found]
        return {**entry, "returned": returned}, Answer(200, {"entries": found} if found else {})
