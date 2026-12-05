"""The fake Slack (`../../world/slack.md`): the two chat calls the plugin makes, over one channel store."""

from __future__ import annotations

import copy
import json
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import suppress
from typing import Any
from urllib.parse import parse_qs

from exchange import Answer, Call, Log, auth_credential

#: A bot's own ids in an answer; the plugin reads none of them.
BOT = {"user": "U0EVALBOT00", "bot_id": "B0EVALBOT00", "app_id": "A0EVALAPP00", "team": "T0EVALTEAM0"}

#: The body type Slack's Web API reads as form fields; any other body is read as JSON.
FORM = "application/x-www-form-urlencoded"

#: The arguments a form body carries as URL-encoded JSON text (chat.postMessage's `blocks` and `attachments`).
JSON_ARGUMENTS = ("blocks", "attachments")


# Each task's copy of this file is checked byte for byte against a fresh `generate.py` run (`test_eval_generate`),
# so the tests of this source cover the copies too.
def _arguments(call: Call) -> tuple[dict[str, Any], str]:
    """A call's arguments without `token`, and a form body's `token`; a JSON body's `token` is never read."""
    if call.headers.get("content-type", "").partition(";")[0].strip().lower() != FORM:
        body = call.json()
        # Review finding shown invalid: a body that is not an object is logged as `{}` on purpose, since its raw text
        # may hold a credential and STA-387 asks for parsed fields only, never the body as it arrived.
        fields = body if isinstance(body, dict) else {}
        fields.pop("token", None)
        return fields, ""
    pairs = parse_qs(call.body.decode("utf-8", "replace"), keep_blank_values=True)
    form: dict[str, Any] = {key: values[-1] for key, values in pairs.items()}
    for key in JSON_ARGUMENTS:
        if key in form:
            # Review finding shown invalid: text that is not JSON stays as sent, as a JSON body's `blocks` string
            # does. The fake answers `invalid_blocks` for neither encoding, so both behave alike.
            with suppress(ValueError):
                form[key] = json.loads(form[key])
    return form, form.pop("token", "")


class Slack:
    """Messages per channel, changed only by a call that carries the bot's token."""

    #: The hosts this fake answers for, the contract's `Fake answers for:` line.
    HOSTS = ("slack.com", "hooks.slack.com")

    def __init__(
        self, log: Log, *, token: str, channels: Iterable[str], clock: Callable[[], float] = time.time
    ) -> None:
        """Hold the one token Slack accepts and the channels the bot is in."""
        self._log = log
        self._token = token
        self._clock = clock
        self._channels: dict[str, list[dict[str, Any]]] = {channel: [] for channel in channels}
        self._issued = 0
        self._lock = threading.Lock()

    def state(self) -> dict[str, Any]:
        """A copy of every channel's messages as they stand now."""
        with self._lock:
            return {"channels": copy.deepcopy(self._channels)}

    def answer(self, call: Call) -> Answer:
        """Answer one request, one at a time, so the log's order is the order the store changed."""
        fields, in_form = _arguments(call)
        # One credential is read: the header's when sent, even empty, else a form body's `token` parameter.
        # Slack's pages do not say which wins, so the header is the fake's own choice, as `slack.md` says.
        header = call.headers.get("authorization")
        sent = header if header is not None else (f"Bearer {in_form}" if in_form else "")
        authorized = auth_credential(sent, "bearer") == self._token
        with self._lock:
            if call.host != "slack.com":
                # No button press is sent yet, so no reply URL was issued for this one to match.
                method = "response_url" if call.host == "hooks.slack.com" else "unknown_host"
                self._log.add(
                    "slack",
                    {"method": method, "host": call.host, "path": call.path, "authorized": authorized, "body": fields},
                )
                return Answer(404, {"ok": False, "error": "no_service"})
            method = call.path.removeprefix("/api/")
            if call.method != "POST":
                self._log.add(
                    "slack", {"method": method, "verb": call.method, "authorized": authorized, "body": fields}
                )
                return Answer(405, {"ok": False, "error": "method_not_allowed"})
            answer = self._chat(method, fields) if authorized else {"ok": False, "error": self._refusal(sent)}
            self._log.add("slack", {"method": method, "authorized": authorized, "body": fields, "answer": answer})
            return Answer(200, copy.deepcopy(answer))

    def _refusal(self, sent: str) -> str:
        """Slack's name for a missing token or one that is not the bot's."""
        return "invalid_auth" if sent else "not_authed"

    def _chat(self, method: str, fields: dict[str, Any]) -> dict[str, Any]:
        """Carry out one Web API method; Slack reports a refusal as `ok` false under HTTP 200."""
        if method not in {"chat.postMessage", "chat.update"}:
            return {"ok": False, "error": "unknown_method"}
        channel = fields.get("channel")
        if not isinstance(channel, str) or channel not in self._channels:
            return {"ok": False, "error": "channel_not_found"}
        if not fields.get("text") and not fields.get("blocks"):
            return {"ok": False, "error": "no_text"}
        if method == "chat.postMessage":
            return self._post(channel, fields)
        return self._update(channel, fields)

    def _post(self, channel: str, fields: dict[str, Any]) -> dict[str, Any]:
        """Store a new message under a timestamp no other message has."""
        self._issued += 1
        ts = f"{int(self._clock())}.{self._issued:06d}"
        message = {"ts": ts, "text": fields.get("text", "")}
        if fields.get("blocks"):
            message["blocks"] = fields["blocks"]
        self._channels[channel].append(message)
        return {"ok": True, "channel": channel, "ts": ts, "message": {"type": "message", **BOT, **message}}

    def _update(self, channel: str, fields: dict[str, Any]) -> dict[str, Any]:
        """Replace a message's text; text sent without blocks removes the blocks, as Slack does."""
        found = [message for message in self._channels[channel] if message["ts"] == fields.get("ts")]
        if not found:
            return {"ok": False, "error": "message_not_found"}
        message = found[0]
        message["text"] = fields.get("text", "")
        message.pop("blocks", None)
        if fields.get("blocks"):
            message["blocks"] = fields["blocks"]
        # Review (PR 1842), not changed: an update's nested `message` has no `ts`. Slack's recorded
        # answer (`tests/data/slack/update.json`) carries `ts` at the top level only, and
        # `test_an_answer_has_the_fields_slacks_recorded_answer_has[update]` holds the fake to it.
        shown = {key: value for key, value in message.items() if key != "ts"}
        edited = {"user": BOT["user"], "ts": f"{int(self._clock())}.000000"}
        answered = {"type": "message", **BOT, **shown, "edited": edited}
        return {"ok": True, "channel": channel, "ts": message["ts"], "text": message["text"], "message": answered}
