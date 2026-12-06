"""The fake Gmail (`contracts/gmail.md`): one mailbox's labels, mail, history and watch, for intake and a run."""

from __future__ import annotations

import copy
import re
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import parse_qs

from exchange import Answer, Call, Log, auth_credential, google_refusal, whole

ME = "/gmail/v1/users/me"
MESSAGE = re.compile(r"/messages/([^/]+)")
MODIFY = re.compile(r"/messages/([^/]+)/modify")
#: The labels Gmail puts on mail as it arrives; a scenario's own labels are added to them.
ARRIVING = ("UNREAD", "INBOX")


#: Gmail's recorded answer to a history cursor it no longer keeps and to a message that is gone.
NOT_FOUND = google_refusal(404, "NOT_FOUND", "Requested entity was not found.", "notFound")


class Gmail:
    """A mailbox the world delivers mail to and the plugin reads, labels and watches."""

    #: The host this fake answers for, the contract's `Fake answers for:` line.
    HOSTS = ("gmail.googleapis.com",)

    def __init__(
        self,
        log: Log,
        *,
        address: str,
        authorized: Callable[[str], bool],
        labels: Iterable[str],
        history_id: int = 1000,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Hold the mailbox's address, its user labels and the check of an access token."""
        self._log = log
        self._address = address
        self._authorized = authorized
        self._clock = clock
        self._labels: dict[str, str] = {}
        for name in dict.fromkeys(labels):
            self._new_label(name)
        #: History before this id is not kept: a cursor below it gets Gmail's 404.
        self._floor = history_id
        self._history_id = history_id
        self._history: list[dict[str, Any]] = []
        self._messages: dict[str, dict[str, Any]] = {}
        self._watch: dict[str, Any] | None = None
        self._lock = threading.Lock()

    def _new_label(self, name: str) -> str:
        """Add a user label and return its id."""
        self._labels[name] = f"Label_{len(self._labels) + 1}"
        return self._labels[name]

    def deliver(self, message: dict[str, Any], labels: Iterable[str]) -> int:
        """Put one mail in the mailbox under these label names; return the history id it was added at."""
        with self._lock:
            label_ids = [*ARRIVING, *(self._labels[name] for name in labels)]
            if message["id"] in self._messages:
                raise ValueError(f"the mailbox already holds a message {message['id']}")
            self._history_id += 1
            stored = copy.deepcopy(message)
            stored["labelIds"] = label_ids
            stored["historyId"] = str(self._history_id)
            stored.setdefault("threadId", stored["id"])
            stored.setdefault("internalDate", str(int(self._clock() * 1000)))
            self._messages[stored["id"]] = stored
            added = {"id": stored["id"], "threadId": stored["threadId"], "labelIds": list(stored["labelIds"])}
            self._history.append({"id": self._history_id, "message": added})
            return self._history_id

    def state(self) -> dict[str, Any]:
        """The labels, each message's labels by name, the last watch and the current history id."""
        with self._lock:
            names = {label_id: name for name, label_id in self._labels.items()}
            mail = {
                key: [names.get(label_id, label_id) for label_id in message["labelIds"]]
                for key, message in self._messages.items()
            }
            return {
                "labels": dict(self._labels),
                "messages": mail,
                "watch": copy.deepcopy(self._watch),
                "history_id": self._history_id,
            }

    def answer(self, call: Call) -> Answer:
        """Answer one request, one at a time, so the log's order is the order the mailbox changed."""
        bearer = auth_credential(call.headers.get("authorization", ""), "bearer")
        with self._lock:
            authorized = bearer is not None and self._authorized(bearer)
            if call.host not in self.HOSTS:
                entry: dict[str, Any] = {"method": "unknown_host", "host": call.host, "path": call.path}
                answer = NOT_FOUND
            elif not authorized:
                entry = {"method": "unauthorized", "verb": call.method, "path": call.path}
                answer = google_refusal(401, "UNAUTHENTICATED", "Invalid Credentials", "authError")
            else:
                entry, answer = self._route(call)
            self._log.add("gmail", {**entry, "authorized": authorized, "status": answer.status})
            return Answer(answer.status, copy.deepcopy(answer.body))

    def _route(self, call: Call) -> tuple[dict[str, Any], Answer]:
        """Find the call's handler; a call this fake does not answer yet is a logged 404."""
        path = call.path.removeprefix(ME) if call.path.startswith(ME) else ""
        query = {key: values[-1] for key, values in parse_qs(call.query).items()}
        body = call.json()
        sent = body if isinstance(body, dict) else {}
        modify, message = MODIFY.fullmatch(path), MESSAGE.fullmatch(path)
        match (call.method, path):
            case ("GET", "/labels"):
                listed = [{"id": label_id, "name": name, "type": "user"} for name, label_id in self._labels.items()]
                return {"method": "labels.list"}, Answer(200, {"labels": listed})
            case ("POST", "/labels"):
                return self._create_label(sent.get("name"))
            case ("GET", "/profile"):
                return {"method": "profile"}, Answer(200, self._profile())
            case ("POST", "/watch"):
                return self._start_watch(sent)
            case ("GET", "/history"):
                return self._added(query)
            # Review (OpenCodeReview, 2026-12-05), not changed: `search_first` (`q`+`maxResults`), `format=metadata`,
            # and `/settings/filters` are only called by the Settings Sources card (`src/intake/sources.py`), never by
            # eval intake, closing or renewal; they are intentionally logged 404s per `evals/apps/contracts/gmail.md`.
            case ("GET", "/messages") if set(query) <= {"labelIds", "q", "pageToken"} and "labelIds" in query:
                return self._list(query)
            case ("POST", _) if modify:
                return self._modify(modify[1], sent if isinstance(body, dict) else {"addLabelIds": None})
            case ("GET", _) if message and query.get("format") == "full":
                found = self._messages.get(message[1])
                return {"method": "messages.get", "message": message[1]}, Answer(200, found) if found else NOT_FOUND
        return {"method": "unknown", "verb": call.method, "path": call.path, "query": sorted(query)}, NOT_FOUND

    def _profile(self) -> dict[str, Any]:
        """The mailbox's address and its current history id, as `profile.json` has them."""
        total = len(self._messages)
        return {
            "emailAddress": self._address,
            "messagesTotal": total,
            "threadsTotal": len({message["threadId"] for message in self._messages.values()}),
            "historyId": str(self._history_id),
        }

    def _create_label(self, name: Any) -> tuple[dict[str, Any], Answer]:
        """Add a label; a name the mailbox has is the 409 the plugin recovers from."""
        entry = {"method": "labels.create", "label": name}
        if not isinstance(name, str) or not name:
            return entry, google_refusal(400, "INVALID_ARGUMENT", "Invalid label name", "invalidArgument")
        if name in self._labels:
            return entry, google_refusal(409, "ABORTED", "Label name exists or conflicts", "aborted")
        return entry, Answer(200, {"id": self._new_label(name), "name": name})

    def _start_watch(self, sent: dict[str, Any]) -> tuple[dict[str, Any], Answer]:
        """Keep the last watch; it must name a topic and labels the mailbox has."""
        topic, label_ids = sent.get("topicName"), sent.get("labelIds")
        entry = {"method": "watch", "topic": topic, "labels": self._names(label_ids)}
        known = [*self._labels.values()]
        if not isinstance(label_ids, list) or not all(label_id in known for label_id in label_ids):
            return entry, google_refusal(400, "INVALID_ARGUMENT", "Invalid watch request", "invalidArgument")
        if not isinstance(topic, str) or not topic or sent.get("labelFilterBehavior") != "include":
            return entry, google_refusal(400, "INVALID_ARGUMENT", "Invalid watch request", "invalidArgument")
        self._watch = {"topicName": topic, "labelIds": list(label_ids)}
        expires = int((self._clock() + 7 * 24 * 3600) * 1000)
        return entry, Answer(200, {"historyId": str(self._history_id), "expiration": str(expires)})

    def _added(self, query: dict[str, str]) -> tuple[dict[str, Any], Answer]:
        """The mail added under one label after a cursor, in one page; a cursor below the floor is 404."""
        entry = {
            "method": "history.list",
            "start": query.get("startHistoryId"),
            "label": self._name(query.get("labelId")),
        }
        start = whole(query.get("startHistoryId", ""))
        if start is None or query.get("historyTypes") != "messageAdded":
            return entry, google_refusal(400, "INVALID_ARGUMENT", "Invalid history request", "invalidArgument")
        # Review (headless, 2026-11-15), not changed: a cursor ahead of the mailbox gets an empty page.
        # What Gmail answers to one is not recorded, and the plugin only sends cursors Gmail gave it.
        if start < self._floor:
            return entry, NOT_FOUND
        records = [
            {
                "id": str(record["id"]),
                "messages": [_ref(record["message"])],
                "messagesAdded": [{"message": record["message"]}],
            }
            for record in self._history
            if record["id"] > start and query.get("labelId", "INBOX") in record["message"]["labelIds"]
        ]
        body: dict[str, Any] = {"history": records} if records else {}
        return entry, Answer(200, {**body, "historyId": str(self._history_id)})

    def _list(self, query: dict[str, str]) -> tuple[dict[str, Any], Answer]:
        """Every message under one label, newest first, in one page; `q` takes `after:<epoch seconds>` only."""
        entry = {"method": "messages.list", "label": self._name(query["labelIds"]), "q": query.get("q")}
        asked = query.get("q", "after:0")
        after = whole(asked.removeprefix("after:")) if asked.startswith("after:") else None
        if after is None:
            return entry, google_refusal(400, "INVALID_ARGUMENT", "This fake reads `after:` only", "invalidArgument")
        found = [
            message
            for message in self._messages.values()
            if query["labelIds"] in message["labelIds"] and int(message["internalDate"]) / 1000 > after
        ]
        found.sort(key=lambda message: int(message["internalDate"]), reverse=True)
        body: dict[str, Any] = {"messages": [_ref(message) for message in found]} if found else {}
        return entry, Answer(200, {**body, "resultSizeEstimate": len(found)})

    def _modify(self, message_id: str, sent: dict[str, Any]) -> tuple[dict[str, Any], Answer]:
        """Add and remove labels on one message; a label id the mailbox lacks changes nothing."""
        add, remove = sent.get("addLabelIds", []), sent.get("removeLabelIds", [])
        entry = {
            "method": "messages.modify",
            "message": message_id,
            "add": self._names(add),
            "remove": self._names(remove),
        }
        message = self._messages.get(message_id)
        if message is None:
            return entry, NOT_FOUND
        known = [*self._labels.values(), *ARRIVING]
        listed = isinstance(add, list) and isinstance(remove, list)
        if not listed or not all(label_id in known for label_id in [*add, *remove]):
            return entry, google_refusal(400, "INVALID_ARGUMENT", "Invalid label", "invalidArgument")
        kept = [label_id for label_id in message["labelIds"] if label_id not in remove]
        message["labelIds"] = [*kept, *(label_id for label_id in dict.fromkeys(add) if label_id not in kept)]
        return entry, Answer(200, {**_ref(message), "labelIds": list(message["labelIds"])})

    def _name(self, label_id: Any) -> Any:
        """A label's name for the log, or what was sent when the mailbox has no such label."""
        return next((name for name, known in self._labels.items() if known == label_id), label_id)

    def _names(self, label_ids: Any) -> Any:
        """Label names for the log, or what was sent when it is not a list."""
        return [self._name(label_id) for label_id in label_ids] if isinstance(label_ids, list) else label_ids


def _ref(message: dict[str, Any]) -> dict[str, Any]:
    """A message as a list names it."""
    return {"id": message["id"], "threadId": message["threadId"]}
