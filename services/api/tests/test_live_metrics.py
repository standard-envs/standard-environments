"""Live session metrics: what each CLI's steps count as, and that batches add up."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from ge_api.services.live_metrics import (
    add_totals,
    count_batch,
    fold,
    measures,
    totals_through,
)
from ge_cli_core.antigravity_session import project_antigravity_session
from ge_cli_core.claude_code_projection import project_claude_session
from ge_cli_core.codex_session import project_codex_session
from ge_cli_core.grok_session import GrokToolResult, project_grok_session
from ge_cli_core.pi_session import project_pi_session

Steps = list[dict[str, Any]]


def _at(second: int) -> str:
    """A time in the one minute and a half that every log here covers."""
    return f"2026-12-30T10:{second // 60:02}:{second % 60:02}.000Z"


def _log(*records: dict[str, Any]) -> bytes:
    """The records as a CLI writes them, one JSON object a line."""
    return b"".join(json.dumps(record).encode() + b"\n" for record in records)


def _claude() -> Steps:
    """Claude Code's log of the conversation."""
    usage = {
        "input_tokens": 100,
        "cache_read_input_tokens": 700,
        "cache_creation_input_tokens": 200,
        "output_tokens": 50,
    }

    def reply(name: str, second: int, block: dict[str, Any]) -> dict[str, Any]:
        """One assistant line."""
        message = {
            "id": name,
            "model": "claude-sonnet-5-6",
            "content": [block],
            "usage": usage,
            "stop_reason": "end_turn" if block["type"] == "text" else "tool_use",
        }
        return {"type": "assistant", "timestamp": _at(second), "message": message}

    failed = {
        "type": "tool_result",
        "tool_use_id": "c1",
        "content": "no",
        "is_error": True,
    }
    call = {"type": "tool_use", "id": "c1", "name": "Bash", "input": {}}
    return project_claude_session(
        _log(
            {"type": "user", "timestamp": _at(0), "message": {"content": "look"}},
            reply("m1", 2, call),
            {"type": "user", "timestamp": _at(3), "message": {"content": [failed]}},
            reply("m2", 5, {"type": "text", "text": "done"}),
            {"type": "user", "timestamp": _at(65), "message": {"content": "more"}},
        ),
        force=True,
    ).steps


def _codex() -> Steps:
    """Codex's log, which says nothing of the call's failure but its text."""
    usage = {
        "input_tokens": 1000,
        "cached_input_tokens": 700,
        "cache_write_input_tokens": 200,
        "output_tokens": 50,
    }
    said = {"type": "message", "role": "assistant"}
    asked = {"type": "message", "role": "user"}
    call = {"type": "function_call", "call_id": "c1", "name": "exec", "arguments": "{}"}
    result = {"type": "function_call_output", "call_id": "c1", "output": "exit code 1"}
    records = [
        (0, "session_meta", {"id": "s"}),
        (0, "response_item", {**asked, "content": [_text("look")]}),
        (2, "response_item", call),
        (2, "token_usage_record", {"model": "gpt-6-sol", "usage": usage}),
        (2, "response_item", result),
        (3, "event_msg", {"type": "token_count", "info": None}),
        (5, "response_item", {**said, "content": [_text("done")]}),
        (5, "token_usage_record", {"model": "gpt-6-sol", "usage": usage}),
        (5, "event_msg", {"type": "token_count", "info": None}),
        (65, "response_item", {**asked, "content": [_text("more")]}),
    ]
    return project_codex_session(
        _log(
            *(
                {"timestamp": _at(second), "type": kind, "payload": payload}
                for second, kind, payload in records
            )
        ),
        force=True,
    ).steps


def _text(value: str) -> dict[str, str]:
    """One text block of a Codex message."""
    return {"type": "output_text", "text": value}


def _antigravity() -> Steps:
    """Antigravity's log, whose input leaves the cached tokens out."""
    usage = {"input_tokens": 300, "output_tokens": 50, "cache_read_tokens": 700}
    call = {"name": "run", "args": {}}
    return project_antigravity_session(
        _log(
            {"type": "USER_INPUT", "created_at": _at(0), "content": "look"},
            {
                "type": "PLANNER_RESPONSE",
                "created_at": _at(2),
                "step_index": 1,
                "tool_calls": [call],
                **usage,
            },
            {
                "type": "GENERIC",
                "created_at": _at(3),
                "step_index": 2,
                "status": "ERROR",
            },
            {
                "type": "PLANNER_RESPONSE",
                "created_at": _at(5),
                "content": "done",
                **usage,
            },
            {"type": "USER_INPUT", "created_at": _at(65), "content": "more"},
        ),
        force=True,
    ).steps


def _pi() -> Steps:
    """Pi's log of the conversation."""
    usage = {"input": 100, "output": 50, "cacheRead": 700, "cacheWrite": 200}

    def line(number: int, second: int, **message: Any) -> dict[str, Any]:
        """One message record."""
        return {
            "type": "message",
            "id": f"e{number}",
            "parentId": f"e{number - 1}" if number > 1 else None,
            "timestamp": _at(second),
            "message": message,
        }

    call = {"type": "toolCall", "id": "c1", "name": "bash", "arguments": {}}
    text = [{"type": "text", "text": "words"}]
    said = {"role": "assistant", "usage": usage}
    failed = {"role": "toolResult", "toolCallId": "c1", "isError": True}
    return project_pi_session(
        _log(
            {"type": "session", "version": 3, "id": "s", "timestamp": _at(0)},
            line(1, 0, role="user", content=text),
            line(2, 2, **said, content=[call], stopReason="toolUse"),
            line(3, 3, **failed, content=text),
            line(4, 5, **said, content=text, stopReason="stop"),
            line(5, 65, role="user", content=text),
        ),
        force=True,
    ).steps


def _grok() -> Steps:
    """Grok's log, which holds neither times nor the tokens of a reply."""
    call = {"type": "tool_use", "id": "c1", "name": "Bash", "input": {}}

    def line(role: str, block: dict[str, Any]) -> dict[str, Any]:
        """One message record."""
        return {"role": role, "message": {"content": [block]}}

    text = {"type": "text", "text": "words"}
    return project_grok_session(
        _log(
            line("user", text),
            line("assistant", call),
            line("assistant", text),
            line("user", text),
        ),
        results={"c1": GrokToolResult("no", True)},
        force=True,
    ).steps


READERS: dict[str, Callable[[], Steps]] = {
    "claude-code": _claude,
    "codex": _codex,
    "antigravity": _antigravity,
    "pi": _pi,
    "grok": _grok,
}


def _shown(steps: Steps, cli: str) -> dict[str, Any]:
    """Every figure of a session sent as one batch."""
    found = measures(count_batch(steps, cli).totals)
    return {key: figure["value"] for key, figure in found.items()}


@pytest.mark.parametrize("cli", READERS)
def test_one_conversation_has_the_same_figures_from_every_cli(cli: str) -> None:
    """Two replies, a failed call and a minute's wait read alike, and what a CLI does
    not record is unknown and never 0."""
    expected: dict[str, Any] = {
        "model_calls": 2,
        "input_tokens": 2000,
        "cached_input_tokens": 1400,
        "output_tokens": 100,
        "cache_write_input_tokens": None if cli == "antigravity" else 400,
        "net_tokens": 700,
        "cache_hit_rate": pytest.approx(0.7),
        "tool_calls": 1,
        "tool_errors": 1,
        "waiting_ms": 60_000,
        "turn_ms": 5_000,
    }
    if cli == "codex":
        expected["tool_errors"] = None
    if cli == "grok":
        known = ("model_calls", "tool_calls", "tool_errors")
        expected = {k: v if k in known else None for k, v in expected.items()}
    assert _shown(READERS[cli](), cli) == expected


@pytest.mark.parametrize("cli", READERS)
def test_any_split_into_batches_adds_up_to_a_full_count(cli: str) -> None:
    """Every way to cut two rounds of the conversation in three, empty batches
    included, stores what one count of all its steps gives."""
    steps = READERS[cli]() * 2
    whole = fold(None, count_batch(steps, cli), 1)
    assert whole is not None
    for first in range(len(steps) + 1):
        for second in range(first, len(steps) + 1):
            stored = None
            parts = (steps[:first], steps[first:second], steps[second:])
            for number, part in enumerate(parts, 1):
                stored = fold(stored, count_batch(part, cli), number)
            assert stored == {**whole, "last_batch": 3}
            stored = json.loads(json.dumps(stored))
            assert fold(stored, count_batch([], cli), 4) == {**whole, "last_batch": 4}


def test_a_session_with_an_uncounted_batch_has_no_metrics() -> None:
    """One that began before the column, or whose batch an older server took, stays
    empty; a partial count would read as the whole."""
    one = count_batch(_claude(), "claude-code")
    assert fold(None, one, 2) is None
    stored = fold(None, one, 1)
    assert fold(stored, one, 3) is None
    assert fold(stored, one, 2) is not None


def test_totals_that_miss_the_last_batch_are_not_read() -> None:
    """An older server may take a session's last batch and leave the column behind."""
    batch = count_batch(_claude(), "claude-code")
    stored = fold(fold(None, batch, 1), batch, 2)
    assert totals_through(stored, 3) is None
    assert totals_through(None, 0) is None
    current = totals_through(stored, 2)
    assert current is not None and current["model_calls"] == 4


def test_a_counter_added_later_is_unknown_for_older_sessions() -> None:
    """Totals stored without it go on without it, alone and summed with newer ones."""
    batch = count_batch(_claude(), "claude-code")
    stored = fold(None, batch, 1)
    assert stored is not None
    old = {k: v for k, v in stored["totals"].items() if k != "tool_errors"}
    later = fold({**stored, "totals": old}, batch, 2)
    assert later is not None and "tool_errors" not in later["totals"]
    summed = measures(add_totals(batch.totals, later["totals"]))
    assert summed["tool_errors"]["value"] is None
    assert summed["tool_calls"]["value"] == 3


def test_figures_say_how_much_they_cover() -> None:
    """A Claude Code and a Codex session together know one of their two results."""
    both = add_totals(
        count_batch(_claude(), "claude-code").totals,
        count_batch(_codex(), "codex").totals,
    )
    errors = measures(both)["tool_errors"]
    assert (errors["value"], errors["covered"], errors["eligible"]) == (1, 1, 2)


@pytest.mark.parametrize("cli", [cli for cli in READERS if cli != "codex"])
def test_an_unflagged_result_succeeded_where_the_reader_flags_failures(
    cli: str,
) -> None:
    """These readers leave the flag off a result that worked, so 0 errors is known."""
    steps = READERS[cli]()
    (result,) = next(s for s in steps if s.get("tool_calls"))["observation"]["results"]
    del result["extra"]
    assert _shown(steps, cli)["tool_errors"] == 0


def test_a_codex_result_counts_once_its_reader_flags_it() -> None:
    """A CLI outside the list is read by the flag its results carry."""
    steps = _codex()
    (result,) = next(s for s in steps if s.get("tool_calls"))["observation"]["results"]
    result["extra"] = {"tool_result_is_error": False}
    assert _shown(steps, "codex")["tool_errors"] == 0


def test_a_result_that_never_came_is_not_a_success() -> None:
    """A call with the reader's missing mark leaves the errors unknown."""
    steps = _claude()
    (result,) = next(s for s in steps if s.get("tool_calls"))["observation"]["results"]
    result["extra"] = {"tool_result_missing": True}
    assert _shown(steps, "claude-code")["tool_errors"] is None


def test_a_session_that_called_no_tool_had_no_errors() -> None:
    """With nothing to cover, 0 is what happened, for Codex too."""
    steps = [step for step in _codex() if not step.get("tool_calls")]
    assert _shown(steps, "codex")["tool_errors"] == 0


@pytest.mark.parametrize(
    "metrics",
    [
        None,
        "1000",
        {"prompt_tokens": 1000},
        {"prompt_tokens": "1000", "completion_tokens": 50},
        {"prompt_tokens": True, "completion_tokens": 50},
        {"prompt_tokens": -1, "completion_tokens": 50},
        {"prompt_tokens": 10, "completion_tokens": 5, "cached_tokens": 11},
        {"prompt_tokens": 10, "completion_tokens": 5, "cached_tokens": None},
    ],
)
def test_a_reply_with_unusable_usage_lowers_coverage_only(metrics: Any) -> None:
    """It is a model call, but none of its tokens reach a total."""
    good = _claude()
    bad = {"source": "agent", "message": "", "metrics": metrics}
    found = measures(count_batch([*good, bad], "claude-code").totals)
    net = found["net_tokens"]
    assert (net["value"], net["covered"], net["eligible"]) == (700, 2, 3)


def test_cache_writes_cover_the_replies_that_report_them() -> None:
    """Codex leaves the count out of some records; a reported 0 is still known."""
    first, second = (step for step in _codex() if step["source"] == "agent")
    del second["metrics"]["extra"]["cache_write_input_tokens"]
    for sent in (200, 0):
        first["metrics"]["extra"]["cache_write_input_tokens"] = sent
        found = measures(count_batch([first, second], "codex").totals)
        writes, net = found["cache_write_input_tokens"], found["net_tokens"]
        assert (writes["value"], writes["covered"], writes["eligible"]) == (sent, 1, 2)
        assert (net["value"], net["covered"]) == (700, 2)


def test_a_reply_that_names_no_cached_tokens_had_none() -> None:
    """Antigravity leaves the count out, and its input is then all new."""
    usage = {"prompt_tokens": 300, "completion_tokens": 50}
    step = {"source": "agent", "message": "", "metrics": usage}
    shown = _shown([step], "antigravity")
    assert (shown["net_tokens"], shown["cache_hit_rate"]) == (350, 0)


@pytest.mark.parametrize(
    "timestamp",
    [None, 5, "", "soon", "2026-12-30T10:00:03", "2026-13-40T00:00:00Z"],
)
def test_a_step_with_no_usable_time_is_passed_over(timestamp: Any) -> None:
    """The steps around it are timed as if they were neighbours."""
    steps = _claude()
    steps.insert(2, {"source": "agent", "message": "", "timestamp": timestamp})
    totals = count_batch(steps, "claude-code").totals
    assert (totals["steps"], totals["timed_steps"]) == (5, 4)
    assert (totals["waiting_ms"], totals["turn_ms"]) == (60_000, 5_000)


@pytest.mark.parametrize(
    ("source", "tool_calls", "after", "waited"),
    [
        ("agent", [], "user", True),
        ("agent", [], "system", True),
        ("agent", [], "agent", False),
        ("agent", [{"tool_call_id": "c1"}], "user", False),
        ("user", [], "user", False),
    ],
)
def test_waiting_starts_at_a_last_reply_and_ends_at_anothers_step(
    source: str, tool_calls: list[dict[str, str]], after: str, waited: bool
) -> None:
    """A message typed while a tool runs, or a second reply in a row, ends no wait."""
    steps: Steps = [
        {"source": source, "tool_calls": tool_calls, "timestamp": _at(0)},
        {"source": after, "timestamp": _at(9)},
    ]
    totals = count_batch(steps, "claude-code").totals
    spent = (totals["waiting_ms"], totals["turn_ms"])
    assert spent == ((9_000, 0) if waited else (0, 9_000))


def test_a_clock_that_goes_back_adds_no_time() -> None:
    """A step dated before the one it follows leaves both times as they were."""
    late, early = (
        {"source": "user", "message": "", "timestamp": _at(second)}
        for second in (30, 10)
    )
    totals = count_batch([late, early], "claude-code").totals
    assert (totals["waiting_ms"], totals["turn_ms"]) == (0, 0)


@pytest.mark.parametrize("broken", ["text", 5, [1], {"results": "text"}])
def test_a_step_of_another_shape_still_counts(broken: Any) -> None:
    """The route takes any object as a step, so none may fail its batch."""
    step = {"source": "agent", "tool_calls": broken, "observation": broken}
    totals = count_batch([step], "claude-code").totals
    assert (totals["model_calls"], totals["tool_calls"]) == (1, 0)


def test_a_step_that_made_no_model_call_adds_no_tokens() -> None:
    """An agent step that says 0 calls is neither a call nor usage."""
    steps = _claude()
    for step in steps:
        if step["source"] == "agent":
            step["llm_call_count"] = 0
    totals = count_batch(steps, "claude-code").totals
    assert (totals["model_calls"], totals["net_tokens"]) == (0, 0)
