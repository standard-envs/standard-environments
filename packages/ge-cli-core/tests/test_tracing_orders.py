"""Every order of tracing switches and work, judged from the order alone."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from functools import cache
from itertools import product
from typing import Any

import pytest

from ge_cli_core.claude_code_projection import TracingPeriods, project_claude_session
from ge_cli_core.codex_session import project_codex_session
from ge_cli_core.pi_session import project_pi_session

#: A period no switch gives, for work whose own is not known.
UNKNOWN = -1


def _line(at: int | None, **event: Any) -> bytes:
    """One log line, dated on the test's clock unless *at* is None."""
    stamp = {} if at is None else {"timestamp": f"1970-01-01T00:00:{at:02}.000Z"}
    return json.dumps({**event, **stamp}).encode() + b"\n"


@cache
def _claude(event: str, at: int) -> list[bytes]:
    """The lines Claude Code writes for *event*."""
    name, when = f"{event}{at}", None if event == "undated" else at
    if event == "reply":
        content = [{"type": "text", "text": name}]
        message = {"id": name, "role": "assistant", "content": content}
        return [_line(at, type="assistant", message=message)]
    extra: dict[str, Any] = {}
    if event == "notice":
        name, extra = f"<task-notification>{name}", {"promptSource": "system"}
    elif event == "summary":
        extra = {"isCompactSummary": True}
    return [_line(when, type="user", message={"content": name}, **extra)]


@cache
def _codex(event: str, at: int) -> list[bytes]:
    """The records Codex writes for *event*."""
    name, when = f"{event}{at}", None if event == "undated" else at
    tag, role, kind = "subagent_notification", "user", "input_text"
    if event == "notice":
        name = f"<{tag}>{name}</{tag}>"
    elif event == "reply":
        role, kind = "assistant", "output_text"
    message = {
        "type": "message",
        "role": role,
        "content": [{"type": kind, "text": name}],
    }
    said = _line(when, type="response_item", payload=message)
    if event == "reply":
        ended = {"type": "token_count", "info": None}
        return [said, _line(at, type="event_msg", payload=ended)]
    if event == "notice":
        return [said]
    return [_line(when, type="event_msg", payload={"type": "task_started"}), said]


@cache
def _pi(event: str, at: int) -> list[bytes]:
    """The records Pi writes for *event*."""
    name, when = f"{event}{at}", None if event == "undated" else at
    role = "assistant" if event == "reply" else "user"
    message = {"role": role, "content": [{"type": "text", "text": name}]}
    return [_line(when, type="message", message=message)]


def _orders(recaps: tuple[str, ...]) -> Iterator[tuple[str, ...]]:
    """All orders of three events, and those of five that hold a switch. Losing the
    state first or last says no more than the shorter order does."""
    events = ("switch", "lose", "prompt", "undated", "reply", *recaps)
    yield from product(events, repeat=3)
    for order in product(events, repeat=5):
        if "switch" in order and "lose" not in (order[0], order[-1]):
            yield order


def _sent(
    project: Callable[..., Any], parts: list[list[bytes]], switches: tuple[float, ...]
) -> list[str]:
    """The names sent when each of *parts* is read chunk by chunk, and the saved state
    loses its turns between two parts, as one from an earlier build has none."""
    known: dict[str, Any] = {}
    data, previous, names = b"", None, []
    for part in parts:
        known = {k: v for k, v in known.items() if k not in ("turns", "unopened")}
        for index, chunk in enumerate(part):
            piece = project(
                data + chunk,
                force=index == len(part) - 1,
                periods=TracingPeriods(switches),
                previous=previous,
                carried=known,
            )
            data = (data + chunk)[piece.consumed :]
            known, previous = piece.carried or {}, piece.interval
            names += [step["message"] for step in piece.steps]
    return re.findall(r"[a-z]+\d", " ".join(names))


def _allowed(order: tuple[str, ...], opens: tuple[str, ...]) -> list[str]:
    """What may be sent, undated prompts aside. *opens* is what starts a log's first
    turn when no prompt has."""
    period, began, answers = 0, None, None
    names = []
    for at, event in enumerate(order):
        shown = period % 2 == 0
        if event == "switch":
            period += 1
        elif event == "lose":
            if set(order[:at]) - {"switch", "lose"}:
                began = answers = UNKNOWN
        elif event == "prompt":
            began, answers = period if began is None else began, period
        else:
            if event in ("notice", "summary"):
                shown = shown and began == period
            if began is None:
                began = period if event in opens else UNKNOWN
                answers = began
            if event == "reply":
                shown = shown and answers == period
        if event not in ("switch", "lose") and (shown or "switch" not in order):
            names.append(f"{event}{at}")
    return [name for name in names if "undated" not in name]


@pytest.mark.parametrize(
    ("project", "write", "recaps", "opens"),
    [
        (project_claude_session, _claude, ("notice", "summary"), ("notice", "reply")),
        (project_codex_session, _codex, ("notice",), ()),
        (project_pi_session, _pi, (), ()),
    ],
    ids=["claude", "codex", "pi"],
)
def test_every_order_sends_only_work_known_to_be_public(
    project: Callable[..., Any],
    write: Callable[[str, int], list[bytes]],
    recaps: tuple[str, ...],
    opens: tuple[str, ...],
) -> None:
    """Unknown work counts as private, and where a read ends changes nothing."""
    wrong = []
    for order in _orders(recaps):
        switches = tuple(float(i) for i, name in enumerate(order) if name == "switch")
        parts: list[list[bytes]] = [[]]
        for at, event in enumerate(order):
            if event == "lose":
                parts.append([])
            elif event != "switch":
                parts[-1] += write(event, at)
        parts = [part for part in parts if part]
        split = _sent(project, parts, switches)
        whole = _sent(project, [[b"".join(part)] for part in parts], switches)
        named = [name for name in split if "undated" not in name]
        if split != whole or named != _allowed(order, opens):
            wrong.append((order, whole, split, _allowed(order, opens)))
    assert wrong == []
