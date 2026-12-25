"""Grok sessions reach their workflow with the model and tokens Grok counted."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_workflow_grok import (  # noqa: F401
    OTHER_SID,
    SID,
    Grok,
    _steps,
    _text,
    grok,
    sent,
)
from typer.testing import CliRunner

from ge_cli import _push
from ge_cli import _workflow_state as state
from ge_cli.main import app

MODEL = "grok-4.7-high"


def _write_usage(grok: Grok, *turns: tuple[str, int], sid: str = SID) -> Path:  # noqa: F811
    """Write Grok 2.0.25's usage file with a turn per prompt id and token total."""
    file = grok.home / "agent-host" / "sessions" / sid / "usage.json"
    file.parent.mkdir(parents=True, exist_ok=True)
    counts = [
        dict(
            turnNumber=number,
            endedAt="2026-12-25T03:16:09.308951494+00:00",
            turnId=prompt,
            inputTokens=total - 10,
            outputTokens=10,
            cachedReadTokens=5,
            totalTokens=total,
            primaryModelId=MODEL,
        )
        for number, (prompt, total) in enumerate(turns, start=1)
    ]
    session = dict(totalTokens=sum(total for _, total in turns), primaryModelId=MODEL)
    file.write_text(json.dumps(dict(sessionId=sid, session=session, turns=counts)))
    return file


def _turn(grok: Grok, prompt: str, *, sid: str = SID, stop: bool = True) -> None:  # noqa: F811
    """Run one whole turn whose prompt id is *prompt*, up to its Stop hook."""
    path = grok.file(sid)
    grok.hook(
        "user_prompt_submit",
        path if path.exists() else None,
        sid=sid,
        prompt=prompt,
        promptId=prompt,
    )
    grok.user(path, prompt)
    grok.assistant(path, _text(f"reply to {prompt}"))
    if stop:
        grok.hook("stop", path, sid=sid, promptId=prompt, reason="end_turn")


def _totals(sent: list[tuple[str, dict[str, Any]]]) -> list[int | None]:  # noqa: F811
    """The session total each batch gave, None where it gave none."""
    return [body.get("total_tokens") for route, body in sent if route == "batches"]


def test_each_turn_sends_its_model_and_the_session_total(
    grok: Grok,  # noqa: F811
    sent: list[Any],  # noqa: F811
) -> None:
    """The total grows turn by turn, and no turn is counted twice."""
    _write_usage(grok, ("p1", 100))
    _turn(grok, "p1")
    assert _totals(sent)[-1] == 100
    assert sent[-1][1]["model_name"] == MODEL
    _write_usage(grok, ("p1", 100), ("p2", 250))
    _turn(grok, "p2")
    assert _totals(sent)[-1] == 350
    grok.hook("stop", grok.file())
    assert {total for total in _totals(sent) if total} == {100, 350}


def test_a_count_written_after_the_reply_was_sent_follows_it(
    grok: Grok,  # noqa: F811
    sent: list[Any],  # noqa: F811
) -> None:
    """The next hook sends a total that came too late for its own turn's batch."""
    _turn(grok, "p1")
    assert len(_steps(sent)) == 2
    assert _totals(sent) == [None] * len(sent)
    _write_usage(grok, ("p1", 100))
    grok.hook("stop", grok.file())
    assert _totals(sent)[-1] == 100
    assert sent[-1][1]["steps"] == []


def test_a_turn_with_tracing_off_is_not_counted(
    grok: Grok,  # noqa: F811
    sent: list[Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A private turn hides its tokens as it hides its text."""
    monkeypatch.setattr(time, "time", lambda: grok.now + 0.5)
    _write_usage(grok, ("p1", 100))
    _turn(grok, "p1")
    with state.tracing_switch(Path.cwd(), off=True):
        pass
    _write_usage(grok, ("p1", 100), ("private", 9_000))
    _turn(grok, "private")
    with state.tracing_switch(Path.cwd(), off=False):
        pass
    _write_usage(grok, ("p1", 100), ("private", 9_000), ("p3", 30))
    _turn(grok, "p3")
    assert "reply to p3" in [step["message"] for step in _steps(sent)]
    assert _totals(sent)[-1] == 130
    assert all((total or 0) < 9_000 for total in _totals(sent))


def test_a_fork_counts_only_its_own_turns(
    grok: Grok,  # noqa: F811
    sent: list[Any],  # noqa: F811
) -> None:
    """Grok copies the parent's counts into a fork; the parent has sent those."""
    parent = grok.file()
    grok.user(parent, "p1")
    grok.assistant(parent, _text("reply to p1"))
    _write_usage(grok, ("p1", 100))
    fork = grok.file(OTHER_SID)
    grok.lines[fork] = list(grok.lines[parent])
    grok._flush_file(fork)
    usage = _write_usage(grok, ("p1", 100), ("f1", 40), sid=OTHER_SID)
    (usage.parent / "grok-fork").write_text(SID)
    _turn(grok, "f1", sid=OTHER_SID)
    assert [step["message"] for step in _steps(sent)] == ["f1", "reply to f1"]
    assert _totals(sent)[-1] == 40


def test_a_run_that_follows_done_counts_from_zero(
    grok: Grok,  # noqa: F811
    sent: list[Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grok counts a whole session, but each run shows only its own turns."""
    monkeypatch.setenv("GROK_SESSION_ID", SID)
    monkeypatch.setattr(time, "time", lambda: grok.now + 0.5)
    _write_usage(grok, ("p1", 100))
    _turn(grok, "p1", stop=False)
    done = CliRunner().invoke(app, ["workflow", "done"])
    assert done.exit_code == 0, done.output
    grok.hook("stop", grok.file(), promptId="p1", reason="end_turn")
    _write_usage(grok, ("p1", 100), ("p2", 7))
    _turn(grok, "p2")
    totals: dict[str, int] = {}
    for route, body in sent:
        if route == "batches" and body.get("total_tokens"):
            totals[body["run"]] = body["total_tokens"]
    assert list(totals.values()) == [100, 7]


def test_a_lost_reply_does_not_count_a_turn_twice(
    grok: Grok,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch sent again gives the total it first gave, and later turns add to it."""
    bodies: list[dict[str, Any]] = []
    stored = [0, 0, None]

    def answer(request: httpx.Request) -> httpx.Response:
        """Store the first batch with steps but lose its reply."""
        body = json.loads(request.content)
        if not request.url.path.endswith("/batches"):
            return httpx.Response(200, json={"run_id": SID, "ended_at": "now"})
        bodies.append(body)
        new = body["batch"] == stored[0] + 1
        if new:
            stored[:] = [
                body["batch"],
                stored[1] + len(body["steps"]),
                body.get("total_tokens", stored[2]),
            ]
        if new and body["batch"] == 1:
            raise httpx.ReadError("lost reply")
        return httpx.Response(
            200, json=dict(stored=new, last_batch=stored[0], last_step_id=stored[1])
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(answer))
    )
    _write_usage(grok, ("p1", 100))
    _turn(grok, "p1")
    _write_usage(grok, ("p1", 100), ("p2", 7))
    _turn(grok, "p2")
    first = [body for body in bodies if body["batch"] == 1]
    assert len(first) > 1
    assert len({body.get("total_tokens") for body in first}) == 1
    assert stored[2] == 107


@pytest.mark.parametrize(
    "content",
    ["", "[]", '{"turns": 3}', '{"turns": [null, {"turnId": "p1"}, {"turnId": 4}]}'],
)
def test_a_usage_file_that_cannot_be_read_never_holds_a_reply(
    grok: Grok,  # noqa: F811
    sent: list[Any],  # noqa: F811
    content: str,
) -> None:
    """The text still goes out, with no count."""
    _write_usage(grok).write_text(content)
    _turn(grok, "p1")
    assert len(_steps(sent)) == 2
    assert _totals(sent) == [None] * len(sent)


def test_a_linked_usage_file_is_not_followed(
    grok: Grok,  # noqa: F811
    sent: list[Any],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Only a file inside the Grok home itself is read."""
    file = _write_usage(grok, ("p1", 100))
    outside = tmp_path / "outside.json"
    file.rename(outside)
    file.symlink_to(outside)
    _turn(grok, "p1")
    assert len(_steps(sent)) == 2
    assert _totals(sent) == [None] * len(sent)
