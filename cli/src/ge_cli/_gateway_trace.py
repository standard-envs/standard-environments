"""Live tracing of the caller's own SE gateway calls, over the stored `se auth` key."""

from __future__ import annotations

import email.utils
import json
import os
import re
import shlex
import signal
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, TextIO
from urllib.parse import quote

import httpx

from ge_cli import _push
from ge_cli._push import Login, PushRefused, whoami

#: `ge-sk-` then the 12 hex chars that identify a key, before its secret.
_SE_KEY = re.compile(r"^ge-sk-([0-9a-fA-F]{12})\.")
#: How far behind the watermark a wake rereads, covering commits that land
#: slightly out of `created_at` order.
_OVERLAP = timedelta(seconds=10)
#: First reconnect wait, doubling per consecutive failure and capped at 30s.
_BACKOFF_START = 2.0
_BACKOFF_MAX = 30.0
#: A read past the server's 15s heartbeat means the connection is dead.
_STREAM_TIMEOUT = httpx.Timeout(30.0, read=45.0)
#: The trial stream sends no heartbeat, so a quiet read is not a dead connection.
_TRIAL_TIMEOUT = httpx.Timeout(30.0, read=None)
#: Statuses a reconnect can help; any other `4xx` is the key or the request.
_TRANSIENT = frozenset({408, 429, 500, 502, 503, 504})
_DURATION = re.compile(r"^(\d+)([smhd])$")
_DURATION_UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}
#: Levels `/k/<name>/[<model>/]<level>` may end in; a test pins them to ge-core's.
REASONING_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
#: One segment of a model name the gateway routes; a test pins it to the runtime's.
MODEL_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]*")
#: What the platform writes where the SE key goes; a test pins it to the API's.
KEY_PLACEHOLDER = "<your SE key>"
#: The event that ends a trial stream, with the exit status it gives the command.
_TRIAL_ENDS = {"complete": 0, "failed": 1, "cancelled": 1, "unsupported": 1}


class TraceRefused(PushRefused):
    """The platform rejected a trace request in a way retrying cannot fix."""


def parse_se_key_prefix(key: str) -> str | None:
    """The key's 12 hex chars, lowercased, or None when *key* has another shape."""
    found = _SE_KEY.match(key)
    return found.group(1).lower() if found else None


def parse_since(value: str, now: datetime) -> datetime:
    """An ISO-8601 instant, or a duration like `15m` before *now*."""
    found = _DURATION.match(value)
    if found:
        count, unit = found.groups()
        try:
            return now - timedelta(seconds=int(count) * _DURATION_UNIT[unit])
        except (OverflowError, ValueError) as exc:
            raise TraceRefused(
                f"{value}: give an ISO-8601 time, or a duration like 15m"
            ) from exc
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise TraceRefused(
            f"{value}: give an ISO-8601 time, or a duration like 15m"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def iter_sse_events(lines: Iterator[str]) -> Iterator[tuple[str, str]]:
    """`(event, data)` per dispatched frame. A frame with no event is `message`."""
    event = "message"
    data: list[str] = []
    for line in lines:
        if line == "":
            if data:
                yield event, "\n".join(data)
            event, data = "message", []
        elif line.startswith(":"):
            continue
        elif line.startswith("event:"):
            event = line[len("event:") :].strip() or "message"
        elif line.startswith("data:"):
            data.append(line[len("data:") :].removeprefix(" "))
    # A stream that ends mid-frame never dispatched it, so its lines are dropped.


@dataclass(frozen=True)
class Filters:
    """The record filters `se trace live` and `se trace ls` share."""

    se_key_prefix: str | None = None
    key_kind: str | None = None
    session: str | None = None
    saved_key: str | None = None
    model: str | None = None
    status: str | None = None
    since: datetime | None = None
    tail: int = 20
    limit: int | None = None
    cursor: str | None = None

    def params(self, **extra: str) -> dict[str, str]:
        """The query string, omitting filters the caller left unset."""
        values = {
            "se_key_prefix": self.se_key_prefix,
            "key_kind": self.key_kind,
            "session": self.session,
            "saved_key": self.saved_key,
            "model": self.model,
            "status": self.status,
            "started_after": self.since.isoformat() if self.since else None,
        }
        query = {name: value for name, value in values.items() if value is not None}
        query.update(extra)
        return query


@dataclass
class _Window:
    """What this process has already shown, so a reread prints nothing twice."""

    seen: dict[str, datetime] = field(default_factory=dict)
    watermark: datetime | None = None
    snapshotted: bool = False

    def take(self, rows: list[dict], *, anchor: bool) -> list[dict]:
        """Unseen *rows*, oldest first. A row's `created_at` sets the watermark."""
        if anchor and rows:
            self.watermark = max(_instant(row["created_at"]) for row in rows)
        fresh = []
        for row in sorted(rows, key=lambda item: _instant(item["created_at"])):
            created = _instant(row["created_at"])
            if row["call_id"] in self.seen:
                continue
            self.seen[row["call_id"]] = created
            fresh.append(row)
        if fresh and not anchor:
            newest = max(_instant(row["created_at"]) for row in fresh)
            if self.watermark is None or newest > self.watermark:
                self.watermark = newest
        if self.watermark is not None:
            # One second past the floored created_after, so that whole second stays.
            horizon = (self.watermark - _OVERLAP).replace(microsecond=0) - timedelta(
                seconds=1
            )
            self.seen = {
                call_id: created
                for call_id, created in self.seen.items()
                if created >= horizon
            }
        return fresh


def recording_status(login: Login, client: httpx.Client) -> bool:
    """Whether the caller is keeping gateway call records."""
    return _record_flag(_get(login, client, "/settings/gateway-calls"))


def set_recording(login: Login, client: httpx.Client, enabled: bool) -> bool:
    """Set the caller's recording switch and return the value kept."""
    body = _send(login, client, "PUT", "/settings/gateway-calls", {"record": enabled})
    return _record_flag(body)


def deletion_status(login: Login, client: httpx.Client) -> dict:
    """The caller's deletion request: `requested` and `pending`."""
    return _deletion(_get(login, client, "/settings/gateway-calls/deletion"))


def request_deletion(login: Login, client: httpx.Client) -> dict:
    """Ask for the caller's saved call records to be deleted."""
    return _deletion(
        _send(login, client, "POST", "/settings/gateway-calls/deletion", None)
    )


def fetch_records(
    login: Login, client: httpx.Client, filters: Filters, **extra: str
) -> dict:
    """One page of the caller's indexed call records."""
    return _page(
        _get(login, client, "/settings/gateway-calls/records", filters.params(**extra))
    )


def fetch_sessions(
    login: Login,
    client: httpx.Client,
    *,
    se_key_prefix: str | None = None,
    key_kind: str | None = None,
    cursor: str | None = None,
    limit: int | None = None,
) -> dict:
    """One page of the caller's call records grouped by key and session."""
    params = {
        name: value
        for name, value in {
            "se_key_prefix": se_key_prefix,
            "key_kind": key_kind,
            "cursor": cursor,
            "limit": str(limit) if limit is not None else None,
        }.items()
        if value is not None
    }
    return _page(_get(login, client, "/settings/gateway-calls/sessions", params))


def page_records(login: Login, client: httpx.Client, filters: Filters) -> dict:
    """One page of records, newest first, sized by the limit or the tail."""
    extra = {
        "order": "desc",
        "limit": str(filters.limit if filters.limit is not None else filters.tail),
    }
    if filters.cursor:
        extra["cursor"] = filters.cursor
    return fetch_records(login, client, filters, **extra)


def follow(
    login: Login,
    filters: Filters,
    *,
    client: httpx.Client | None = None,
    recording: bool | None = None,
    sink: TextIO | None = None,
) -> Iterator[dict]:
    """Newest records, then each later one. Subscribes before the first read."""
    http = client if client is not None else _push.client()
    try:
        user = whoami(login, http)
        if recording is False and sink is not None:
            _warn(sink)
        yield from _follow(login, http, user, filters)
    finally:
        if client is None:
            http.close()


def render(row: dict, *, as_json: bool) -> str:
    """One call record as a line: NDJSON when *as_json*, a table row otherwise."""
    if as_json:
        return json.dumps(row, separators=(",", ":"))
    status = _status(row)
    prefix = row.get("se_key_prefix") or "-"
    saved = row.get("saved_key") or ""
    session = (row.get("session") or "-")[:12]
    model = row.get("model") or "-"
    tokens = "/".join(
        _count(row.get(name))
        for name in (
            "prompt_tokens",
            "completion_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
        )
    )
    cost = _money(row.get("cost_usd"))
    return (
        f"{row['created_at']}  {status:<8} {prefix} {saved:<16} {session:<12} "
        f"{model:<24} {tokens:<16} {_latency(row):>8} "
        f"{'' if cost is None else f'{cost:.4f}'}"
    )


def _money(value: Any) -> float | None:
    """A cost as a number, or None when the row has none or a bad one."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def render_session(row: dict, *, as_json: bool) -> str:
    """One grouped session as a line."""
    if as_json:
        return json.dumps(row, separators=(",", ":"))
    prefix = row.get("se_key_prefix") or "-"
    session = row.get("session") or "-"
    cost = _money(row.get("cost_usd"))
    return (
        f"{prefix} {session:<24} {row['call_count']:>5} calls  "
        f"{'' if cost is None else f'${cost:.4f}'}  "
        f"{row.get('started_at') or '-'} -> {row.get('ended_at') or '-'}"
    )


def resolve_gateway_env(
    login: Login,
    client: httpx.Client,
    name: str,
    *,
    model: str | None = None,
    effort: str | None = None,
) -> dict[str, str]:
    """A live saved key's gateway variables, routed to *model* and *effort*."""
    route = _route(model, effort)
    rows = _get(login, client, "/settings/credentials", {"include_revoked": "true"})
    named = [row for row in rows if row["label"] == name]
    found = next((row for row in named if row["gateway_env"]), None)
    if found is None:
        raise TraceRefused(_unroutable(name, named))
    here = re.compile(rf"/k/{re.escape(name)}(?=/|$)")
    return {
        variable: here.sub(lambda match: match.group(0) + route, value)
        for variable, value in found["gateway_env"].items()
    }


def with_key(env: dict[str, str], key: str) -> dict[str, str]:
    """*env* with *key* where the platform wrote its placeholder."""
    return {
        name: key if value == KEY_PLACEHOLDER else value for name, value in env.items()
    }


def export_lines(env: dict[str, str], session: str | None = None) -> list[str]:
    """A shell's `export` line per variable, then the session hint as a comment."""
    lines = [f"export {name}={shlex.quote(value)}" for name, value in env.items()]
    return [*lines, f"# {session_hint(session)}"] if session else lines


def session_hint(session: str) -> str:
    """The header a custom tool sends so its calls group into *session*."""
    if not session.isprintable():
        raise TraceRefused("--session: use printable characters only")
    return f"send the header {shlex.quote(f'Session-Id: {session}')} on each call"


def exec_env(
    login: Login,
    client: httpx.Client,
    name: str,
    *,
    model: str | None,
    effort: str | None,
    session: str | None,
    sink: TextIO,
) -> dict[str, str]:
    """A child's gateway variables with the stored key; notices go to *sink*."""
    hint = session_hint(session) if session else None
    env = with_key(
        resolve_gateway_env(login, client, name, model=model, effort=effort), login.key
    )
    if hint:
        print(hint, file=sink)
    if not recording_status(login, client):
        _warn(sink)
    return env


def run_child(command: list[str], env: dict[str, str]) -> int:
    """Run *command* with *env* added to this process's, and return its exit status."""
    # Ctrl-C reaches this process too; a handler, not SIG_IGN, which the child inherits.
    # Signals are not forwarded: the terminal already sends Ctrl-C to the child, so a
    # forward would deliver it twice. A lone `kill -INT` just waits for the child.
    previous = signal.signal(signal.SIGINT, lambda *_: None)
    try:
        code = subprocess.run(
            command, env={**os.environ, **env}, check=False
        ).returncode
    except OSError as exc:
        raise TraceRefused(f"{command[0]}: {exc.strerror}") from exc
    finally:
        signal.signal(signal.SIGINT, previous)
    return code if code >= 0 else 128 - code


def stream_trial(
    login: Login,
    client: httpx.Client,
    trial_id: str,
    emit: Callable[[str, dict], None],
) -> int:
    """Pass each frame of a trial's live stream to *emit*; return the exit status."""
    url = f"{login.url}/trials/{quote(trial_id, safe='')}/stream"
    cursor, wait = 0, _BACKOFF_START
    while True:
        headers = {
            **login.headers,
            **({"Last-Event-ID": str(cursor)} if cursor else {}),
        }
        try:
            with client.stream(
                "GET", url, headers=headers, timeout=_TRIAL_TIMEOUT
            ) as response:
                _refuse(response)
                for event, data in iter_sse_events(response.iter_lines()):
                    body = _frame_body(data)
                    emit(event, body)
                    if event in _TRIAL_ENDS:
                        return _TRIAL_ENDS[event]
                    if event == "reset":
                        cursor = 0
                    elif event == "step" and isinstance(body.get("step_id"), int):
                        # Only a new step is progress; a replayed state frame is not.
                        cursor, wait = body["step_id"], _BACKOFF_START
        except httpx.HTTPError:
            pass
        # polling-allowed: retry stream_trial failure-only SSE reconnect backoff
        time.sleep(wait)
        wait = min(wait * 2, _BACKOFF_MAX)


def render_trial_event(event: str, body: dict, *, as_json: bool) -> str:
    """One trial stream frame as NDJSON, or a line (a step may take several)."""
    if as_json:
        return json.dumps({"event": event, "data": body}, separators=(",", ":"))
    if event == "step":
        calls = [
            f"  tool: {call.get('function_name')}"
            for call in body.get("tool_calls") or []
        ]
        source, message = body.get("source") or "-", body.get("message") or ""
        head = f"step {body.get('step_id')} {source}: {message}"
        return "\n".join([head, *calls])
    if event == "state":
        return f"state {body.get('state')}"
    if event == "reset":
        return f"reset: {body.get('reason')}"
    return f"{event}: {body['detail']}" if body.get("detail") else event


def _route(model: str | None, effort: str | None) -> str:
    """The `/<model>/<level>` URL part, refusing a name the gateway would not parse."""
    if effort is not None and effort not in REASONING_LEVELS:
        raise TraceRefused(
            f"--effort {effort}: say one of {', '.join(REASONING_LEVELS)}"
        )
    segments = model.split("/") if model is not None else []
    if not all(MODEL_SEGMENT.fullmatch(segment) for segment in segments) or (
        effort is None and segments and segments[-1] in REASONING_LEVELS
    ):
        raise TraceRefused(f"--model {model!r}: not a name the gateway routes")
    return "".join(f"/{part}" for part in [*segments, *([effort] if effort else [])])


def _unroutable(name: str, named: list[dict]) -> str:
    """Why saved key *name* has no gateway variables, from the rows it names."""
    if not named:
        return f"no saved key named {name!r}"
    return named[0]["unusable_reason"] or (
        f"saved key {name!r} has no gateway route: its provider has none, "
        "or this platform has no gateway"
    )


def _frame_body(data: str) -> dict:
    """A frame's JSON object, or an empty one when the frame carries none."""
    try:
        parsed = json.loads(data)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _follow(
    login: Login, client: httpx.Client, user: str, filters: Filters
) -> Iterator[dict]:
    """The live loop: subscribe, snapshot, then refetch on each wake."""
    window = _Window()
    wait = _BACKOFF_START
    subject = f"gateway_calls:{user}"

    def _reset() -> None:
        """A `ready` means this connection is live, so the next drop waits 2s."""
        nonlocal wait
        wait = _BACKOFF_START

    while True:
        refused: httpx.Response | None = None
        try:
            with client.stream(
                "GET",
                f"{login.url}/live/stream",
                params={"s": subject},
                headers=login.headers,
                timeout=_STREAM_TIMEOUT,
            ) as response:
                _refuse(response)
                yield from _read(
                    login, client, filters, window, response, subject, _reset
                )
        except GeneratorExit:
            return
        except _Dropped:
            pass
        except httpx.HTTPError as exc:
            if isinstance(exc, httpx.HTTPStatusError):
                refused = exc.response
        if refused is not None and refused.status_code not in _TRANSIENT:
            _refuse(refused)
        # polling-allowed: retry _follow failure-only SSE reconnect backoff
        time.sleep(wait)
        wait = min(wait * 2, _BACKOFF_MAX)


class _Dropped(Exception):
    """The SSE body ended, or its close raised, so the loop opens it again."""


def _read(
    login: Login,
    client: httpx.Client,
    filters: Filters,
    window: _Window,
    response: httpx.Response,
    subject: str,
    reset: Callable[[], None],
) -> Iterator[dict]:
    """Yield one connection. A finished body and a read error are both a drop."""
    try:
        ready = False
        for name, data in iter_sse_events(response.iter_lines()):
            if name == "ready" and _names(data, subject):
                ready = True
                if not window.snapshotted:
                    yield from _snapshot(login, client, filters, window, response)
                else:
                    yield from _wake(login, client, filters, window)
                reset()
            elif ready and (
                name == "resync" or (name == "message" and _names(data, subject))
            ):
                yield from _wake(login, client, filters, window)
        raise _Dropped
    except httpx.HTTPError:
        raise _Dropped from None


def _snapshot(
    login: Login,
    client: httpx.Client,
    filters: Filters,
    window: _Window,
    response: httpx.Response,
) -> Iterator[dict]:
    """The first window: the newest `--tail` rows, shown oldest first."""
    # The records route refuses limit below 1, so a zero tail starts from Date.
    if filters.tail == 0 and filters.limit is None:
        if window.watermark is None:
            window.watermark = _http_date(response)
        if window.watermark is not None:
            _remember(login, client, filters, window, window.watermark)
        window.snapshotted = True
        return
    rows, overflow, cursor = _tail_rows(login, client, filters)
    if rows and (cursor or overflow):
        newest = max(_instant(row["created_at"]) for row in rows)
        shown = {row["call_id"] for row in rows}
        _remember_older(login, client, filters, window, newest, cursor, overflow, shown)
    window.snapshotted = True
    yield from window.take(rows, anchor=True)


def _tail_rows(
    login: Login, client: httpx.Client, filters: Filters
) -> tuple[list[dict], list[dict], str]:
    """Newest rows until `--tail` is full, plus any the last page had left over."""
    page = page_records(login, client, filters)
    rows = list(page["items"])
    cursor = page.get("next_cursor") or ""
    while cursor and len(rows) < filters.tail:
        page = fetch_records(
            login,
            client,
            filters,
            cursor=cursor,
            order="desc",
            limit=str(filters.tail - len(rows)),
        )
        rows.extend(page["items"])
        cursor = page.get("next_cursor") or ""
    return rows[: filters.tail], rows[filters.tail :], cursor


def _remember(
    login: Login,
    client: httpx.Client,
    filters: Filters,
    window: _Window,
    anchor: datetime,
) -> None:
    """Record the Date overlap. A row newer than *anchor* still prints."""
    held: dict[str, datetime] = {}
    cursor = ""
    while True:
        extra = {"order": "asc", "created_after": _stamp(anchor - _OVERLAP)}
        if cursor:
            extra["cursor"] = cursor
        page = fetch_records(login, client, filters, **extra)
        for row in page["items"]:
            created = _instant(row["created_at"])
            if created > anchor:
                continue
            held[row["call_id"]] = created
        cursor = page.get("next_cursor") or ""
        if not cursor:
            window.seen.update(held)
            return


def _remember_older(
    login: Login,
    client: httpx.Client,
    filters: Filters,
    window: _Window,
    anchor: datetime,
    cursor: str,
    extra: list[dict],
    shown: set[str],
) -> None:
    """Record rows older than the tail. The cursor is already past them."""
    # Floor to the second the wake asks for, so that whole second stays held.
    bound = (anchor - _OVERLAP).replace(microsecond=0)
    held: dict[str, datetime] = {}
    for row in extra:
        created = _instant(row["created_at"])
        if created >= bound and row["call_id"] not in shown:
            held[row["call_id"]] = created
    while cursor:
        page = fetch_records(login, client, filters, cursor=cursor, order="desc")
        stopped = False
        for row in page["items"]:
            created = _instant(row["created_at"])
            if created < bound:
                stopped = True
                continue
            if row["call_id"] not in shown:
                held[row["call_id"]] = created
        cursor = "" if stopped else page.get("next_cursor") or ""
    window.seen.update(held)


def _wake(
    login: Login, client: httpx.Client, filters: Filters, window: _Window
) -> Iterator[dict]:
    """Records indexed since ten seconds behind the newest one already shown."""
    after = window.watermark - _OVERLAP if window.watermark else None
    cursor = None
    while True:
        extra = {"order": "asc"}
        if after is not None:
            extra["created_after"] = _stamp(after)
        if cursor:
            extra["cursor"] = cursor
        page = fetch_records(login, client, filters, **extra)
        yield from window.take(page["items"], anchor=False)
        cursor = page.get("next_cursor")
        if not cursor:
            return


def _get(
    login: Login, client: httpx.Client, path: str, params: dict | None = None
) -> Any:
    """GET *path* and return its JSON, refusing anything but a 200."""
    response = client.get(
        f"{login.url}{path}", headers=login.headers, params=params or {}
    )
    _refuse(response)
    return _json(response)


def _send(
    login: Login, client: httpx.Client, method: str, path: str, body: dict | None
) -> Any:
    """Send *method* with *body* and return the JSON the platform kept."""
    response = client.request(
        method, f"{login.url}{path}", headers=login.headers, json=body
    )
    _refuse(response)
    return _json(response)


def _json(response: httpx.Response) -> Any:
    """The body as JSON, refused when it is not."""
    try:
        return response.json()
    except ValueError as exc:
        raise TraceRefused("the platform sent a response that is not JSON") from exc


def _record_flag(body: Any) -> bool:
    """The recording switch, refused unless it is a bool."""
    if not isinstance(body, dict) or not isinstance(body.get("record"), bool):
        raise TraceRefused("the platform sent a recording response of the wrong shape")
    return body["record"]


def _deletion(body: Any) -> dict:
    """A deletion body, refused unless both flags are bools."""
    if (
        not isinstance(body, dict)
        or not isinstance(body.get("requested"), bool)
        or not isinstance(body.get("pending"), bool)
    ):
        raise TraceRefused("the platform sent a deletion response of the wrong shape")
    return body


def _page(body: Any) -> dict:
    """A records or sessions page, refused unless `items` is a list."""
    if not isinstance(body, dict) or not isinstance(body.get("items"), list):
        raise TraceRefused("the platform sent a page of the wrong shape")
    return body


def _http_date(response: httpx.Response) -> datetime | None:
    """The response `Date` as UTC, or None when the header is missing or bad."""
    try:
        parsed = email.utils.parsedate_to_datetime(response.headers.get("date", ""))
    except (TypeError, ValueError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _names(data: str, subject: str) -> bool:
    """Whether *data* is a subject list that contains *subject* itself."""
    try:
        parsed = json.loads(data)
    except ValueError:
        return False
    return isinstance(parsed, list) and subject in parsed


def _refuse(response: httpx.Response) -> None:
    """Raise unless *response* succeeded. A 200 body stays unread for a stream."""
    if response.status_code == 200:
        return
    if response.status_code not in _TRANSIENT:
        response.read()
    if response.status_code in _TRANSIENT:
        raise httpx.HTTPStatusError(
            str(response.status_code), request=response.request, response=response
        )
    detail = _detail(response)
    if response.status_code in {401, 403}:
        detail = f"{detail}; run `se auth` again"
    raise TraceRefused(f"the platform refused ({response.status_code}): {detail}")


def _detail(response: httpx.Response) -> str:
    """The platform's `detail`, or the status text when the body is not JSON."""
    try:
        body = response.json()
    except ValueError:
        return response.reason_phrase
    return (
        _push.detail_text(body.get("detail", response.reason_phrase))
        if isinstance(body, dict)
        else response.reason_phrase
    )


def _warn(sink: TextIO) -> None:
    """Tell the caller their calls are not being recorded."""
    print(
        "Recording is currently off; run `se trace recording on` to capture calls",
        file=sink,
    )


def _instant(value: str) -> datetime:
    """*value* as a UTC instant."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(UTC)


def _stamp(value: datetime) -> str:
    """*value* as a UTC timestamp with a `Z` suffix, seconds rounded down."""
    value = value.astimezone(UTC).replace(microsecond=0)
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _status(row: dict) -> str:
    """The short status: `ok`, `disc`, or `err` with its code."""
    if row["status"] == "success":
        return "ok"
    if row["status"] == "client_disconnected":
        return "disc"
    code = row.get("error_code")
    return f"err:{code}" if code else "err"


def _count(value: object) -> str:
    """A token count, or `-` where the record has none."""
    return "-" if value is None else str(value)


def _latency(row: dict) -> str:
    """`duration_ms` and time to first token, where the record has them."""
    duration = row.get("duration_ms")
    if duration is None:
        return "-"
    started, first = row.get("started_at"), row.get("first_token_at")
    if not started or not first:
        return f"{duration}ms"
    ttft = int((_instant(first) - _instant(started)).total_seconds() * 1000)
    return f"{duration}ms/{ttft}ms"
