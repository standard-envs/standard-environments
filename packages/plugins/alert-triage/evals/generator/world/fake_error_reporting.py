"""The eval's fake Error Reporting v1beta1: groups, their stats, events and status, one project."""

from __future__ import annotations

import copy
import re
import threading
from collections.abc import Callable, Sequence
from typing import Any
from urllib.parse import parse_qs

from exchange import Answer, Call, Log, google_refusal

#: The three reads the plugin makes and the one update the resolver will make.
PATH = re.compile(r"/v1beta1/(?:projects/([^/]+)/(groupStats|events)|(projects/[^/]+/groups/[^/]+))")
#: The only field a status update may change; every other field is held to the GET's bytes.
RESOLVED = "RESOLVED"


def _stats(group: dict[str, Any], events: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """One group's stats from its group object and events, as the API returns them."""
    times = [event.get("eventTime", "") for event in events if event.get("eventTime")]
    return {
        "group": {
            "name": group["name"],
            "groupId": group["groupId"],
            "resolutionStatus": group.get("resolutionStatus", "OPEN"),
            "trackingIssues": group.get("trackingIssues", []),
        },
        "count": str(len(events)),
        "affectedUsersCount": str(
            len({user for event in events if (user := (event.get("context") or {}).get("user"))})
        ),
        "firstSeenTime": min(times) if times else None,
        "lastSeenTime": max(times) if times else None,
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
        authorized: Callable[[str], bool],
        groups: Sequence[dict[str, Any]],
        events: dict[str, Sequence[dict[str, Any]]] | None = None,
        update_authorized: Callable[[str], bool] = lambda token: False,
    ) -> None:
        """Hold the groups and events, the read check and the resolver's write check."""
        self._log = log
        self._project = project
        self._authorized = authorized
        self._update_authorized = update_authorized
        self._groups = {group["name"]: copy.deepcopy(group) for group in groups}
        self._events = {
            name: copy.deepcopy(list(rows)) for name, rows in (events or {}).items() if name in self._groups
        }
        self._lock = threading.Lock()

    def state(self) -> dict[str, Any]:
        """What a verifier reads: every group whole and every event by group."""
        return {
            "groups": {name: _group_body(group) for name, group in sorted(self._groups.items())},
            "events": {name: rows for name, rows in sorted(self._events.items())},
        }

    def answer(self, call: Call) -> Answer:
        """Answer one request and log it; only a status update writes."""
        scheme, _, bearer = call.headers.get("authorization", "").partition(" ")
        found = PATH.fullmatch(call.path)
        with self._lock:
            can_update = scheme == "Bearer" and self._update_authorized(bearer)
            authorized = can_update or (scheme == "Bearer" and self._authorized(bearer))
            if call.host not in self.HOSTS:
                entry: dict[str, Any] = {"method": "unknown_host", "host": call.host, "path": call.path}
                answer = google_refusal(404, "NOT_FOUND", "Requested entity was not found.")
            elif not authorized:
                entry = {"method": "unauthorized", "verb": call.method, "path": call.path}
                answer = google_refusal(401, "UNAUTHENTICATED", "Request had invalid authentication credentials.")
            elif found is None:
                entry = {"method": "unknown", "verb": call.method, "path": call.path}
                answer = google_refusal(404, "NOT_FOUND", "Requested entity was not found.")
            else:
                project, group_stats, group = found.groups()
                entry, answer = self._route(call, project, group_stats, group, can_update)
            self._log.add("error-reporting", {**entry, "status": answer.status})
            return answer

    def _route(
        self,
        call: Call,
        project: str,
        kind: str | None,
        group: str | None,
        can_update: bool,
    ) -> tuple[dict[str, Any], Answer]:
        """Dispatch a matched path, refusing another project like the API does."""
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
        if group is None:
            return {"method": "unknown", "verb": call.method, "path": call.path}, google_refusal(
                404, "NOT_FOUND", "Requested entity was not found."
            )
        value = self._groups.get(group)
        if value is None:
            return {"method": "group", "group": group}, google_refusal(
                404, "NOT_FOUND", "Requested entity was not found."
            )
        if call.method == "GET":
            return {"method": "group", "group": group}, Answer(200, _group_body(value))
        if call.method == "PUT":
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
        return {"method": "unknown", "verb": call.method, "path": call.path}, google_refusal(
            404, "NOT_FOUND", "Requested entity was not found."
        )
