"""Thin Cloud Logging v2 reader built against recorded live responses."""

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

import httpx

from .._time import rfc3339

DEFAULT_BASE_URL = "https://logging.googleapis.com"


class LoggingError(RuntimeError):
    """The Logging API refused a request; the message is the API's own."""


@dataclass(frozen=True)
class LogEntry:
    """One log entry: when, which container and service wrote it, and its text."""

    insert_id: str
    timestamp: datetime
    log_name: str
    service: str
    container_id: str
    message: str


def _entry(raw: dict[str, Any]) -> LogEntry:
    """Build a LogEntry from one entries:list result (Docker driver or plain text)."""
    payload = raw.get("jsonPayload", {})
    container = payload.get("container", {})
    return LogEntry(
        insert_id=raw.get("insertId", ""),
        timestamp=datetime.fromisoformat(raw["timestamp"]),
        log_name=raw.get("logName", ""),
        service=container.get("metadata", {}).get("com.docker.compose.service", ""),
        container_id=container.get("id", ""),
        message=payload.get("message", raw.get("textPayload", "")),
    )


def merge_continuations(entries: list[LogEntry], record_start: re.Pattern[str]) -> list[LogEntry]:
    """Join lines that do not open a new record onto the last record from the same container.
    An entry with no container (plain-text Batch, Cloud SQL, ping logs) stands alone."""
    records: list[LogEntry] = []
    last: dict[str, int] = {}
    for entry in entries:
        if not entry.container_id:
            records.append(entry)
            continue
        index = last.get(entry.container_id)
        if index is not None and not record_start.match(entry.message):
            previous = records[index]
            records[index] = replace(previous, message=f"{previous.message}\n{entry.message}")
            continue
        last[entry.container_id] = len(records)
        records.append(entry)
    return records


class LoggingClient:
    """Read log entries for one project; the base URL points at a fake in evals."""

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

    def __enter__(self) -> "LoggingClient":
        """Use the client as a context manager that closes its pool on exit."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Close the pool when the with-block ends."""
        self.close()

    def entries(self, filter: str, *, start: datetime, end: datetime) -> list[LogEntry]:
        """Return entries matching a Logging filter within [start, end], oldest first.
        The filter is untrusted text, so the window leads the query and is checked again on every entry."""
        body: dict[str, Any] = {
            "resourceNames": [f"projects/{self._project}"],
            "filter": f'timestamp>="{rfc3339(start)}" AND timestamp<="{rfc3339(end)}" AND ({filter})',
            "orderBy": "timestamp asc",
            "pageSize": 1000,
        }
        entries: list[LogEntry] = []
        while True:
            response = self._http.post(
                "/v2/entries:list",
                json=body,
                headers={"Authorization": f"Bearer {self._token()}"},
            )
            page = response.json()
            if response.is_error:
                raise LoggingError(page.get("error", {}).get("message", response.text))
            found = [_entry(raw) for raw in page.get("entries", [])]
            entries.extend(entry for entry in found if start <= entry.timestamp <= end)
            # Oldest first, so a page past the window's end means no later page can hold a match.
            if not page.get("nextPageToken") or any(entry.timestamp > end for entry in found):
                return entries
            body["pageToken"] = page["nextPageToken"]
