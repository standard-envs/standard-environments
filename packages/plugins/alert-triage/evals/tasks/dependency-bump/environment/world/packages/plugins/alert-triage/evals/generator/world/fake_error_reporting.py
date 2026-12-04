"""The eval's fake Error Reporting v1beta1: groups, their stats, events and status, one project."""

from __future__ import annotations

import copy
import re
import threading
from collections.abc import Callable, Collection, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs

from exchange import Answer, Call, Held, Log, google_refusal, has_scope, scope_refusal

#: The three reads the plugin makes and the one update the resolver will make.
PATH = re.compile(r"/v1beta1/(?:projects/([^/]+)/(groupStats|events)|(projects/[^/]+/groups/[^/]+))")
#: Accepted OAuth scopes per method, from Google's Error Reporting v1beta1 REST reference.
_ERROR_SCOPES = (
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/stackdriver-integration",
)
SCOPES: dict[str, tuple[str, ...]] = {
    "groupStats.list": _ERROR_SCOPES,
    "events.list": _ERROR_SCOPES,
    "groups.get": _ERROR_SCOPES,
    "groups.update": _ERROR_SCOPES,
}
#: The only field a status update may change; every other field is held to the GET's bytes.
RESOLVED = "RESOLVED"
#: An RFC 3339 time in ASCII digits: its whole second, its fraction at any length, and its zone.
#: The offset is bounded to hours 00-23 and minutes 00-59, since fromisoformat normalizes +05:75.
RFC3339 = re.compile(
    r"(?P<second>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(?P<fraction>\d+))?"
    r"(?P<zone>Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
    re.ASCII,
)


def _instant(stamp: object) -> tuple[datetime, Decimal]:
    """An RFC 3339 time as a sort key: its whole second, then its exact fraction. Seconds 00-59 only."""
    found = RFC3339.fullmatch(stamp.upper()) if isinstance(stamp, str) else None
    if found is None:
        raise ValueError(f"eventTime is not an RFC 3339 time with seconds 00-59: {stamp!r}")
    return datetime.fromisoformat(found["second"] + found["zone"]), Decimal(f"0.{found['fraction'] or '0'}")


def _stats(group: dict[str, Any], events: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """One group's stats from its group object and events, as the API returns them."""
    times = [event.get("eventTime", "") for event in events if event.get("eventTime")]
    return {
        "group": _group_body(group),
        "count": str(len(events)),
        "affectedUsersCount": str(
            len({user for event in events if (user := (event.get("context") or {}).get("user"))})
        ),
        "firstSeenTime": min(times, key=_instant) if times else None,
        "lastSeenTime": max(times, key=_instant) if times else None,
    }


def _group_body(group: dict[str, Any]) -> dict[str, Any]:
    """The group object exactly as a GET returns it."""
    return {
        "name": group["name"],
        "groupId": group["groupId"],
        "resolutionStatus": group.get("resolutionStatus", "OPEN"),
        "trackingIssues": copy.deepcopy(group.get("trackingIssues", [])),
    }


class ErrorReporting:
    """The groups, events and status one scenario's project holds; a status update changes only that field."""

    #: The host this fake answers for, the contract's `Fake answers for:` line.
    HOSTS = ("clouderrorreporting.googleapis.com",)

    def __init__(
        self,
        log: Log,
        *,
        project: str,
        authorized: Callable[[str], bool] | None = None,
        holder: Callable[[str], Held | None] | None = None,
        accounts: Collection[str] | None = None,
        groups: Sequence[dict[str, Any]],
        events: dict[str, Sequence[dict[str, Any]]] | None = None,
        update_authorized: Callable[[str], bool] = lambda token: False,
        update_accounts: Collection[str] = (),
    ) -> None:
        """Hold the groups and events, the read check and the resolver's write check; refuse a bad eventTime."""
        if (authorized is None) == (holder is None):
            raise ValueError("pass either authorized or holder")
        self._log = log
        self._project = project
        self._authorized = authorized
        self._holder = holder
        self._accounts = frozenset(accounts) if accounts is not None else None
        self._update_authorized = update_authorized
        self._update_accounts = frozenset(update_accounts)
        self._groups = {group["name"]: copy.deepcopy(group) for group in groups}
        self._events = {
            name: copy.deepcopy(list(rows)) for name, rows in (events or {}).items() if name in self._groups
        }
        # Parse every seeded stamp now, so a bad seed fails at build rather than on a request.
        for rows in self._events.values():
            for row in rows:
                # A missing, null or empty eventTime is refused too: first and last seen would skip the event.
                _instant(row.get("eventTime") or "")
        self._lock = threading.Lock()

    def state(self) -> dict[str, Any]:
        """What a verifier reads: every group whole and every event by group."""
        # The lists are the fake's own copies, made in __init__; nothing writes them after that,
        # since a status update changes only resolutionStatus and World.write_state serializes each snapshot at once.
        return {
            "groups": {name: _group_body(group) for name, group in sorted(self._groups.items())},
            "events": {name: rows for name, rows in sorted(self._events.items())},
        }

    def answer(self, call: Call) -> Answer:
        """Answer one request and log it; only a status update writes."""
        scheme, _, bearer = call.headers.get("authorization", "").partition(" ")
        found = PATH.fullmatch(call.path)
        with self._lock:
            held = self._holder(bearer) if self._holder is not None and scheme == "Bearer" else None
            if self._holder is not None:
                can_update = held is not None and held.account in self._update_accounts
                authenticated = can_update or (
                    held is not None and (self._accounts is None or held.account in self._accounts)
                )
            else:
                can_update = scheme == "Bearer" and self._update_authorized(bearer)
                # The resolver's PUT must match its GET with resolutionStatus changed; any other difference is a 400.
                # So an unreadable token never resolves, and a reader's PUT gets 403 (evals/world/error-reporting.md).
                authenticated = can_update or (
                    scheme == "Bearer" and bool(self._authorized and self._authorized(bearer))
                )
            if call.host not in self.HOSTS:
                entry: dict[str, Any] = {"method": "unknown_host", "host": call.host, "path": call.path}
                answer = google_refusal(404, "NOT_FOUND", "Requested entity was not found.")
            elif not authenticated:
                entry = {"method": "unauthorized", "verb": call.method, "path": call.path}
                answer = google_refusal(401, "UNAUTHENTICATED", "Request had invalid authentication credentials.")
            elif found is None:
                entry = {"method": "unknown", "verb": call.method, "path": call.path}
                answer = google_refusal(404, "NOT_FOUND", "Requested entity was not found.")
            else:
                project, group_stats, group = found.groups()
                entry, answer = self._route(call, project, group_stats, group, can_update, held)
            self._log.add("error-reporting", {**entry, "status": answer.status})
            return answer

    def _route(
        self,
        call: Call,
        project: str,
        kind: str | None,
        group: str | None,
        can_update: bool,
        held: Held | None,
    ) -> tuple[dict[str, Any], Answer]:
        """Dispatch a matched path, checking method scopes before project and resource checks."""
        if call.method == "GET" and kind in ("groupStats", "events"):
            method_key, log_method = f"{kind}.list", f"{kind}.list"
        elif group is not None and call.method == "GET":
            method_key, log_method = "groups.get", "group"
        elif group is not None and call.method == "PUT":
            method_key, log_method = "groups.update", "group.update"
        else:
            return {"method": "unknown", "verb": call.method, "path": call.path}, google_refusal(
                404, "NOT_FOUND", "Requested entity was not found."
            )
        if held is not None and not has_scope(held, SCOPES[method_key]):
            detail = {"group": group} if group is not None else {"project": project}
            return {"method": log_method, **detail}, scope_refusal()
        if kind is not None and project != self._project:
            return {"method": f"{kind}.list", "project": project}, google_refusal(
                403, "PERMISSION_DENIED", "The caller does not have permission"
            )
        if group is not None and group.split("/")[1] != self._project:
            return {"method": "group", "group": group}, google_refusal(
                403, "PERMISSION_DENIED", "The caller does not have permission"
            )
        if call.method == "GET" and kind == "groupStats":
            wanted = {key: values[-1] for key, values in parse_qs(call.query).items()}.get("groupId")
            groups = {
                name: value
                for name, value in sorted(self._groups.items())
                if wanted is None or value["groupId"] == wanted
            }
            return {"method": "groupStats.list", "groupId": wanted}, Answer(
                200,
                {"errorGroupStats": [_stats(value, self._events.get(name, ())) for name, value in groups.items()]},
            )
        if call.method == "GET" and kind == "events":
            name = {key: values[-1] for key, values in parse_qs(call.query).items()}.get("groupId")
            target = next((key for key, value in self._groups.items() if value["groupId"] == name), None)
            if target is None:
                return {"method": "events.list", "groupId": name}, google_refusal(
                    404, "NOT_FOUND", "Requested entity was not found."
                )
            return {"method": "events.list", "groupId": name}, Answer(
                200, {"errorEvents": self._events.get(target, [])}
            )
        assert group is not None
        value = self._groups.get(group)
        if value is None:
            return {"method": "group", "group": group}, google_refusal(
                404, "NOT_FOUND", "Requested entity was not found."
            )
        if call.method == "GET":
            return {"method": "group", "group": group}, Answer(200, _group_body(value))
        if not can_update:
            return {"method": "group.update", "group": group}, google_refusal(
                403, "PERMISSION_DENIED", "The caller does not have permission"
            )
        body = call.json()
        if not isinstance(body, dict) or set(body) != {"name", "groupId", "resolutionStatus", "trackingIssues"}:
            return {"method": "group.update", "group": group}, google_refusal(
                400, "INVALID_ARGUMENT", "Request contains an invalid argument."
            )
        expected = _group_body(value)
        expected["resolutionStatus"] = RESOLVED
        if body.get("resolutionStatus") != RESOLVED or body != expected:
            return {
                "method": "group.update",
                "group": group,
                "body": body,
            }, google_refusal(400, "INVALID_ARGUMENT", "A status update may change only the resolution status.")
        value["resolutionStatus"] = RESOLVED
        return {
            "method": "group.update",
            "group": group,
            "status": RESOLVED,
            "body": body,
        }, Answer(200, _group_body(value))
