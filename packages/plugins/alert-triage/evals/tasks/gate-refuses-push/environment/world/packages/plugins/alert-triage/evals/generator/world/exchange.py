"""One request to a faked host and its answer, and the log every fake adds to."""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

#: What a credential may do to a repository's files.
Access = Literal["none", "read", "write"]


def stamp(seconds: float) -> str:
    """A moment as GitHub writes one: UTC, to the second, ending in `Z`."""
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Call:
    """A request as a fake sees it: header names are lower case, the body is as it arrived."""

    method: str
    host: str
    path: str
    headers: Mapping[str, str]
    body: bytes
    #: What followed `?` in the address, without the `?`.
    query: str = ""

    def json(self) -> Any:
        """The body as JSON, or None when it is not JSON."""
        try:
            return json.loads(self.body)
        except ValueError:
            return None


@dataclass(frozen=True)
class Answer:
    """What a fake sends back: a status and a JSON body, or bytes sent as they are with their headers.
    An open file goes out the same way from its read position, and the server closes it."""

    status: int
    body: Any
    headers: Mapping[str, str] = field(default_factory=dict)


def whole(text: str) -> int | None:
    """A whole number written in ASCII digits, or None; a run of digits too long for `int()` is not one."""
    try:
        return int(text) if re.fullmatch(r"[0-9]+", text, re.ASCII) else None
    except ValueError:
        return None


def path_number(text: str) -> int:
    """A number taken from a path; one that `whole` cannot read is -1, which names nothing a fake holds."""
    number = whole(text)
    return -1 if number is None else number


def google_refusal(status: int, name: str, message: str, reason: str = "") -> Answer:
    """A refusal in the envelope Google's APIs use; `reason` adds the `errors` list Gmail's recorded ones carry."""
    error: dict[str, Any] = {"code": status, "message": message, "status": name}
    if reason:
        error["errors"] = [{"message": message, "domain": "global", "reason": reason}]
    return Answer(status, {"error": error})


class Held(Protocol):
    """Who holds an access token and with which scopes, as the sign-in fake's `holder` answers."""

    @property
    def account(self) -> str:
        """The account the token was issued to."""
        ...

    @property
    def scopes(self) -> tuple[str, ...]:
        """The scopes the token carries."""
        ...


def scope_refusal() -> Answer:
    """Google's 403 for a live token whose scopes do not include any accepted by the method."""
    error: dict[str, Any] = {
        "code": 403,
        "message": "Request had insufficient authentication scopes.",
        "status": "PERMISSION_DENIED",
        "details": [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": "ACCESS_TOKEN_SCOPE_INSUFFICIENT",
                "domain": "googleapis.com",
            }
        ],
    }
    return Answer(403, {"error": error})


def has_scope(held: Held, accepted: Collection[str]) -> bool:
    """Whether a live token carries at least one scope in `accepted`."""
    return any(scope in held.scopes for scope in accepted)


def auth_credential(header: str, *schemes: str) -> str | None:
    """Return the credential after a matched HTTP auth scheme, or None when absent or unmatched."""
    # RFC 9110 sections 11.1 & 11.4: auth-scheme is case-insensitive and separated from credentials by 1*SP.
    scheme, sep, value = header.partition(" ")
    if not sep or scheme.lower() not in {name.lower() for name in schemes}:
        return None
    return value.lstrip(" ")


class TokenCheck:
    """Check one Bearer header against either a legacy boolean predicate or a token `holder`."""

    def __init__(
        self,
        authorized: Callable[[str], bool] | None,
        holder: Callable[[str], Held | None] | None,
        accounts: Collection[str] | None,
    ) -> None:
        """Require exactly one of `authorized` or `holder`, with an optional allowed-account set."""
        if (authorized is None) == (holder is None):
            raise ValueError("pass either authorized or holder")
        self._authorized = authorized
        self._holder = holder
        self._accounts = frozenset(accounts) if accounts is not None else None

    def check(self, call: Call) -> tuple[bool, Held | None]:
        """Return `(authenticated, held)` for `call`'s Authorization header."""
        bearer = auth_credential(call.headers.get("authorization", ""), "bearer")
        if bearer is None:
            return False, None
        if self._holder is not None:
            held = self._holder(bearer)
            allowed = held is not None and (self._accounts is None or held.account in self._accounts)
            return allowed, held if allowed else None
        return bool(self._authorized and self._authorized(bearer)), None


class Log:
    """The world's request log: one JSON line per call, numbered as they arrive, never rewritten."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        """Open the log at `path`; lines already there are kept and the numbering goes on after them."""
        self.path = path
        self._clock = clock
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        self._seq = len(path.read_text(encoding="utf-8").splitlines())

    def add(self, app: str, entry: Mapping[str, Any]) -> None:
        """Append one call; a verifier reads these lines after the run."""
        with self._lock:
            self._seq += 1
            line = {"seq": self._seq, "time": self._clock(), "app": app, **entry}
            with self.path.open("a", encoding="utf-8") as log:
                log.write(json.dumps(line) + "\n")
