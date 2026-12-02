"""Thin Error Reporting v1beta1 reader: one group's stats and events."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

DEFAULT_BASE_URL = "https://clouderrorreporting.googleapis.com"
#: Periods the API accepts; a group read is bounded to the alert's day either side.
PERIOD = "PERIOD_1_DAY"


class ErrorReportingError(RuntimeError):
    """The Error Reporting API refused a request; the message is the API's own."""


@dataclass(frozen=True)
class ErrorGroup:
    """One Error Reporting group: its resource name, id and current resolution status."""

    name: str
    group_id: str
    resolution_status: str
    tracking_issues: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class GroupStats:
    """One group's counts over the asked period."""

    group: ErrorGroup
    count: int
    affected_users: int
    first_seen: datetime | None
    last_seen: datetime | None


@dataclass(frozen=True)
class ErrorEvent:
    """One event in a group: its time, service and message."""

    event_time: datetime | None
    service: str
    message: str
    context: dict[str, Any] = field(default_factory=dict)


def _time(value: str | None) -> datetime | None:
    """Parse an API timestamp, or None when it is absent."""
    # RFC 3339 allows a lowercase t or z, and fromisoformat rejects a lowercase z, so upper-case first.
    return datetime.fromisoformat(value.upper()) if value else None


def _group(raw: dict[str, Any]) -> ErrorGroup:
    """Build a group from the API's group object."""
    return ErrorGroup(
        name=raw.get("name", ""),
        group_id=raw.get("groupId", ""),
        resolution_status=raw.get("resolutionStatus", ""),
        tracking_issues=tuple(raw.get("trackingIssues", [])),
    )


def _stats(raw: dict[str, Any]) -> GroupStats:
    """Build one group's stats from the API's errorGroupStats entry."""
    return GroupStats(
        group=_group(raw.get("group", {})),
        count=int(raw.get("count", 0)),
        affected_users=int(raw.get("affectedUsersCount", 0)),
        first_seen=_time(raw.get("firstSeenTime")),
        last_seen=_time(raw.get("lastSeenTime")),
    )


def _event(raw: dict[str, Any]) -> ErrorEvent:
    """Build an event from the API's ErrorEvent."""
    context = raw.get("context") or {}
    service = (raw.get("serviceContext") or {}).get("service", "")
    message = raw.get("message", "")
    return ErrorEvent(
        event_time=_time(raw.get("eventTime")),
        service=service,
        message=message,
        context=context if isinstance(context, dict) else {},
    )


def group_name(project: str, value: str) -> str:
    """The API name a group id, console URL or resource name names."""
    if value.startswith("projects/"):
        return value
    if "://" in value:
        parts = [part for part in urlsplit(value).path.split("/") if part]
        if "errors" in parts:
            at = parts.index("errors") + 1
            if at < len(parts) and parts[at] == "detail":
                at += 1
            if at >= len(parts):
                raise ValueError(f"not an Error Reporting group: {value}")
            value = parts[at]
    if not value or "/" in value:
        raise ValueError(f"not an Error Reporting group: {value}")
    return f"projects/{project}/groups/{value}"


class ErrorReportingClient:
    """Read one project's error groups, their stats and events; the base URL points at a fake in evals."""

    def __init__(
        self,
        project: str,
        *,
        token: Callable[[], str],
        base_url: str = DEFAULT_BASE_URL,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        """Bind the project, a bearer-token source and the API host."""
        self._project = project
        self._token = token
        self._http = httpx.Client(base_url=base_url, transport=transport, timeout=30.0)

    @property
    def project(self) -> str:
        """The project this client reads."""
        return self._project

    @property
    def closed(self) -> bool:
        """Whether the HTTP connection pool has been released."""
        return self._http.is_closed

    def close(self) -> None:
        """Release the HTTP connection pool."""
        self._http.close()

    def __enter__(self) -> ErrorReportingClient:
        """Use the client as a context manager that closes its pool on exit."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Close the pool when the with-block ends."""
        self.close()

    def _get(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        """GET one JSON object, raising the API's own message on a refusal."""
        response = self._http.get(
            path,
            params=params or {},
            headers={"Authorization": f"Bearer {self._token()}"},
        )
        try:
            body = response.json()
        except ValueError as error:
            raise ErrorReportingError(response.text) from error
        if response.is_error:
            raise ErrorReportingError((body.get("error") or {}).get("message", response.text))
        if not isinstance(body, dict):
            raise ErrorReportingError("Error Reporting answered with a non-object")
        return body

    def _pages(self, path: str, params: dict[str, str], key: str) -> list[dict[str, Any]]:
        """GET every page of a list call and return the entries under `key`."""
        items: list[dict[str, Any]] = []
        page: dict[str, str] = {}
        while True:
            body = self._get(path, {**params, **page})
            items.extend(entry for entry in body.get(key, []) if isinstance(entry, dict))
            if not body.get("nextPageToken"):
                return items
            page = {"pageToken": str(body["nextPageToken"])}

    def group(self, value: str) -> ErrorGroup:
        """Read the exact group a mail names; a missing group is the API's refusal."""
        name = group_name(self._project, value)
        return _group(self._get(f"/v1beta1/{name}"))

    def group_stats(
        self, *, group_id: str | None = None, parent: str | None = None, period: str = PERIOD
    ) -> list[GroupStats]:
        """One group's stats (or every group's) over `period`, newest first as the API orders them."""
        params = {"timeRange.period": period}
        if group_id is not None:
            params["groupId"] = group_id
        raw = self._pages(
            f"/v1beta1/{parent or f'projects/{self._project}'}/groupStats",
            params,
            "errorGroupStats",
        )
        return [_stats(entry) for entry in raw]

    def events(self, value: str, *, group: ErrorGroup | None = None, period: str = PERIOD) -> list[ErrorEvent]:
        """The group's events over `period`; `group` saves the detail read a lookup would repeat."""
        found = group or self.group(value)
        parent = found.name.rsplit("/groups/", 1)[0]
        raw = self._pages(
            f"/v1beta1/{parent}/events",
            {"groupId": found.group_id, "timeRange.period": period},
            "errorEvents",
        )
        return [_event(entry) for entry in raw]
