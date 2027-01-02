"""Append-only recording store: one JSONL file per episode, fsynced per event.

Each line is one event: a model exchange or a tool call. Events carry a
monotonically increasing ``seq`` and the agent ``step`` they belong to. A
trailing partial line (the process died mid-write) is ignored on load: that
event never completed, so it is the one in-progress step the design allows
to be lost.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

Kind = Literal["model", "tool"]


def sync_dir(path: Path) -> None:
    """fsync a directory, so the entries made in it survive a host crash."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def make_dirs(path: Path) -> None:
    """Create ``path`` and its missing parents, syncing each new one's parent."""
    new = [d for d in (path, *path.parents) if not d.exists()]
    path.mkdir(parents=True, exist_ok=True)
    for d in reversed(new):  # outermost first, so each synced entry's parent is kept
        sync_dir(d.parent)


@dataclass(frozen=True)
class Event:
    """One recorded call: its order, step, kind, request, response and metadata."""

    seq: int
    step: int
    kind: Kind
    request: Any
    response: Any
    meta: dict[str, Any] = field(default_factory=dict)


class Recording:
    """An append-only JSONL file of events, fsynced on every append."""

    def __init__(self, path: Path | str):
        """Open the recording at ``path``, loading what it holds."""
        self.path = Path(path)
        self.events: list[Event] = list(self._load())

    def _load(self) -> Iterator[Event]:
        """Read the events, dropping a torn final line a crash left."""
        if not self.path.exists():
            return
        good = 0
        with self.path.open("rb") as f:
            for raw in f:
                if not raw.endswith(b"\n"):
                    break  # torn final write
                yield Event(**json.loads(raw))
                good += len(raw)
        if good < self.path.stat().st_size:
            # Drop the torn tail so the next append starts on a clean line.
            with self.path.open("r+b") as f:
                f.truncate(good)
                f.flush()
                os.fsync(f.fileno())

    @property
    def last_step(self) -> int:
        """The step of the last event, or -1 when empty."""
        return self.events[-1].step if self.events else -1

    def append(
        self, step: int, kind: Kind, request: Any, response: Any, **meta: Any
    ) -> Event:
        """Append an event and fsync it before returning."""
        event = Event(len(self.events), step, kind, request, response, meta)
        line = json.dumps(asdict(event), separators=(",", ":"), sort_keys=True) + "\n"
        created = not self.path.exists()
        make_dirs(self.path.parent)
        with self.path.open("ab") as f:
            f.write(line.encode())
            f.flush()
            os.fsync(f.fileno())
        if created:
            sync_dir(self.path.parent)
        self.events.append(event)
        return event

    def of_kind(self, kind: Kind) -> list[Event]:
        """The events of one kind, in order."""
        return [e for e in self.events if e.kind == kind]
