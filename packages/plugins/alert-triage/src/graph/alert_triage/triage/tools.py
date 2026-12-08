"""The triage agent's read-only tools over Monitoring, Logging, IAM, OSV.dev and the repository."""

import functools
import ipaddress
import json
import re
import subprocess
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Any

from langchain_core.tools import BaseTool, ToolException, tool

from .._time import utc
from ..advisories import OSVClient, OSVError, lowest_clear_version
from ..monitoring import MonitoringClient, MonitoringError, Series
from ..monitoring.error_reporting import ErrorReportingClient, ErrorReportingError, group_name
from ..monitoring.iam import IamClient, IamError
from ..monitoring.logs import LoggingClient, LoggingError, merge_continuations
from ..redact import redact_json
from ..web import WebClient, WebError
from .gate import (
    AFTER_WINDOW,
    ERROR_GROUPS_FILE,
    GCP_ALERTS_FILE,
    LOCKED_COPIES_FILE,
    URL_CHECKS_FILE,
)
from .locked import locked_copies as find_locked_copies

_REPORTED = (
    ValueError,
    MonitoringError,
    LoggingError,
    IamError,
    ErrorReportingError,
    OSVError,
    WebError,
)


def _reported(body: Callable[..., str]) -> Callable[..., str]:
    """Report a bad argument or an API refusal to the model; MaskToolResults masks either."""

    @functools.wraps(body)
    def run(*args: object, **kwargs: object) -> str:
        """Call the tool body, turning a configured argument or API error into a ToolException."""
        try:
            return body(*args, **kwargs)
        except _REPORTED as error:
            raise ToolException(str(error)) from error

    return run


def _when(value: str) -> datetime:
    """Parse an RFC 3339 time the model supplied; the clients refuse one without a timezone."""
    return datetime.fromisoformat(value)


# Alert text can ask for any time (review of PR #1660, 2026-11-09): reads stay a day either side of the email.
# Review (PR 2512, drop the date) shown invalid: Code rule 12 keeps a cap's dated incident beside it.
# Review (PR 2525, drop the note above) shown invalid: Git rule 8 keeps an invalid finding's note at its code.
INCIDENT_MARGIN = timedelta(days=1)


def incident_window(received_at: datetime) -> tuple[datetime, datetime]:
    """The span Monitoring, Logging and alert reads may cover: the margin either side of the email's receipt.
    A receipt time with no timezone is refused, since a naive window cannot be compared."""
    received = utc(received_at)
    return received - INCIDENT_MARGIN, received + INCIDENT_MARGIN


def _inside(window: tuple[datetime, datetime] | None, start: str, end: str | None = None) -> tuple[datetime, datetime]:
    """Parse the model's times, refusing any outside the alert's window, which the alert text cannot move."""
    if window is None:
        raise ValueError("this alert has no receipt time, so Monitoring and Logging reads are refused")
    first, last = utc(_when(start)), utc(_when(end)) if end is not None else window[1]
    if end is None and first > window[1]:
        raise ValueError(f"the start {first.isoformat()} is after this alert's window ends at {window[1].isoformat()}")
    if first < window[0] or last > window[1]:
        raise ValueError(f"reads cover only {window[0].isoformat()} to {window[1].isoformat()}, around this alert")
    if last < first:
        raise ValueError(f"the read ends at {last.isoformat()}, before it starts at {first.isoformat()}")
    return first, last


def _error_period(window: tuple[datetime, datetime]) -> str:
    """The broadest Error Reporting period the API offers that reaches this alert's window."""
    age = datetime.now(UTC) - window[0]
    if age <= timedelta(days=1):
        return "PERIOD_1_DAY"
    if age <= timedelta(days=7):
        return "PERIOD_1_WEEK"
    return "PERIOD_30_DAYS"


SIGNED_URL = re.compile(
    r"https?://[^\s\"'<>]+(?:X-Goog-Signature|X-Amz-Signature|Signature=|sig=)[^\s\"'<>]*",
    re.I,
)


EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]++@[\w-]++(?:\.[\w-]++)+")
# A dotted IPv4 is always masked, even inside a hostname like `10.20.30.40.example.com`.
IP = re.compile(
    r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?(?!\w)\b|"
    r"(?<![\w:.])(?=[0-9a-f:.]*:)[0-9a-f:.]+(?![\w:.])",
    re.I,
)


def _mask_ip(match: re.Match[str]) -> str:
    """Mask a token only when it parses as an IP address, never a clock time or stack address."""
    original = match[0]
    token = original.rstrip(".")
    suffix = original[len(token) :]
    if token == "::":
        return original
    host, _, port = token.rpartition(":")
    if port.isdigit() and token.count(":") == 1:
        token = host
    try:
        ipaddress.ip_address(token)
    except ValueError:
        return original
    return "[redacted:ip]" + suffix


def _safe_text(text: str) -> str:
    """A string without signed URLs, emails or IP addresses before the agent or evidence sees it."""
    return IP.sub(
        _mask_ip,
        EMAIL.sub("[redacted:email]", SIGNED_URL.sub("[redacted:signed-url]", text)),
    )


def _safe_context(value: Any) -> Any:
    """Event context with request and user identifiers and every signed URL removed."""
    if isinstance(value, str):
        return _safe_text(value)
    if isinstance(value, list):
        return [_safe_context(item) for item in value]
    if not isinstance(value, dict):
        return value
    request = dict(value.get("httpRequest") or {})
    request.pop("url", None)
    request.pop("remoteIp", None)
    kept = {name: _safe_context(item) for name, item in value.items() if name not in {"httpRequest", "user"}}
    return {**kept, **({"httpRequest": _safe_context(request)} if request else {})}


def _summary(series: Series) -> dict[str, object]:
    """Reduce a time series to what triage reads: labels, extent, extremes and false samples."""
    points = series.points
    first, last = points[0] if points else None, points[-1] if points else None
    values = [value for _, value in points]
    return {
        "metric": series.metric_type,
        "metric_labels": series.metric_labels,
        "resource_labels": series.resource_labels,
        "points": len(points),
        "first": {"time": first[0].isoformat(), "value": first[1]} if first else None,
        "last": {"time": last[0].isoformat(), "value": last[1]} if last else None,
        "min": min(values) if values else None,
        "max": max(values) if values else None,
        "false_count": sum(1 for value in values if value is False),
    }


def read_tools(
    *,
    monitoring: MonitoringClient,
    logs: LoggingClient,
    error_reports: ErrorReportingClient,
    alert_group: str | None = None,
    iam: IamClient,
    osv: OSVClient,
    repo_dir: Path,
    run_dir: Path,
    record_start: re.Pattern[str],
    window: tuple[datetime, datetime] | None,
    web: WebClient | None = None,
) -> list[BaseTool]:
    """Build the agent's tools; none writes outside the evidence, and only Error Reporting stats read
    beyond `window`, over the one-day, one-week or 30-day period they name."""
    site = web or WebClient(sites=())
    # The tool node runs one turn's calls on threads, and the evidence file is read then rewritten.
    evidence_lock = Lock()
    later: set[str] = set()  # policies with an alert after the window, for this run only

    @tool
    @_reported
    def gcp_alerts(opened_after: str) -> str:
        """List Google Cloud alerts, open and closed, opened from `opened_after` to the window's end, with policy names.
        `opened_after` is RFC 3339 with a timezone, e.g. 2026-11-05T00:00:00Z."""
        first, last = _inside(window, opened_after)  # with no end given, `last` is the window's end
        opened = monitoring.alerts(opened_after=first)
        # Monitoring filters only from the start, rounded down to the second, so both edges are clipped here.
        alerts = [a for a in opened if first <= a.open_time <= last]
        with evidence_lock:
            evidence = run_dir / GCP_ALERTS_FILE
            kept = json.loads(evidence.read_text()) if evidence.exists() else {}
            for a in alerts:
                closed = a.close_time.isoformat() if a.close_time else None
                times = {"opened": a.open_time.isoformat(), "closed": closed}
                kept[a.name] = {"state": a.state, "policy": a.policy_name, **times}
            # The agent can read this file, so a later alert only marks a policy already seen in the window;
            # the run keeps the later policies, so whichever of a turn's parallel calls writes last marks it.
            later.update(a.policy_name for a in opened if a.open_time > last)
            seen = {row["policy"] for row in kept.values() if row.get("state") != AFTER_WINDOW}
            for policy in later & seen:
                kept[f"after-window:{policy}"] = {"state": AFTER_WINDOW, "policy": policy, "opened": last.isoformat()}
            evidence.parent.mkdir(parents=True, exist_ok=True)
            evidence.write_text(json.dumps(kept, indent=1))
        return json.dumps(
            [
                {
                    "opened": a.open_time.isoformat(),
                    "closed": a.close_time.isoformat() if a.close_time else None,
                    "state": a.state,
                    "policy": a.policy_display_name,
                    "metric": a.metric_type,
                    "resource": a.resource_type,
                    "resource_labels": a.resource_labels,
                }
                for a in alerts
            ]
        )

    @tool
    @_reported
    def metric_summary(filter: str, start: str, end: str) -> str:
        """Summarize the Cloud Monitoring series matching a filter over (start, end], times RFC 3339 with a timezone.
        Per series: labels, point count, first, last, min, max, and how many samples were false (uptime checks)."""
        first, last = _inside(window, start, end)
        return json.dumps([_summary(s) for s in monitoring.time_series(filter, start=first, end=last)])

    @tool
    @_reported
    def log_records(filter: str, start: str, end: str) -> str:
        """Return Cloud Logging records matching a filter within [start, end], oldest first, times RFC 3339 with a zone.
        A traceback is joined onto the record it belongs to."""
        first, last = _inside(window, start, end)
        entries = logs.entries(filter, start=first, end=last)
        return json.dumps(
            [
                {
                    "time": r.timestamp.isoformat(),
                    "service": r.service,
                    "log": r.log_name,
                    "message": r.message,
                }
                for r in merge_continuations(entries, record_start)
            ]
        )

    @tool
    @_reported
    def error_group(group: str) -> str:
        """Read an Error Reporting group by its id or console link: status, counts and recent events.
        Never changes the group; the link in a Cloud Run alert mail names it."""
        if alert_group is None:
            raise ValueError("this alert names no Error Reporting group")
        if window is None:
            raise ValueError("this alert has no receipt time, so Error Reporting reads are refused")
        wanted = group_name(error_reports.project, alert_group)
        if group_name(error_reports.project, group) != wanted:
            raise ValueError("this alert names a different Error Reporting group")
        found = error_reports.group(wanted)
        period = _error_period(window)
        uncovered = window[0] < datetime.now(UTC) - timedelta(days=30)
        stats = next(
            (
                row
                for row in error_reports.group_stats(
                    group_id=found.group_id,
                    parent=found.name.rsplit("/groups/", 1)[0],
                    period=period,
                )
                if row.group.name == found.name
            ),
            None,
        )
        events = [
            event
            for event in error_reports.events(found.name, group=found, period=period)
            if event.event_time is not None and window[0] <= event.event_time <= window[1]
        ]
        payload = redact_json(
            {
                "group": {
                    "id": found.group_id,
                    "name": found.name,
                    "resolution_status": found.resolution_status,
                },
                "window_uncovered": uncovered,
                "stats": {
                    "period": period,
                    "count": stats.count if stats else None,
                    "affected_users": stats.affected_users if stats else None,
                    "first_seen": stats.first_seen.isoformat() if stats and stats.first_seen else None,
                    "last_seen": stats.last_seen.isoformat() if stats and stats.last_seen else None,
                },
                "events": [
                    {
                        "time": event.event_time.isoformat() if event.event_time else None,
                        "service": event.service,
                        "message": _safe_text(event.message),
                        "context": _safe_context(event.context),
                    }
                    for event in events
                ],
            }
        )
        with evidence_lock:
            evidence = run_dir / ERROR_GROUPS_FILE
            kept = json.loads(evidence.read_text()) if evidence.exists() else {}
            kept[found.name] = payload
            evidence.parent.mkdir(parents=True, exist_ok=True)
            evidence.write_text(json.dumps(kept, indent=1))
        return json.dumps(payload)

    @tool
    @_reported
    def iam_policy(member: str) -> str:
        """List the live project IAM bindings (role, members, condition) whose members contain `member`, e.g.
        `alert-triage-reader@` or `serviceAccount:ge-batch-worker@`; an empty `member` lists every binding."""
        return json.dumps([b for b in iam.bindings() if any(member in m for m in b.get("members", []))])

    @tool
    @_reported
    def locked_copies(package: str) -> str:
        """List every lockfile copy of a package checked against OSV.dev only: path, version, vulnerable, lowest fixing
        version (null: no fix) and advisory IDs. No rows: absent. Full list: /evidence/locked-copies.json."""
        rows, full = [], []
        for copy in find_locked_copies(repo_dir, package):
            found = osv.affecting(package, copy.ecosystem, copy.version)
            row = {
                "path": copy.path,
                "version": copy.version,
                "vulnerable": bool(found),
                "floor": lowest_clear_version(copy.version, found),
                "advisories": [a.id for a in found],
            }
            rows.append(row)
            full.append({**row, "detail": [asdict(a) for a in found]})
        with evidence_lock:
            evidence = run_dir / LOCKED_COPIES_FILE
            kept = json.loads(evidence.read_text()) if evidence.exists() else {}
            kept[package] = full
            evidence.parent.mkdir(parents=True, exist_ok=True)
            evidence.write_text(json.dumps(kept, indent=1))
        return json.dumps(rows)

    @tool
    @_reported
    def url_status(url: str) -> str:
        """Read one URL on this source's sites, without following redirects: status, redirect target, whether
        robots.txt lets Googlebot in, and a page's canonical and robots tag. One call per URL."""
        found = site.status(url)
        with evidence_lock:
            evidence = run_dir / URL_CHECKS_FILE
            kept = json.loads(evidence.read_text()) if evidence.exists() else {}
            kept[url] = found
            evidence.parent.mkdir(parents=True, exist_ok=True)
            evidence.write_text(json.dumps(kept, indent=1))
        return json.dumps(found)

    @tool
    @_reported
    def git_history(text: str) -> str:
        """Search the repository's commit messages for text, newest first: each match's short hash, date and subject.
        Use a package, policy or issue ID."""
        result = subprocess.run(
            ["git", "-C", str(repo_dir), "log", "-i", "-F", f"--grep={text}", "--format=%h %cs %s"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise ValueError(result.stderr.strip())
        return result.stdout

    tools: list[BaseTool] = [
        gcp_alerts,
        metric_summary,
        log_records,
        error_group,
        iam_policy,
        locked_copies,
        git_history,
        url_status,
    ]
    for each in tools:
        each.handle_tool_error = True
    return tools
