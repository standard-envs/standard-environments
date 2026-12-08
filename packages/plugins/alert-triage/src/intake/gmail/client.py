"""Thin Gmail reader and labeler built against recorded live responses."""

from __future__ import annotations

import base64
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any

import httpx

DEFAULT_BASE_URL = "https://gmail.googleapis.com"
_ME = "/gmail/v1/users/me"
_HIDDEN_TAGS = {"head", "script", "style"}


class GmailError(RuntimeError):
    """The Gmail API refused a request; the message is the API's own."""

    def __init__(self, message: str, status: int = 0) -> None:
        """Keep the HTTP status, so a missing permission (403) can be told apart."""
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Filter:
    """One Gmail filter as far as the sources read it: whom it matches, what it labels."""

    id: str
    sender: str
    add_label_ids: tuple[str, ...]
    #: Whether `from` is its only condition, so it matches all of the sender's mail.
    only_from: bool = True
    #: Whether adding labels is all it does (no archiving, forwarding or removing labels).
    only_labels: bool = True


class QuotaExceeded(GmailError):
    """Gmail refused the call for a rate limit: a 429, or the reason `rateLimitExceeded` its
    403 for the mailbox's per-minute allowance carries (recorded 2026-11-12)."""


def _refusal(body: dict[str, Any], response: httpx.Response) -> GmailError:
    """The error for a refused call: `QuotaExceeded` for a rate limit, else the API's own message."""
    error = body.get("error", {})
    reasons = {item.get("reason") for item in error.get("errors", [])}
    limited = response.status_code == 429 or "rateLimitExceeded" in reasons
    kind = QuotaExceeded if limited else GmailError
    return kind(str(error.get("message", response.text)), response.status_code)


class HistoryExpired(GmailError):
    """The stored cursor is older than Gmail keeps history (a 404 on history.list)."""


class MessageGone(GmailError):
    """The message has left the mailbox since Gmail listed it (a 404 on messages.get)."""


@dataclass(frozen=True)
class Label:
    """One Gmail label; `name` is its display name, as in `Aikidio`."""

    id: str
    name: str


@dataclass(frozen=True)
class History:
    """Messages added since a cursor, oldest first, and the cursor to store next."""

    message_ids: list[str]
    history_id: int
    #: The history record each message was added at; a cursor at an earlier record reads it again.
    added_at: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Message:
    """One message: `headers` keeps the topmost value per lowercased name, `links` each href."""

    id: str
    thread_id: str
    history_id: int
    received_at: datetime
    label_ids: list[str]
    headers: dict[str, str]
    text: str
    links: list[str] = field(default_factory=list)


class _VisibleText(HTMLParser):
    """Collects the text a reader would see in an HTML email, and where its links go."""

    def __init__(self) -> None:
        """Start with no text and outside any hidden tag."""
        super().__init__()
        self.chunks: list[str] = []
        self.links: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Enter a hidden tag, and keep a link's target."""
        if tag in _HIDDEN_TAGS:
            self._hidden += 1
        href = dict(attrs).get("href") if tag == "a" else None
        if href:
            self.links.append(href)

    def handle_endtag(self, tag: str) -> None:
        """Leave a hidden tag."""
        if tag in _HIDDEN_TAGS and self._hidden:
            self._hidden -= 1

    def handle_data(self, data: str) -> None:
        """Keep text outside hidden tags."""
        if not self._hidden and data.strip():
            self.chunks.append(data.strip())


def _decoded(data: str) -> bytes:
    """Decode Gmail's unpadded base64url."""
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _body_of(payload: dict[str, Any], mime_type: str) -> str | None:
    """Return the first body of `mime_type` in a MIME tree, decoded."""
    data = payload.get("body", {}).get("data")
    if payload.get("mimeType") == mime_type and data:
        return _decoded(data).decode("utf-8", "replace")
    for part in payload.get("parts", []):
        found = _body_of(part, mime_type)
        if found is not None:
            return found
    return None


def _text_and_links(payload: dict[str, Any]) -> tuple[str, list[str]]:
    """Return the plain body, or else the HTML's visible text, and the HTML's links."""
    parser = _VisibleText()
    parser.feed(_body_of(payload, "text/html") or "")
    plain = _body_of(payload, "text/plain")
    return plain if plain is not None else "\n".join(parser.chunks), parser.links


def _headers(payload: dict[str, Any]) -> dict[str, str]:
    """Index headers by lowercased name; Gmail adds its own trace headers at the top."""
    found: dict[str, str] = {}
    for header in payload.get("headers", []):
        found.setdefault(header["name"].lower(), header["value"])
    return found


class GmailClient:
    """Read and label one mailbox; the base URL points at the world's fake in evals."""

    def __init__(
        self,
        *,
        token: Callable[[], str],
        base_url: str = DEFAULT_BASE_URL,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        """Bind a bearer-token source and the API host."""
        self._token = token
        self._http = httpx.Client(base_url=base_url, transport=transport, timeout=30.0)
        self._labels: list[Label] | None = None

    def close(self) -> None:
        """Release the HTTP connection pool."""
        self._http.close()

    def __enter__(self) -> GmailClient:
        """Use the client as a context manager that closes its pool on exit."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Close the pool when the with-block ends."""
        self.close()

    def _call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """Send one authorized request and return the response unchecked."""
        headers = {"Authorization": f"Bearer {self._token()}"}
        return self._http.request(method, f"{_ME}{path}", headers=headers, **kwargs)

    def _checked(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        """Send one request and return its body, raising the API's message on refusal."""
        response = self._call(method, path, **kwargs)
        body: dict[str, Any] = response.json()
        if response.is_error:
            raise _refusal(body, response)
        return body

    def labels(self) -> list[Label]:
        """Return every label in the mailbox, listed once for this client's lifetime."""
        if self._labels is None:
            body = self._checked("GET", "/labels")
            self._labels = [Label(id=raw["id"], name=raw["name"]) for raw in body["labels"]]
        return list(self._labels)

    def label_id(self, name: str) -> str | None:
        """Return the id of the label called `name`, if it exists."""
        return next((label.id for label in self.labels() if label.name == name), None)

    def ensure_label(self, name: str) -> str:
        """Return the id of the label called `name`, creating it if needed."""
        existing = self.label_id(name)
        if existing is not None:
            return existing
        response = self._call("POST", "/labels", json={"name": name})
        if response.status_code == 409:  # another job created it between the two calls
            self._labels = None  # so the list is read again, with the other job's label in it
            created = self.label_id(name)
            if created is not None:
                return created
        body: dict[str, Any] = response.json()
        if response.is_error:
            raise _refusal(body, response)
        if self._labels is not None:
            self._labels.append(Label(id=str(body["id"]), name=name))
        return str(body["id"])

    def label(self, message_id: str, label: str, *, remove: Sequence[str] = ()) -> None:
        """Add the label called `label` to one message, and take the `remove` labels off it."""
        change: dict[str, list[str]] = {"addLabelIds": [self.ensure_label(label)]}
        ids = {item.name: item.id for item in self.labels()} if remove else {}
        if removed := [ids[name] for name in remove if name in ids]:
            change["removeLabelIds"] = removed
        self._checked("POST", f"/messages/{message_id}/modify", json=change)

    def added_since(self, start_history_id: int, label_id: str) -> History:
        """Return messages added under one label since a cursor."""
        params: dict[str, str | int] = {
            "startHistoryId": start_history_id,
            "historyTypes": "messageAdded",
            "labelId": label_id,
        }
        message_ids: dict[str, int] = {}
        while True:
            response = self._call("GET", "/history", params=params)
            body = response.json()
            if response.status_code == 404:
                raise HistoryExpired(body.get("error", {}).get("message", response.text))
            if response.is_error:
                raise _refusal(body, response)
            for record in body.get("history", []):
                for added in record.get("messagesAdded", []):
                    message_ids.setdefault(added["message"]["id"], int(record["id"]))
            if not body.get("nextPageToken"):
                return History(list(message_ids), int(body["historyId"]), message_ids)
            params["pageToken"] = body["nextPageToken"]

    def address(self) -> str:
        """Return the mailbox's own address."""
        return str(self._checked("GET", "/profile")["emailAddress"])

    def watch(self, topic: str, label_ids: list[str]) -> tuple[int, datetime]:
        """Start or renew the push watch on these labels and return history id and expiry."""
        request = {"topicName": topic, "labelIds": label_ids, "labelFilterBehavior": "include"}
        body = self._checked("POST", "/watch", json=request)
        return int(body["historyId"]), datetime.fromtimestamp(int(body["expiration"]) / 1000, UTC)

    def history_id(self) -> int:
        """Return the mailbox's current history id."""
        return int(self._checked("GET", "/profile")["historyId"])

    def message_ids(self, label_id: str, *, after: datetime | None = None) -> list[str]:
        """Return every message id under one label, newest first, from `after` when given."""
        params: dict[str, str] = {"labelIds": label_id}
        if after is not None:
            params["q"] = f"after:{int(after.timestamp())}"
        found: list[str] = []
        while True:
            body = self._checked("GET", "/messages", params=params)
            found.extend(raw["id"] for raw in body.get("messages", []))
            if not body.get("nextPageToken"):
                return found
            params["pageToken"] = body["nextPageToken"]

    def message(self, message_id: str) -> Message:
        """Return one message with its headers and readable text."""
        response = self._call("GET", f"/messages/{message_id}", params={"format": "full"})
        raw: dict[str, Any] = response.json()
        if response.status_code == 404:
            raise MessageGone(raw.get("error", {}).get("message", response.text))
        if response.is_error:
            raise _refusal(raw, response)
        text, links = _text_and_links(raw["payload"])
        return Message(
            id=raw["id"],
            thread_id=raw["threadId"],
            history_id=int(raw["historyId"]),
            received_at=datetime.fromtimestamp(int(raw["internalDate"]) / 1000, UTC),
            label_ids=raw.get("labelIds", []),
            headers=_headers(raw["payload"]),
            text=text,
            links=links,
        )

    def filters(self) -> list[Filter]:
        """Return the mailbox's filters that match on a sender address."""
        body = self._checked("GET", "/settings/filters")
        return [
            Filter(
                raw["id"],
                raw["criteria"]["from"].lower(),
                tuple(raw.get("action", {}).get("addLabelIds", ())),
                only_from=set(raw["criteria"]) == {"from"},
                only_labels=set(raw.get("action", {})) <= {"addLabelIds"},
            )
            for raw in body.get("filter", [])
            if raw.get("criteria", {}).get("from")
        ]

    def create_filter(self, sender: str, label_id: str) -> str:
        """Label every new email from `sender`; return the filter's id."""
        body = {"criteria": {"from": sender}, "action": {"addLabelIds": [label_id]}}
        return str(self._checked("POST", "/settings/filters", json=body)["id"])

    def delete_filter(self, filter_id: str) -> None:
        """Remove one filter; the labels it set stay on the mail."""
        response = self._call("DELETE", f"/settings/filters/{filter_id}")
        if response.is_error and response.status_code != 404:
            raise GmailError(response.text, response.status_code)

    def search_first(self, query: str) -> str | None:
        """Return the id of the newest email a Gmail search finds, if any."""
        body = self._checked("GET", "/messages", params={"q": query, "maxResults": 1})
        found = body.get("messages", [])
        return str(found[0]["id"]) if found else None

    def latest_from(self, sender: str) -> str | None:
        """Return the id of the newest email from `sender`, if there is one."""
        return self.search_first(f"from:{sender}")

    def metadata(self, message_id: str) -> tuple[dict[str, str], datetime]:
        """Return one message's From, Subject and Authentication-Results, and when it came."""
        names = ["From", "Subject", "Authentication-Results"]
        raw = self._checked("GET", f"/messages/{message_id}", params={"format": "metadata", "metadataHeaders": names})
        return _headers(raw["payload"]), datetime.fromtimestamp(int(raw["internalDate"]) / 1000, UTC)

    def raw_message(self, message_id: str) -> bytes:
        """Return one message's original RFC 822 bytes."""
        body = self._checked("GET", f"/messages/{message_id}", params={"format": "raw"})
        return _decoded(body["raw"])
