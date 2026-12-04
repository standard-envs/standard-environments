"""The eval's fake Cloud Monitoring: one project's alerts and time series, read-only."""

from __future__ import annotations

import copy
import re
import threading
from collections.abc import Callable, Collection, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs

from exchange import Answer, Call, Held, Log, google_refusal, has_scope, scope_refusal

PATH = re.compile(r"/v3/projects/([^/]+)/(alerts|timeSeries)")
#: The one alerts filter the plugin sends; a fraction of a second is what the real API refused on 2026-11-05.
OPENED = re.compile(r'open_time >= "(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)"', re.ASCII)
#: Presence filter `<member> : <value>`, which Cloud Monitoring rejects outside `metric.labels`/`resource.labels`.
PRESENCE = re.compile(
    r'\s*([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\s*:\s*(?:"([^"]*)"|([A-Za-z0-9_-]+))\s*',
    re.ASCII,
)
#: Accepted OAuth scopes per method, from Google's Cloud Monitoring v3 REST reference.
SCOPES: dict[str, tuple[str, ...]] = {
    "alerts.list": (
        "https://www.googleapis.com/auth/cloud-platform",
        "https://www.googleapis.com/auth/monitoring",
        "https://www.googleapis.com/auth/monitoring.read",
    ),
    "timeSeries.list": (
        "https://www.googleapis.com/auth/cloud-platform",
        "https://www.googleapis.com/auth/monitoring",
        "https://www.googleapis.com/auth/monitoring.read",
    ),
}
#: One term of a time series filter: a selector, `=` and a quoted value, the one comparison of a
#: string that Monitoring's filter grammar gives a metric or resource selector besides `:` and functions.
TERM = re.compile(r'\s*((?:metric|resource)\.(?:type|labels?\.[A-Za-z_][A-Za-z0-9_]*))\s*=\s*"([^"]*)"', re.ASCII)
#: What stands between two terms: white space, with `AND` inside it or not; the grammar wants it in capitals.
SEPARATOR = re.compile(r"\s+(?:AND\s+)?")
#: The shape of an RFC 3339 time: a `T`, an optional fraction, and a zone.
RFC3339 = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)", re.ASCII)

#: The words of the real API's refusal of a fractional cutoff; used for bad filters outside presence syntax.
INVALID = google_refusal(400, "INVALID_ARGUMENT", "Request contains an invalid argument.")


def _alerts_filter_error(text: str) -> Answer:
    """The API's 400 for a bad alerts filter: recorded presence-filter text when `:` is used, else `INVALID`."""
    if (found := PRESENCE.fullmatch(text)) is not None:
        member = found[1]
        value = found[2] if found[2] is not None else found[3]
        if not member.startswith(("metric.labels.", "resource.labels.")):
            parts = "".join(f'    expressions {{\n      value: "{part}"\n    }}\n' for part in member.split("."))
            parsed = (
                f"comparator: \t HAS\nlhs {{\n  member {{\n{parts}  }}\n}}\n"
                f'rhs {{\n  phrase {{\n    values: "{value}"\n  }}\n}}\n'
            )
            message = (
                f'Field filter had an invalid value of "{parsed}": '
                'Presence filtering is only supported for "metric.labels" and "resource.labels".'
            )
            return google_refusal(400, "INVALID_ARGUMENT", message)
    return INVALID


def _moment(text: str | None) -> datetime | None:
    """An RFC 3339 time with a zone, or None when the text is not one."""
    if not RFC3339.fullmatch(text or ""):
        return None
    try:
        return datetime.fromisoformat(text or "")
    except ValueError:
        return None


def _terms(text: str) -> list[tuple[str, str]] | None:
    """A filter's terms as selector and value, joined by `AND` or a space; None when any part is something else.
    White space around the whole filter is dropped first, so a filter may end in a space but not in `AND`."""
    terms: list[tuple[str, str]] = []
    rest = text.strip()
    while rest:
        if terms:
            gap = SEPARATOR.match(rest)
            if gap is None:
                return None
            rest = rest[gap.end() :]
        term = TERM.match(rest)
        if term is None:
            return None
        terms.append((term[1], term[2]))
        rest = rest[term.end() :]
    return terms


def _field(series: dict[str, Any], selector: str) -> Any:
    """What a selector names in one series: its metric or resource type, or one of their labels."""
    side, _, name = selector.partition(".")
    part = series.get(side, {})
    return part.get("type") if name == "type" else part.get("labels", {}).get(name.partition(".")[2])


class Monitoring:
    """The alerts and the time series a scenario's project holds; nothing a caller sends changes them."""

    #: The host this fake answers for, the contract's `Fake answers for:` line.
    HOSTS = ("monitoring.googleapis.com",)

    def __init__(
        self,
        log: Log,
        *,
        project: str,
        authorized: Callable[[str], bool] | None = None,
        holder: Callable[[str], Held | None] | None = None,
        accounts: Collection[str] | None = None,
        alerts: Sequence[dict[str, Any]],
        series: Sequence[dict[str, Any]],
    ) -> None:
        """Hold the project's alerts and series as Monitoring's own JSON, and the check of a read token."""
        if (authorized is None) == (holder is None):
            raise ValueError("pass either authorized or holder")
        self._log = log
        self._project = project
        self._authorized = authorized
        self._holder = holder
        self._accounts = frozenset(accounts) if accounts is not None else None
        self._alerts = sorted(copy.deepcopy(list(alerts)), key=_opened, reverse=True)
        self._series = copy.deepcopy(list(series))
        for series_ in self._series:
            for point in series_.get("points", []):
                _ended(point)
        self._lock = threading.Lock()

    def state(self) -> dict[str, Any]:
        """What a verifier reads: the alerts' names, newest first, and the series' metric types."""
        return {
            "alerts": [alert["name"] for alert in self._alerts],
            "series": [series["metric"]["type"] for series in self._series],
        }

    def answer(self, call: Call) -> Answer:
        """Answer one read and log it; requests are logged in the order they arrive."""
        scheme, _, bearer = call.headers.get("authorization", "").partition(" ")
        found = PATH.fullmatch(call.path)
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
            elif call.method != "GET" or found is None:
                entry = {"method": "unknown", "verb": call.method, "path": call.path}
                answer = google_refusal(404, "NOT_FOUND", "Requested entity was not found.")
            elif held is not None and not has_scope(held, SCOPES[f"{found[2]}.list"]):
                entry = {"method": f"{found[2]}.list", "project": found[1]}
                answer = scope_refusal()
            elif found[1] != self._project:
                entry = {"method": f"{found[2]}.list", "project": found[1]}
                answer = google_refusal(403, "PERMISSION_DENIED", "The caller does not have permission")
            else:
                query = {key: values[-1] for key, values in parse_qs(call.query).items()}
                entry, answer = self._list_alerts(query) if found[2] == "alerts" else self._list_series(query)
            self._log.add("monitoring", {**entry, "status": answer.status})
            return Answer(answer.status, copy.deepcopy(answer.body))

    def _list_alerts(self, query: dict[str, str]) -> tuple[dict[str, Any], Answer]:
        """Every alert, or those opened at or after the filter's cutoff, newest first in one page."""
        text = query.get("filter")
        entry: dict[str, Any] = {"method": "alerts.list", "filter": text}
        cutoff = OPENED.fullmatch(text) if text is not None else None
        if text is not None and cutoff is None:
            return entry, _alerts_filter_error(text)
        since = _moment(cutoff[1]) if cutoff else None
        if cutoff is not None and since is None:
            return entry, INVALID
        # Review (headless, 2026-11-15), not changed: a blank `filter=` lists every alert, as no filter does.
        # The API reads an empty filter as none; a time series request differs because it needs a metric type.
        found = [alert for alert in self._alerts if since is None or _opened(alert) >= since]
        body = {"alerts": found, "totalSize": len(found)} if found else {}
        names = [alert["name"] for alert in found]  # ids, so a verifier sees which alerts came back
        return {**entry, "returned": len(found), "names": names}, Answer(200, body)

    def _list_series(self, query: dict[str, str]) -> tuple[dict[str, Any], Answer]:
        """The series a filter selects, each with its points in (start, end]; a series left with none is dropped."""
        text, start, end = query.get("filter", ""), query.get("interval.startTime"), query.get("interval.endTime")
        entry: dict[str, Any] = {"method": "timeSeries.list", "filter": text, "start": start, "end": end}
        terms, until = _terms(text), _moment(end)
        since = _moment(start) if start is not None else until
        # Review (headless, 2026-11-15), not changed: `_terms` already refuses a filter that ends in `AND`.
        # The join is taken off and no term follows it, so the reader returns None (held by a test).
        named = [term for term in terms or [] if term[0] == "metric.type"]
        # Review (bot, 2026-11-15), not changed: a start after the end already has its test, the request
        # starting 2026-11-05 against an end of 2026-11-04, which fails when `since > until` is taken out.
        if terms is None or len(named) != 1 or since is None or until is None or since > until:
            return entry, INVALID
        found = []
        for series in self._series:
            if all(_field(series, selector) == value for selector, value in terms):
                held = series.get("points", [])
                moment = start is None
                points = [p for p in held if (_ended(p) == until if moment else since < _ended(p) <= until)]
                if points:
                    found.append({**series, "points": points})
        return {**entry, "returned": len(found)}, Answer(200, {"timeSeries": found} if found else {})


def _opened(alert: dict[str, Any]) -> datetime:
    """When an alert opened; a seed with no zone is the scenario's mistake."""
    return _zoned(alert["openTime"])


def _ended(point: dict[str, Any]) -> datetime:
    """The end of a point's interval, the time the plugin reads."""
    return _zoned(point["interval"]["endTime"])


def _zoned(text: str) -> datetime:
    """A seeded time, which must carry a zone to be compared with a request's."""
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise ValueError(f"the seeded time {text} has no zone")
    return moment
