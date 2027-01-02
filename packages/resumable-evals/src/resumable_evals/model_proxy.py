"""Model API proxy for the Anthropic Messages API (Claude Code first).

Point the harness at it, e.g. for Claude Code::

    python -m resumable_evals.model_proxy --recording ep/model.jsonl --port 8787
    ANTHROPIC_BASE_URL=http://127.0.0.1:8787 claude ...

``POST /v1/messages`` is the model call. Other requests are passed through
to the upstream unrecorded, but only those in ``passthrough`` (method and
path; token counting, model and profile reads), since the proxy adds the
credential to whatever it forwards: anything else in the environment that
finds the proxy would get the credential's access to the whole API. Other
requests get a 404 and are listed in ``refused``; ``passthrough=None``
forwards everything, and lists it in ``forwarded``.

There is no mode flag. While the recording has model replies left, each
request is answered from it, in order, without contacting the upstream; the
harness fast-forwards. Replies are matched by order, not content (harnesses
put timestamps and ids in prompts), but the request's *shape* (model, stream
flag, number of messages) must equal the recorded one, which catches
reordered side calls and a harness that has already gone a different way.

The tool results in the request's last message must also match the recorded
ones (after normalization). This is the per-step check for tools the harness
runs itself, such as Claude Code's Bash and Write, which never pass through
the MCP proxy. So must the request's assistant turns: they are the harness's
rendering of recorded replies, identical on a correct replay, so a request
answered from the wrong recorded event (a reordered side call, or another
subagent's conversation) is caught even when its shape matches. On any
mismatch the harness gets a non-retryable 400, details go to
``<recording>.diverged.json`` and the proxy stops with status 3.

Requests that arrive while another is in flight (parallel subagents) are
answered one at a time, as always, and recorded with ``overlaps_previous``.
On rebuild such a group may arrive in another order, so a request is
answered from the event in its group that it matches (shape, assistant
turns and tool results; among several that fit, the one with the same
messages); outside a group the order is strict. A request
that matches a later event (one subagent running ahead of another) waits,
up to ``overlap_wait`` seconds, for the events before it to be answered. A
state probe is not run for an overlapping request: other subagents may be
mid-step.

With a ``state_probe``, the environment's state is also checked at every
step: the probe runs before each model request is answered (so it sees the
effects of everything the previous step did, tool calls and the harness's
own commands alike), its result is recorded with the step, and on rebuild
it must match. That catches side effects no tool result shows, such as a
database row written with a different value.

With a ``processes`` lister (the environment's running processes), the
list is recorded with each reply as it comes back from upstream: it shows
which background jobs the agent started had finished by then. On rebuild,
a reply is held until every process not on its recorded list has exited
(``wait_exits`` blocks on their exit events, re-listing only after them),
up to ``settle_timeout`` seconds, so the agent's next tools see the jobs
done, as they did in the original run, however much faster the replay
is. A timeout is noted in ``settle_timeouts`` and the replay carries on;
the result checks still decide.

Background work that is not a process exiting (a queue worker that keeps
running, Celery, Sidekiq, a database job table) is covered by an ``idle``
check supplied with the environment: True when nothing is pending. It is
recorded with each reply as it comes back; on rebuild, a reply recorded
idle is held until ``idle_wait`` (a blocking wait) returns, within the same
``settle_timeout``; with no ``idle_wait`` the check runs once and a busy
result is noted as ``not_idle``. A reply recorded busy is not held: partial progress
cannot be reproduced, and the result checks decide.

Live time: each recorded reply carries ``live``, the episode's working
time so far in seconds (fsynced with it, so it survives any crash). A
proxy on a recording starts from the last recorded value and counts only
once the recording is exhausted (from the last replayed reply), so replay
is free and the step lost in a failure is redone without being charged;
:meth:`live_time` gives the running total, which the orchestrator holds to
the episode's time limit. On an empty recording it counts from
:meth:`start_live_clock` (the harness starting).

With a :class:`~resumable_evals.clock.Clock`, each reply pins the
environment's clock: to now when live (recorded with the event), to the
recorded time on rebuild.

Once the recording is exhausted the proxy is live: it forwards the request,
and appends request and full reply (fsynced) before the reply reaches the
harness. To make that ordering hold, streamed replies are buffered and sent
whole rather than relayed incrementally. Transient failures (408, 429, 5xx)
are not recorded: the harness retries them with the same request, so the
rebuild needs only the reply to the retry. Auth failures (401, 403) are not
recorded either: they depend on the credential, not on the episode.

Auth headers (``x-api-key``, OAuth ``Authorization: Bearer``) are never
recorded; a rebuild does not need them until it goes live. By default the
harness's own are forwarded. With ``upstream_headers`` the proxy drops the
harness's and adds its own instead, so the credential never enters the eval
environment (where the agent could read it); the harness then only needs a
placeholder key.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import socket
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .clock import Clock
from .compare import compare
from .rebuild import Diverged, RebuildCursor
from .recording import Recording

DIVERGED_EXIT = 3
HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
Response = tuple[int, list[tuple[str, str]], bytes]


# Requests other than model calls passed through to the upstream (see the
# module docstring): read-only ones harnesses use. In a live Claude Code run
# (-p, MCP and Bash) it made none; anything refused shows in the attempt
# record (model_api_refused).
PASSTHROUGH: frozenset[tuple[str, str]] | None = frozenset(
    {
        ("POST", "/v1/messages/count_tokens"),
        ("GET", "/v1/models"),
    }
)


def messages_of(body: dict[str, Any]) -> list[Any]:
    """The request's messages; none when the field is missing or not a list."""
    messages = body.get("messages")
    return messages if isinstance(messages, list) else []


def shape(body: dict[str, Any]) -> dict[str, Any]:
    """The parts of a request that must replay identically; content may vary."""
    return {
        "model": body.get("model"),
        "stream": bool(body.get("stream")),
        "messages": len(messages_of(body)),
    }


def tool_results(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Tool results the harness is reporting in this request.

    They are in the messages after the model's last turn; usually one user
    message, but a harness can add its own after it (Claude Code appends a
    system message when a step has taken a while), so all of them count.
    """
    messages = messages_of(body)
    i = len(messages)
    while i > 0 and not (
        isinstance(messages[i - 1], dict) and messages[i - 1].get("role") == "assistant"
    ):
        i -= 1
    out = []
    for message in messages[i:]:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            out += [
                {
                    # The ID ties a result to its call; it is stable, since the
                    # assistant turns that carry it are replayed.
                    "tool_use_id": b.get("tool_use_id"),
                    "content": b.get("content"),
                    "is_error": bool(b.get("is_error")),
                }
                for b in content
                if isinstance(b, dict) and b.get("type") == "tool_result"
            ]
    return out


def _by_call(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Results ordered by the call they answer: parallel tools finish in any order."""
    return sorted(results, key=lambda r: str(r["tool_use_id"]))


def assistant_turns(body: dict[str, Any]) -> list[Any]:
    """The conversation's earlier model turns, as the harness sends them back."""
    return [
        m.get("content")
        for m in messages_of(body)
        if isinstance(m, dict) and m.get("role") == "assistant"
    ]


def mismatch(recorded: dict[str, Any], body: dict[str, Any]) -> str | None:
    """Why ``body`` cannot be answered from the recorded request, or None if it can."""
    if recorded["shape"] != shape(body):
        return f"request shape differs: recorded {recorded['shape']}, got {shape(body)}"
    m = compare(assistant_turns(recorded["body"]), assistant_turns(body))
    if m:
        return f"assistant turns differ: {m}"
    m = compare(_by_call(tool_results(recorded["body"])), _by_call(tool_results(body)))
    if m:
        return f"tool results differ: {m}"
    return None


def state_differences(recorded: dict[str, Any], state: dict[str, Any]) -> list[str]:
    """Names of state probes whose result differs from the recording."""
    names = sorted(set(recorded) | set(state))
    return [
        n
        for n in names
        if (recorded.get(n) or {}).get("sha256") != (state.get(n) or {}).get("sha256")
        or (recorded.get(n) or {}).get("exit") != (state.get(n) or {}).get("exit")
    ]


def unrecorded(status: int) -> bool:
    """Failures that say nothing about the episode: transient ones the harness
    retries, and auth failures that depend on the credential. Replaying either
    would repeat a failure the rebuild has no reason to repeat."""
    return status in (401, 403, 408, 429) or status >= 500


def _error(status: int, message: str, kind: str = "api_error") -> Response:
    """An Anthropic-style JSON error response."""
    body = json.dumps(
        {"type": "error", "error": {"type": kind, "message": message}}
    ).encode()
    return status, [("Content-Type", "application/json")], body


def _one_line(text: str) -> str:
    """A header name or value with CR and LF made spaces, as RFC 9112 unfolds an
    obsolete line fold, so an upstream header cannot split the response."""
    return text.replace("\r", " ").replace("\n", " ")


# What a request still in flight when its attempt ended gets; nothing is recorded.
_ENDED = _error(503, "resumable-evals: this attempt has ended")


class ModelProxy:
    """Proxies the Messages API: records replies, or replays them on rebuild (see
    above)."""

    def __init__(
        self,
        recording: Recording,
        upstream: str = "https://api.anthropic.com",
        clock: Clock | None = None,
        upstream_headers: dict[str, str] | None = None,
    ):
        """A proxy on ``recording`` forwarding to ``upstream`` with ``headers``
        added."""
        self.recording = recording
        self.clock = clock
        self.upstream_headers = upstream_headers or {}
        self.state_probe: Callable[[], dict[str, Any]] | None = (
            None  # see the module docstring
        )
        self.processes: Callable[[], list[str]] | None = (
            None  # see the module docstring
        )
        self.idle: Callable[[], bool] | None = None  # see the module docstring
        # blocking waits, given the seconds left: True once it happened (see the module
        # docstring)
        self.wait_exits: Callable[[dict[str, int], float], bool] | None = None
        self.idle_wait: Callable[[float], bool] | None = None
        self.on_diverge: Callable[[], None] | None = (
            None  # called once a divergence is saved
        )
        self.on_live: Callable[[], None] | None = (
            None  # called when live time starts counting
        )
        self.settle_timeout = 30.0
        self.settle_timeouts: list[dict[str, Any]] = []
        self.on_record: Callable[[int], None] | None = (
            None  # called with the step count after each live reply is recorded
        )
        self.cursor = RebuildCursor(recording)
        u = urlsplit(upstream)
        self._https = u.scheme == "https"
        self._netloc = u.netloc
        self._base = u.path.rstrip("/")
        self._lock = threading.Condition()
        # Held around each write to the recording, clock or divergence report, so that
        # after close() a handler still in flight writes nothing the next attempt reads.
        self._commit = threading.Lock()
        self._closed = False
        self._ended = False  # a divergence's reply is on its way; see _after_reply
        # Review, shown invalid as a cap: a one-shot deadline per request (Code rule
        # 11), after which an overlapping request is answered or diverges; see the
        # docstring.
        self.overlap_wait = 60.0
        self._last_sent = float(
            "-inf"
        )  # monotonic time the last model reply was handed back
        self._steps = len(recording.of_kind("model"))
        models = recording.of_kind("model")
        self.live_base: float | None = (
            models[-1].meta.get("live") if models else 0.0
        )  # None: recorded without it
        self._live_since: float | None = None  # monotonic time live counting started
        self.diverged: Diverged | None = None
        self.auth_failed: int | None = (
            None  # status of the last upstream auth failure on a model call
        )
        self.httpd: ThreadingHTTPServer | None = None
        self.passthrough: frozenset[tuple[str, str]] | None = (
            PASSTHROUGH  # see the module docstring
        )
        self.forwarded: set[str] = set()  # "METHOD path" passed through
        self.refused: set[str] = set()  # "METHOD path" not on the passthrough list

    @property
    def steps(self) -> int:
        """Model steps in the recording so far, rebuilt and live."""
        return self._steps

    @property
    def diverged_path(self) -> Path:
        """Where a divergence report for this recording is saved."""
        return self.recording.path.with_name(
            self.recording.path.name + ".diverged.json"
        )

    def forward(
        self, method: str, path: str, headers: Any, body: bytes | None
    ) -> Response:
        """Send the request upstream with the credential added; return its response."""
        skip = HOP_BY_HOP | {"host", "content-length", "accept-encoding"}
        if self.upstream_headers:
            skip |= {"x-api-key", "authorization"}
        out = {k: v for k, v in headers.items() if k.lower() not in skip}
        for k, v in self.upstream_headers.items():
            mine = next((h for h in out if h.lower() == k.lower()), None)
            if mine and k.lower() == "anthropic-beta":
                out[mine] = f"{out[mine]},{v}"  # keep the harness's betas
            else:
                out.pop(mine, None)
                out[k] = v
        out["Accept-Encoding"] = "identity"  # store and replay plain text
        conn_cls = (
            http.client.HTTPSConnection if self._https else http.client.HTTPConnection
        )
        conn = conn_cls(self._netloc, timeout=600)
        try:
            conn.request(method, self._base + path, body=body, headers=out)
            resp = conn.getresponse()
            data = resp.read()
            keep = [
                (k, v)
                for k, v in resp.getheaders()
                if k.lower() not in HOP_BY_HOP | {"content-length", "content-encoding"}
            ]
            return resp.status, keep, data
        except (
            OSError,
            http.client.HTTPException,
        ) as e:  # IncompleteRead is the latter
            return _error(502, f"resumable-evals: upstream unreachable: {e}")
        finally:
            conn.close()

    def start_live_clock(self) -> None:
        """The harness has started: count from now if nothing is left to replay."""
        with self._lock:
            if self._live_since is None and not self.cursor.model_window():
                self._go_live()

    def close(self) -> None:
        """End this attempt's writes: a request still in flight records nothing."""
        with self._commit:
            self._closed = True

    def _go_live(self) -> None:
        """Start counting live time, and say so to whoever holds the time limit."""
        self._live_since = time.monotonic()
        if self.on_live:
            self.on_live()

    @property
    def is_live(self) -> bool:
        """Whether live time is counting, so it grows until the attempt ends."""
        return self._live_since is not None

    def live_time(self) -> float:
        """The episode's working time so far: recorded, plus this attempt's since
        replay ended."""
        base = self.live_base or 0.0
        return base + (
            time.monotonic() - self._live_since if self._live_since is not None else 0.0
        )

    def other(
        self, method: str, path: str, headers: Any, raw: bytes | None
    ) -> Response:
        """Any request but a model call: forwarded unrecorded if on the passthrough
        list."""
        key = f"{method} {urlsplit(path).path}"
        if (
            self.passthrough is not None
            and (method, urlsplit(path).path) not in self.passthrough
        ):
            self.refused.add(key)
            return _error(
                404,
                f"resumable-evals: {key} is not passed through to the model API",
                "not_found_error",
            )
        self.forwarded.add(key)
        return self.forward(method, path, headers, raw)

    def messages(self, path: str, headers: Any, raw: bytes) -> Response:
        """Answer a Messages call, holding it while another conversation's turn is
        due."""
        try:
            body = json.loads(raw)
        except ValueError:
            return self.forward("POST", path, headers, raw)
        if not isinstance(body, dict):  # not a Messages request: the API answers it
            return self.forward("POST", path, headers, raw)
        arrived = time.monotonic()
        deadline = arrived + self.overlap_wait
        with self._lock:
            while (
                response := self._messages(
                    path, headers, raw, body, arrived, time.monotonic() < deadline
                )
            ) is None:
                # polling-allowed: blocking ModelProxy.messages notify_all wakes it
                self._lock.wait(max(0.0, deadline - time.monotonic()))
            self._last_sent = time.monotonic()
            self._lock.notify_all()
            return response

    def _messages(
        self,
        path: str,
        headers: Any,
        raw: bytes,
        body: dict[str, Any],
        arrived: float,
        may_wait: bool,
    ) -> Response | None:
        """Answer a model request; None means wait for an earlier one first."""
        if self._closed:  # queued behind the lock when the attempt ended: no new call
            return _ENDED
        if self.diverged:
            return _error(
                400,
                f"resumable-evals: rebuild {self.diverged}",
                "invalid_request_error",
            )
        # Sent before the previous reply was back: another conversation's request
        # (subagents).
        overlaps = arrived < self._last_sent
        window = self.cursor.model_window()
        if window:
            checked = [(e, mismatch(e.request, body)) for e in window]
            fits = [e for e, why in checked if why is None]
            # Several fit (subagents' first requests have no turns to tell them apart):
            # prefer the one whose messages are the same, which a subagent's prompt
            # usually is.
            event = next(
                (
                    e
                    for e in fits
                    if compare(e.request["body"].get("messages"), body.get("messages"))
                    is None
                ),
                fits[0] if fits else None,
            )
            if event is None:
                later = [e for e in self.cursor.unanswered_models() if e not in window]
                if may_wait and any(mismatch(e.request, body) is None for e in later):
                    # running ahead of another conversation; its request will come
                    return None
                first, why = checked[0]
                assert why is not None  # no request in the window fits
                if len(checked) > 1:
                    why = (
                        f"matches none of {len(checked)} overlapping recorded "
                        f"requests; the first: {why}"
                    )
                return self._diverge(first, why)
            if self.state_probe and "state" in event.meta:
                now = self.state_probe()
                differing = state_differences(event.meta["state"], now)
                if differing:
                    return self._diverge(
                        event,
                        f"environment state differs: {', '.join(differing)}",
                        {"recorded_state": event.meta["state"], "state": now},
                    )
            if (self.processes and "processes" in event.meta) or (
                self.idle and event.meta.get("idle")
            ):
                self._settle(event)
            with self._commit:
                if self._closed:
                    return _ENDED
                reply = self.cursor.take_model(event)
                if self.clock and "t" in event.meta:
                    self.clock.pin(event.meta["t"])
                if not self.cursor.model_window() and self._live_since is None:
                    # Review, shown invalid: the tools after this reply are charged
                    # once, as the crashed attempt's time past its last recorded reply
                    # was never saved; so replaying them here is not a second charge.
                    # the last replayed reply: the agent works live from here
                    self._go_live()
            return (
                reply["status"],
                [("Content-Type", reply["content_type"])],
                reply["body"].encode(),
            )
        state = self.state_probe() if self.state_probe and not overlaps else None
        if self._closed:  # the probe outlasted the attempt
            return _ENDED
        status, out, data = self.forward("POST", path, headers, raw)
        self.auth_failed = status if status in (401, 403) else None
        if not unrecorded(status):
            processes = self.processes() if self.processes and not overlaps else None
            idle = self.idle() if self.idle and not overlaps else None
            t = time.time()
            live = self.live_time()
            content_type = next(
                (v for k, v in out if k.lower() == "content-type"), "application/json"
            )
            with self._commit:
                if self._closed:
                    return _ENDED
                self.recording.append(
                    self._steps,
                    "model",
                    {"path": path, "shape": shape(body), "body": body},
                    {
                        "status": status,
                        "content_type": content_type,
                        "body": data.decode(),
                    },
                    t=t,
                    live=live,
                    **({"state": state} if state is not None else {}),
                    **({"processes": processes} if processes is not None else {}),
                    **({"idle": idle} if idle is not None else {}),
                    **({"overlaps_previous": True} if overlaps else {}),
                )
                self._steps += 1
                if self.clock:
                    self.clock.pin(t)
            if self.on_record:
                self.on_record(self._steps)
        return status, out, data

    def _settle(self, event: Any) -> None:
        """Hold the reply until the environment is as settled as it was at this point
        in the original run: no process running that had exited, and idle if it
        was idle."""
        deadline = time.monotonic() + self.settle_timeout
        if self.processes and "processes" in event.meta:
            recorded = Counter(event.meta["processes"])
            while (
                extra := Counter(self.processes()) - recorded
            ):  # re-listed after exits
                left = deadline - time.monotonic()
                if left <= 0 or not (self.wait_exits and self.wait_exits(extra, left)):
                    still = Counter(self.processes()) - recorded
                    if still:
                        self.settle_timeouts.append(
                            {
                                "step": event.step,
                                "still_running": sorted(still.elements()),
                            }
                        )
                        return
        if self.idle and event.meta.get("idle") and not self.idle():
            left = deadline - time.monotonic()
            if self.idle_wait is None or left <= 0 or not self.idle_wait(left):
                self.settle_timeouts.append({"step": event.step, "not_idle": True})

    def _diverge(
        self, event: Any, detail: str, extra: dict[str, Any] | None = None
    ) -> Response:
        """Save the divergence report, stop serving and fail the request."""
        d = Diverged(event, detail)
        with self._commit:
            if self._closed:
                return _ENDED
            self.diverged = d
            with self.diverged_path.open("w") as f:
                json.dump(
                    {"seq": event.seq, "step": event.step, "detail": detail}
                    | (extra or {}),
                    f,
                    indent=2,
                )
                f.flush()
                os.fsync(f.fileno())
        print(f"resumable-evals: rebuild {d}", file=sys.stderr)
        self._ended = True  # the handler wakes the attempt once this reply is sent
        return _error(400, f"resumable-evals: rebuild {d}", "invalid_request_error")

    def _after_reply(self) -> None:
        """Once a divergence's error has reached the harness, wake the attempt (which
        stops the harness) and stop serving."""
        with self._lock:
            ended, self._ended = self._ended, False
        if not ended:
            return
        if self.on_diverge:
            self.on_diverge()
        if self.httpd is not None:
            threading.Thread(target=self.httpd.shutdown, daemon=True).start()

    def serve(self, host: str = "127.0.0.1", port: int = 0) -> EventServer:
        """An HTTP server for the proxy on ``host``; the caller runs it."""
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            """Hands each request to the proxy."""

            protocol_version = "HTTP/1.1"

            def _handle(self) -> None:
                """Read the request, let the proxy answer it and write the response."""
                # Review, shown invalid: a read deadline or request bound would be a cap
                # with no recorded incident (Code rule 12); the container is the proxy's
                # one client, and the attempt's end stops the server.
                length = self.headers.get("Content-Length") or "0"
                if not (length.isascii() and length.isdigit()):  # -1 reads to EOF
                    self.send_error(
                        400, "Content-Length must be a non-negative integer"
                    )
                    self.close_connection = True
                    return
                n = int(length)
                raw = self.rfile.read(n) if n else None
                if (
                    self.command == "POST"
                    and urlsplit(self.path).path == "/v1/messages"
                ):
                    status, out, data = proxy.messages(
                        self.path, self.headers, raw or b""
                    )
                else:
                    status, out, data = proxy.other(
                        self.command, self.path, self.headers, raw
                    )
                try:
                    self.send_response(status)
                    for k, v in out:
                        self.send_header(_one_line(k), _one_line(v))
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    self.wfile.flush()
                finally:  # sent, or the harness is gone: either way, wake the attempt
                    proxy._after_reply()

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle

            def log_message(self, *args: Any) -> None:
                """Keep request logs off stderr."""
                pass

        self.httpd = EventServer((host, port), Handler)
        return self.httpd


class EventServer(ThreadingHTTPServer):
    """A threading HTTP server that waits on connections only, and is quiet about
    clients hanging up; ``shutdown`` wakes it with a connection of its own."""

    daemon_threads = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Bind as ThreadingHTTPServer does."""
        super().__init__(*args, **kwargs)
        self._stopping = False
        self._stopped = threading.Event()

    def serve_forever(self, poll_interval: float | None = None) -> None:
        """Handle requests until ``shutdown``, blocking in select with no timeout."""
        try:
            while not self._stopping:
                self.handle_request()
        finally:
            self._stopped.set()

    def shutdown(self) -> None:
        """Stop ``serve_forever`` and wait for it to return."""
        self._stopping = True
        host, port = self.server_address[:2]
        with contextlib.suppress(OSError):
            socket.create_connection((str(host), port), timeout=5).close()
        self._stopped.wait()

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Ignore a client that closed its connection; report anything else."""
        if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError)):
            return  # harness went away (crashed or killed); nothing to report
        super().handle_error(request, client_address)


def main(argv: list[str] | None = None) -> int:
    """Run the proxy on a recording from the command line."""
    parser = argparse.ArgumentParser(
        prog="python -m resumable_evals.model_proxy",
        description=__doc__.splitlines()[0],
    )
    parser.add_argument(
        "--recording",
        required=True,
        type=Path,
        help="JSONL recording for this episode's model calls",
    )
    parser.add_argument("--upstream", default="https://api.anthropic.com")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument(
        "--clock-file", type=Path, help="libfaketime timestamp file to pin at each step"
    )
    args = parser.parse_args(argv)
    clock = Clock(args.clock_file) if args.clock_file else None
    proxy = ModelProxy(Recording(args.recording), args.upstream, clock)
    httpd = proxy.serve(args.host, args.port)
    print(
        f"resumable-evals: model proxy on http://{args.host}:{httpd.server_address[1]}",
        file=sys.stderr,
    )
    with contextlib.suppress(KeyboardInterrupt):
        httpd.serve_forever()
    return DIVERGED_EXIT if proxy.diverged else 0


if __name__ == "__main__":
    sys.exit(main())
