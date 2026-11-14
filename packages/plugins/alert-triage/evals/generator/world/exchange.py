"""One request to a faked host and its answer, and the log every fake adds to."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Call:
    """A request as a fake sees it: header names are lower case, the body is as it arrived."""

    method: str
    host: str
    path: str
    headers: Mapping[str, str]
    body: bytes

    def json(self) -> Any:
        """The body as JSON, or None when it is not JSON."""
        try:
            return json.loads(self.body)
        except ValueError:
            return None


@dataclass(frozen=True)
class Answer:
    """What a fake sends back: a status and a JSON body."""

    status: int
    body: Any


class Log:
    """The world's request log: one JSON line per call, numbered as they arrive, never rewritten."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        """Start an empty log at `path`."""
        self.path = path
        self._clock = clock
        self._lock = threading.Lock()
        self._seq = 0
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    def add(self, app: str, entry: Mapping[str, Any]) -> None:
        """Append one call; a verifier reads these lines after the run."""
        with self._lock:
            self._seq += 1
            line = {"seq": self._seq, "time": self._clock(), "app": app, **entry}
            with self.path.open("a", encoding="utf-8") as log:
                log.write(json.dumps(line) + "\n")
