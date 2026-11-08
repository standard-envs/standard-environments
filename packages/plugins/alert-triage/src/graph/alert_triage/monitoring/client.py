"""Thin Cloud Monitoring v3 reader built against recorded live responses."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx

from .._time import rfc3339, utc

DEFAULT_BASE_URL = "https://monitoring.googleapis.com"


class MonitoringError(RuntimeError):
    """The Monitoring API refused a request; the message is the API's own."""


@dataclass(frozen=True)
class Alert:
    """One alert as Cloud Monitoring recorded it, with the policy name of that time."""

    name: str
    state: str
    open_time: datetime
    close_time: datetime | None
    resource_type: str
    resource_labels: dict[str, str]
    metric_type: str
    policy_name: str
    policy_display_name: str


@dataclass(frozen=True)
class Series:
    """One time series: its labels and (end time, value) points, oldest first."""

    metric_type: str
    metric_labels: dict[str, str]
    resource_labels: dict[str, str]
    points: list[tuple[datetime, bool | int | float]] = field(default_factory=list)


def _time(value: str) -> datetime:
    """Parse an RFC 3339 timestamp."""
    return datetime.fromisoformat(value)


def _filter_stamp(value: datetime) -> str:
    """Format an alerts-filter time in whole seconds."""
    # The alerts filter refuses fractional seconds (live probe 2026-11-05: "Request contains an invalid argument"),
    # so the cutoff is rounded down, which only widens `open_time >=` by under a second.
    return utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def _alert(raw: dict[str, Any]) -> Alert:
    """Build an Alert from one entry of the alerts list."""
    resource = raw.get("resource", {})
    policy = raw.get("policy", {})
    closed = raw.get("closeTime")
    return Alert(
        name=raw["name"],
        state=raw.get("state", ""),
        open_time=_time(raw["openTime"]),
        close_time=_time(closed) if closed else None,
        resource_type=resource.get("type", ""),
        resource_labels=resource.get("labels", {}),
        metric_type=raw.get("metric", {}).get("type", ""),
        policy_name=policy.get("name", ""),
        policy_display_name=policy.get("displayName", ""),
    )


def _value(raw: dict[str, Any]) -> bool | int | float:
    """Read a typed point value; INT64 arrives as a string, uptime checks as BOOL."""
    if "boolValue" in raw:
        return bool(raw["boolValue"])
    if "int64Value" in raw:
        return int(raw["int64Value"])
    if "doubleValue" in raw:
        return float(raw["doubleValue"])
    raise MonitoringError(f"unsupported point value type: {sorted(raw)}")


def _series(raw: dict[str, Any]) -> Series:
    """Build a Series from one entry of a timeSeries list."""
    points = [(_time(p["interval"]["endTime"]), _value(p["value"])) for p in raw.get("points", [])]
    return Series(
        metric_type=raw.get("metric", {}).get("type", ""),
        metric_labels=raw.get("metric", {}).get("labels", {}),
        resource_labels=raw.get("resource", {}).get("labels", {}),
        points=sorted(points),
    )


class MonitoringClient:
    """Read alerts and time series for one project; the base URL points at a fake in evals."""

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
    def closed(self) -> bool:
        """Whether the HTTP connection pool has been released."""
        return self._http.is_closed

    def close(self) -> None:
        """Release the HTTP connection pool."""
        self._http.close()

    def __enter__(self) -> "MonitoringClient":
        """Use the client as a context manager that closes its pool on exit."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Close the pool when the with-block ends."""
        self.close()

    def _pages(self, path: str, params: dict[str, str], key: str) -> list[dict[str, Any]]:
        """GET every page of a list call and return the entries under `key`."""
        items: list[dict[str, Any]] = []
        page: dict[str, str] = {}
        while True:
            response = self._http.get(
                path,
                params={**params, **page},
                headers={"Authorization": f"Bearer {self._token()}"},
            )
            body = response.json()
            if response.is_error:
                raise MonitoringError(body.get("error", {}).get("message", response.text))
            items.extend(body.get(key, []))
            if not body.get("nextPageToken"):
                return items
            page = {"pageToken": body["nextPageToken"]}

    def alerts(self, *, opened_after: datetime) -> list[Alert]:
        """Return every alert opened at or after `opened_after`, open or closed."""
        params = {"filter": f'open_time >= "{_filter_stamp(opened_after)}"'}
        raw = self._pages(f"/v3/projects/{self._project}/alerts", params, "alerts")
        return [_alert(entry) for entry in raw]

    def time_series(self, filter: str, *, start: datetime, end: datetime) -> list[Series]:
        """Return the series matching a filter over (start, end]; the API excludes start."""
        params = {
            "filter": filter,
            "interval.startTime": rfc3339(start),
            "interval.endTime": rfc3339(end),
        }
        raw = self._pages(f"/v3/projects/{self._project}/timeSeries", params, "timeSeries")
        return [_series(entry) for entry in raw]
