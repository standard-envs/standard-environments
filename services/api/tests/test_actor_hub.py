"""What a team's hub logged of its seats, in a step or over the trial (STA-1839)."""

from __future__ import annotations

import json
import pickle
import tracemalloc
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from actor_metrics_support import (
    COST,
    DEV_BUILD,
    DEV_CHECK,
    LEAD,
    LISTED,
    SavedRun,
    _clock,
    _extract,
    _hub_call,
    _hub_usage,
    _one_seat,
    _picked,
    _steps,
    _tokens,
    _trace,
    _turn,
    _usage,
    _write,
)
from actor_metrics_support import no_bundled_prices as no_bundled_prices
from actor_metrics_support import prepare as prepare
from actor_metrics_support import read as read
from test_session_ttft import CODEX, GROK, _codex, _grok

from ge_api.services import (
    actor_metrics,
    team_hub,
)
from ge_core.harbor.team_evidence import (
    MessageLog,
    PlannedSeatSpec,
    StepRecords,
    parse_team_evidence,
    step_records,
)

#: A trace whose tokens are all 0, which is no count, beside a number of cache writes.
NO_COUNT = {
    **_trace("codex", LISTED, _turn(10)),
    "final_metrics": {
        "total_prompt_tokens": 0,
        "total_completion_tokens": 0,
        "extra": {"total_cache_write_input_tokens": 3},
    },
}
DEV_BUILD_UNPRICED = _trace(
    "codex", LISTED, _turn(10, metrics=_usage(100, 10)), _turn(40, metrics=_usage(9, 1))
)


@pytest.mark.parametrize(
    ("entry", "counted"),
    [
        ({"unpriced": 1}, (None, None, 2, 3, 0.2)),
        ({"unpriced": 3, "usd": 0}, (None, None, 0, 3, None)),
        ({"unpriced": None}, (None, None, 0, 3, None)),
    ],
    ids=["part priced", "none priced", "not told"],
)
def test_a_hub_counts_the_calls_of_a_seat_that_left_no_trace(
    tmp_path: Path, entry: dict[str, Any], counted: tuple[Any, ...]
) -> None:
    """Its summary says how many calls there were and what the priced ones cost."""
    _write(tmp_path, _hub_usage(**entry))
    row = _extract(tmp_path)[("", "dev")]
    known = row["document"]["metrics"].get("known_cost_usd", {}).get("value")
    assert (*_picked(row, *COST), known) == counted


def test_a_traced_seat_is_counted_by_its_trace_beside_the_hub(tmp_path: Path) -> None:
    """The hub also counts refused calls, which would hide the price of every turn."""
    trace = _trace("claude-code", LISTED, _turn(0, metrics=_usage(700, 7, 200)))
    hub = _hub_usage(requests=2, unpriced=1)
    _write(tmp_path, {**_one_seat("dev", trace), **hub})
    row = _extract(tmp_path)[("", "dev")]
    assert _picked(row, *COST) == (None, pytest.approx(0.00127), 1, 1)


def test_a_hubs_whole_cost_with_no_count_keeps_the_calls_of_the_trace(
    tmp_path: Path,
) -> None:
    """A log can state what all calls cost and not how many there were."""
    _write(
        tmp_path, {**_one_seat("dev", DEV_BUILD_UNPRICED), **_hub_usage(requests=None)}
    )
    row = _extract(tmp_path)[("", "dev")]
    assert _picked(row, *COST) == (0.2, None, 2, 2)


@pytest.mark.parametrize("traced", [True, False])
def test_a_hubs_whole_cost_with_no_count_takes_the_calls_of_its_log(
    tmp_path: Path, read: Counter[str], traced: bool
) -> None:
    """The log's rows say how many calls the amount paid for; one refused paid none."""
    calls = [_hub_call("dev", LISTED, _tokens(500, 7))] * 3
    calls.append(_hub_call("dev", LISTED, "", status=429))
    seat = _one_seat("dev", DEV_BUILD_UNPRICED) if traced else {}
    log = {"agent/hub/model_calls.json": calls}
    _write(tmp_path, {**seat, **_hub_usage(requests=None), **log})
    row = _extract(tmp_path)[("", "dev")]
    assert _picked(row, *COST) == (0.2, None, 3, 3)
    assert read["agent/hub/model_calls.json"] == 1
    # A hub that counted them needs no log.
    _write(tmp_path, _hub_usage())
    _extract(tmp_path)
    assert read["agent/hub/model_calls.json"] == 1


async def test_seat_files_beside_a_steps_folder_keep_their_hub_and_session(
    prepare: Callable[..., Any], tmp_path: Path
) -> None:
    """The trial's own `agent/` is read by name, also beside a step's folder."""
    launched = {"launch_utc": _clock(0), "exit_utc": _clock(70)}
    _write(
        tmp_path / "trial",
        {
            "agent/dev/trajectory.json": DEV_CHECK,
            f"agent/dev/{CODEX}": _codex(500, model=LISTED),
            "agent/hub/lifecycle.json": {"seats": {"dev": launched}},
            "steps/build/verifier/reward.txt": b"1",
            **_hub_usage(),
        },
    )
    run = SavedRun({"step_results": [{"step_name": "build"}]}, seats=("dev",))
    await prepare(run)
    row = run.actor_rows[("", "dev")]
    assert _picked(row, "wall_seconds", *COST) == (70, 0.2, None, 3, 3)
    assert _picked(row, "ttft_p50_ms", "ttft_source") == (500, "session")


@pytest.mark.parametrize(
    ("trace", "tokens", "written"),
    [
        (DEV_CHECK, {**_tokens(100, 10), "cache_write": 7}, 7),
        (None, {**_tokens(100, 10), "cache_write": 7}, 7),
        (None, {"input": 100, "output": 10, "cache_write": 7}, 7),
        (None, {"input": 100, "output": 10}, None),
        # More than the trace's whole input cannot be part of it.
        (DEV_CHECK, {**_tokens(100, 10), "cache_write": 701}, None),
        # Its tokens are the hub's, so its writes are too.
        (NO_COUNT, {**_tokens(100, 10), "cache_write": 7}, 7),
    ],
    ids=[
        "trace says none",
        "hub alone",
        "one bucket",
        "never recorded",
        "past input",
        "trace of zeros",
    ],
)
def test_cache_writes_come_from_the_hub_only_where_it_counted_them(
    tmp_path: Path, trace: Any, tokens: dict[str, int], written: int | None
) -> None:
    """The hub fills a count the seat's trace left empty; no count is no zero."""
    traced = {"agent/dev/trajectory.json": trace} if trace else {}
    _write(tmp_path, {**traced, **_hub_usage(tokens=tokens)})
    assert _extract(tmp_path)[("", "dev")]["n_cache_write_tokens"] == written


@pytest.mark.parametrize(
    ("life", "whole"),
    [
        ({"cli": "codex"}, True),
        ({"status": "unassigned"}, True),
        ({"startup_error": "no such model"}, True),
        ({"launch_utc": _clock(0)}, False),
        ({"exit": 1}, False),
    ],
    ids=["not launched", "unassigned", "failed start", "launched", "exited"],
)
def test_a_step_that_a_seat_did_nothing_in_hides_none_of_its_work(
    tmp_path: Path, life: dict[str, Any], whole: bool
) -> None:
    """As its `trial_team_members` row: a hub lists its idle seats too, and one that
    ran and left nothing has work that is not known."""
    files = {
        "steps/a/agent/dev/trajectory.json": DEV_BUILD,
        "steps/b/agent/lead/trajectory.json": LEAD,
        "steps/b/agent/hub/lifecycle.json": {"seats": {"dev": life}},
    }
    _write(tmp_path, files)
    payload = {"step_results": [*_steps("a", "b").values()]}
    rows = _extract(tmp_path, step_records(payload), seats=("dev", "lead"))
    row = rows[("", "dev")]
    shown = ("status", "turns", "cost_usd", "total_calls")
    assert _picked(row, *shown) == (
        ("available", 2, 0.75, 2) if whole else ("unavailable", None, None, None)
    )
    assert (("b", "dev") in rows) != whole
    [member, _] = parse_team_evidence(tmp_path, payload).members
    names = ("n_input_tokens", "n_output_tokens", "cost_usd")
    assert _picked(row, *names) == tuple(getattr(member, name) for name in names)


@pytest.mark.parametrize(
    ("life", "entry", "named"),
    [
        ({"cli": "script", "launch_utc": _clock(0), "exit": 0}, None, None),
        ({"assigned": False, "launch_utc": _clock(0)}, None, None),
        ({"launch_utc": _clock(0), "exit": "not_started"}, None, None),
        ({"launch_utc": _clock(0), "exit": "not_installed"}, None, None),
        (None, {"requests": 0}, None),
        (None, None, {"role": "reviewer"}),
    ],
    ids=["script", "no task", "not started", "not installed", "no call", "named"],
)
def test_a_step_that_a_seat_called_no_model_in_hides_none_of_its_work(
    tmp_path: Path, life: Any, entry: Any, named: Any
) -> None:
    """The run's own evidence counts no such seat among those that left no trace."""
    logs = {
        "lifecycle": {
            "seats": {"lead": {"exit": 0}, **({"dev": life} if life else {})}
        },
        "usage": {"agents": {"dev": entry} if entry else {}},
    }
    files = {
        "steps/a/agent/dev/trajectory.json": DEV_BUILD,
        "steps/b/agent/lead/trajectory.json": LEAD,
        **{f"steps/b/agent/hub/{name}.json": body for name, body in logs.items()},
    }
    _write(tmp_path, files)
    [first, second] = _steps("a", "b").values()
    if named:
        second["agent_result"] = {"metadata": {"team": {"seats": {"dev": named}}}}
    payload = {"step_results": [first, second]}
    rows = _extract(tmp_path, step_records(payload), seats=("dev", "lead"))
    row = rows[("", "dev")]
    assert _picked(row, "status", "turns", "cost_usd") == ("available", 2, 0.75)
    assert ("b", "dev") not in rows
    assert rows[("b", "")]["turns"] == rows[("b", "lead")]["turns"] == 2
    usage = parse_team_evidence(tmp_path, payload).usage
    assert usage is not None and usage.untraced_seats == 0


@pytest.mark.parametrize(
    "logs",
    [
        {"lifecycle": b"{"},
        {"lifecycle": b"{", "usage": {}},
        {"lifecycle": {}, "usage": b"{"},
        {"lifecycle": {}, "usage": []},
        {"lifecycle": {}},
        {"usage": {}},
        {"model_calls": []},
        {"messages": []},
    ],
    ids=[
        "life",
        "life alone",
        "usage",
        "usage is a list",
        "no usage",
        "no life",
        "calls alone",
        "messages alone",
    ],
)
def test_a_hub_that_cannot_be_read_leaves_its_steps_seats_unknown(
    tmp_path: Path, logs: dict[str, Any]
) -> None:
    """It may have named a seat that left no trace, so no total is whole."""
    hub = {f"steps/b/agent/hub/{name}.json": body for name, body in logs.items()}
    _write(tmp_path, {"steps/a/agent/dev/trajectory.json": DEV_BUILD, **hub})
    row = _extract(tmp_path, _steps("a", "b"))[("", "dev")]
    assert _picked(row, "status", "turns", "cost_usd") == ("unavailable", None, None)


SAID = [
    {"n": 1, "from": "lead", "to": ["dev"], "text": "hi"},
    {"n": 2, "from": "dev", "to": ["lead"], "text": "ok"},
]


def _talk(*later: dict[str, Any]) -> list[dict[str, Any]]:
    """A second step's message log: the hub keeps its board, so *later* follows the
    first step's messages."""
    return [*SAID, *({"n": n, "text": "x", **m} for n, m in enumerate(later, 3))]


def _second_step(
    root: Path, logs: dict[str, Any], named: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Save a team whose dev worked in step a and left no trace in step b, whose hub
    left *logs* and whose result names *named*; return Harbor's result."""
    ran = {"cli": "codex", "launch_utc": _clock(0), "exit_utc": _clock(9), "exit": 0}
    files = {
        "steps/a/agent/dev/trajectory.json": DEV_BUILD,
        "steps/a/agent/hub/lifecycle.json": {"seats": {"lead": ran, "dev": ran}},
        "steps/a/agent/hub/messages.json": SAID,
        "steps/b/agent/lead/trajectory.json": LEAD,
        **{f"steps/b/agent/hub/{name}.json": body for name, body in logs.items()},
    }
    _write(root, files)
    [first, second] = _steps("a", "b").values()
    second["agent_result"] = {"metadata": {"team": {"seats": named or {}}}}
    return {"step_results": [first, second]}


def _both(root: Path, payload: dict[str, Any] | None) -> tuple[Any, Any, Any]:
    """The dev's figures in `trial_team_members`, the same in its stored metrics, and
    whether it has a row in step b."""
    plan = {seat: PlannedSeatSpec() for seat in ("dev", "lead")}
    members = parse_team_evidence(root, payload, planned_seats=plan).members
    [member] = [one for one in members if one.seat_name == "dev"]
    rows = _extract(root, step_records(payload), seats=("dev", "lead"))
    names = ("n_input_tokens", "n_output_tokens", "cost_usd")
    told = tuple(getattr(member, name) for name in names)
    return told, _picked(rows[("", "dev")], *names), ("b", "dev") in rows


IDLE = {"cli": "codex"}
LAUNCHED = {"launch_utc": _clock(20), "exit_utc": _clock(29), "exit": 0}
WHOLE = (400, 40, 0.75)
NONE = (None, None, None)


@pytest.mark.parametrize(
    ("life", "named", "messages", "figures"),
    [
        (IDLE, None, _talk(), WHOLE),
        (IDLE, None, _talk({"from": "lead", "to": ["qa"]}), WHOLE),
        (IDLE, None, _talk({"from": "lead", "to": ["qa", "dev"]}), NONE),
        (IDLE, None, _talk({"from": "dev", "to": ["lead"]}), NONE),
        (IDLE, None, {"messages": _talk({"from": "dev", "to": []})}, NONE),
        (IDLE, None, [{"from": "lead", "to": ["dev"]}], NONE),
        (None, IDLE, _talk(), WHOLE),
        (None, IDLE, _talk({"from": "dev", "to": ["lead"]}), NONE),
        (None, IDLE, None, WHOLE),
        (None, None, _talk(), WHOLE),
        (None, None, _talk({"from": "lead", "to": ["dev"]}), NONE),
        ({"assignment_count": 0}, None, _talk({"from": "lead", "to": ["dev"]}), WHOLE),
        ({"assignment_count": 0}, None, _talk({"from": "dev", "to": ["lead"]}), NONE),
        ({"status": "unassigned"}, None, _talk({"from": "dev", "to": []}), WHOLE),
        (LAUNCHED, None, _talk(), NONE),
        ({**IDLE, "exit": 1}, None, _talk(), NONE),
    ],
    ids=[
        "benched",
        "others wrote",
        "got a message",
        "sent one",
        "in an object",
        "unnumbered",
        "named",
        "named, sent one",
        "named, no log",
        "planned alone",
        "planned, got one",
        "no task, got one",
        "no task, sent one",
        "unassigned",
        "launched",
        "failed",
    ],
)
def test_a_seat_has_the_total_in_its_metrics_that_the_roster_gives_it(
    tmp_path: Path, life: Any, named: Any, messages: Any, figures: tuple[Any, ...]
) -> None:
    """One rule says whether a seat worked in a step. Each reader had its own, and only
    the roster's knew who had sent or got a message."""
    seats = {"lead": LAUNCHED, **({"dev": life} if life else {})}
    logs = {"lifecycle": {"seats": seats}, "usage": {"agents": {}}}
    if messages is not None:
        logs["messages"] = messages
    payload = _second_step(tmp_path, logs, {"dev": named} if named else None)
    assert _both(tmp_path, payload) == (figures, figures, figures == NONE)


@pytest.mark.parametrize("log", [b"{", {}, [[]] * 100_001])
def test_a_message_log_that_cannot_be_read_leaves_its_seats_unknown(
    tmp_path: Path, log: Any
) -> None:
    """It can name a seat that nothing else shows at work. A script calls no model
    whoever wrote to it."""
    logs = {"lifecycle": {"seats": {"dev": IDLE}}, "usage": {}, "messages": log}
    payload = _second_step(tmp_path / "dev", logs)
    assert _both(tmp_path / "dev", payload)[1:] == (NONE, True)
    logs["lifecycle"] = {"seats": {"dev": {"cli": "script"}}}
    payload = _second_step(tmp_path / "script", logs)
    assert _both(tmp_path / "script", payload)[1:] == (WHOLE, False)


@pytest.mark.parametrize("short", [0, 1])
def test_a_message_log_past_the_budget_leaves_its_seats_unknown(
    tmp_path: Path, short: int
) -> None:
    """What is not read clears no seat."""
    logs = {"lifecycle": {"seats": {"dev": IDLE}}, "usage": {}, "messages": SAID}
    payload = _second_step(tmp_path, logs)
    # Listing 9 folders and the 15 names in them, then two logs of the first step, whose
    # messages the second repeats, and three of the second.
    unread = 9 * 512 + 15 * 16 + 5 * 64 * 1024 - short
    rows = _extract(tmp_path, step_records(payload), unread=unread)
    assert rows[("", "dev")]["n_input_tokens"] == (None if short else 400)


def test_messages_of_a_step_whose_own_log_is_damaged_count_in_the_next(
    tmp_path: Path,
) -> None:
    """Nothing then says which of the next step's messages are new."""
    logs = {"lifecycle": {"seats": {"dev": IDLE}}, "usage": {}, "messages": SAID}
    payload = _second_step(tmp_path, logs)
    _write(tmp_path, {"steps/a/agent/hub/messages.json": b"{"})
    assert _both(tmp_path, payload)[1:] == (NONE, True)


def test_a_message_log_is_read_only_where_it_can_change_an_answer(
    tmp_path: Path, read: Counter[str]
) -> None:
    """Three logs of each step would pass the budget of a trial with 1,024 steps."""
    lives = {"dev": LAUNCHED, "lead": LAUNCHED}
    logs = {"lifecycle": {"seats": lives}, "usage": {}, "messages": SAID}
    payload = _second_step(tmp_path / "ran", logs)
    seats = ("dev", "lead")
    _extract(tmp_path / "ran", step_records(payload), seats=seats)
    assert read["steps/b/agent/hub/lifecycle.json"] == 1
    assert not [name for name in read if name.endswith("messages.json")]
    logs["lifecycle"] = {"seats": {**lives, "dev": IDLE}}
    payload = _second_step(tmp_path / "idle", logs)
    # A step with no log keeps none of the messages from the step after it.
    payload["step_results"].insert(1, {"step_name": "none"})
    third = {f"steps/c/agent/hub/{name}.json": body for name, body in logs.items()}
    _write(tmp_path / "idle", third)
    payload["step_results"].append({"step_name": "c"})
    rows = _extract(tmp_path / "idle", step_records(payload), seats=seats)
    assert rows[("", "dev")]["n_input_tokens"] == 400
    # No new message names the lead, whose launch alone says that it worked.
    assert ("b", "lead") in rows
    found = {name: n for name, n in read.items() if name.endswith("messages.json")}
    assert found == {f"steps/{step}/agent/hub/messages.json": 1 for step in "abc"}


@pytest.mark.parametrize(
    "left", [{"trajectory.json": b"{"}, {CODEX: _codex(100)}], ids=["trace", "session"]
)
def test_what_an_idle_seat_left_in_a_step_shows_that_it_worked(
    tmp_path: Path, left: dict[str, Any]
) -> None:
    """The hub never saw the calls of a seat that went past it, and its own files hold
    work that the total then lacks."""
    logs = {"lifecycle": {"seats": {"dev": IDLE}}, "usage": {}}
    payload = _second_step(tmp_path, logs)
    _write(tmp_path, {f"steps/b/agent/dev/{name}": body for name, body in left.items()})
    rows = _extract(tmp_path, step_records(payload))
    assert ("b", "dev") in rows
    assert rows[("", "dev")]["n_input_tokens"] is None


def test_a_step_that_the_result_lacks_comes_after_those_it_names(
    tmp_path: Path,
) -> None:
    """A run stopped in a step has no result of it. Its messages repeat the steps
    before, and none of those says that a seat worked in it."""
    logs = {"lifecycle": {"seats": {"dev": IDLE}}, "messages": SAID, "usage": {}}
    payload = _second_step(tmp_path, logs)
    payload["step_results"].pop()
    assert _both(tmp_path, payload) == (WHOLE, WHOLE, False)


def test_steps_that_no_result_names_are_taken_in_the_order_they_started(
    tmp_path: Path,
) -> None:
    """An export can lack `result.json`, and a step's messages are new only past those
    of the step before it."""
    ran, later = {**LAUNCHED, "launch_utc": _clock(0)}, _talk()
    files = {
        "steps/z/agent/dev/trajectory.json": DEV_BUILD,
        "steps/z/agent/hub/lifecycle.json": {"seats": {"dev": ran}},
        "steps/z/agent/hub/messages.json": SAID,
        "steps/b/agent/lead/trajectory.json": LEAD,
        "steps/b/agent/hub/lifecycle.json": {"seats": {"lead": LAUNCHED, "dev": IDLE}},
        "steps/b/agent/hub/messages.json": later,
    }
    _write(tmp_path, files)
    assert _both(tmp_path, None) == (WHOLE, WHOLE, False)


@pytest.mark.parametrize(
    "life",
    [{"cli": "script"}, {"status": "unassigned"}, {"startup_error": "no such model"}],
    ids=["script", "unassigned", "failed start"],
)
def test_a_step_that_a_seat_did_not_work_in_adds_no_wall_time(
    tmp_path: Path, life: dict[str, Any]
) -> None:
    """That step has no row of the seat, which would show where the time came from."""
    logs = {"lifecycle": {"seats": {"dev": {**LAUNCHED, **life}}}, "usage": {}}
    payload = _second_step(tmp_path, logs)
    rows = _extract(tmp_path, step_records(payload))
    assert ("b", "dev") not in rows
    assert rows[("a", "dev")]["wall_seconds"] == rows[("", "dev")]["wall_seconds"] == 9


@pytest.mark.parametrize("life", [{}, {"dev": IDLE}], ids=["no record", "idle"])
def test_a_logged_call_shows_that_a_seat_worked_whatever_the_other_logs_say(
    tmp_path: Path, life: dict[str, Any]
) -> None:
    """Its price would else be in the seat's total with no step to show for it, or in
    none. A refused call is no work."""
    call = _hub_call("dev", LISTED, _tokens(500, 7))
    for status, worked in ((200, True), (429, False)):
        logs = {"lifecycle": {"seats": life}, "usage": {"agents": {}}}
        logs["model_calls"] = [{**call, "status": status}]
        payload = _second_step(tmp_path / str(status), logs)
        rows = _extract(tmp_path / str(status), step_records(payload))
        assert (("b", "dev") in rows) == worked
        whole = _picked(rows[("", "dev")], "n_input_tokens", "total_calls")
        assert whole == ((None, 3) if worked else (400, 2))


def test_one_log_of_a_hub_is_held_at_a_time(tmp_path: Path) -> None:
    """Two logs of 63 MB took 783 MB beside each other, and one alone 543
    (2026-12-30)."""
    small: dict[str, Any] = {"lifecycle": {"seats": {}}, "usage": {"agents": {}}}
    large = {"dev": {**IDLE, "note": "x" * 4_000_000}}
    logs = {"lifecycle": {"seats": large}, "usage": {"agents": large}}
    peaks = {}
    for name in ("lifecycle", "usage", "both"):
        held = logs if name == "both" else {**small, name: logs[name]}
        files = {f"agent/hub/{log}.json": body for log, body in held.items()}
        _write(tmp_path / name, files)
        tracemalloc.start()
        _extract(tmp_path / name)
        peaks[name] = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
    assert peaks["both"] < 1.1 * max(peaks["lifecycle"], peaks["usage"])


def test_a_seat_without_a_trace_has_its_hubs_tokens_and_wall_time_over_its_steps(
    tmp_path: Path,
) -> None:
    """The hub counted a step whose trace is gone; its times come from each launch."""
    tokens = {**_tokens(500, 30, 90), "cache_write": 7, "cache_write_1h": 2}
    entry = {"requests": 3, "unpriced": 0, "usd": 0.2, "tokens": tokens}
    logs = {
        "lifecycle": {"seats": {"dev": LAUNCHED}},
        "usage": {"agents": {"dev": entry}},
    }
    payload = _second_step(tmp_path, logs)
    whole = (999, 70, pytest.approx(0.95))
    assert _both(tmp_path, payload) == (whole, whole, True)
    rows = _extract(tmp_path, step_records(payload))
    shown = ("n_cache_tokens", "n_cache_write_tokens", "wall_seconds", *COST)
    counted = (90, 9, 9, 0.2, None, 3, 3)
    assert _picked(rows[("b", "dev")], *shown) == counted
    assert rows[("", "dev")]["wall_seconds"] == 18
    # The other step's trace says nothing of what it wrote to a cache.
    assert rows[("", "dev")]["n_cache_write_tokens"] is None


@pytest.mark.parametrize(
    ("rows", "expected"),
    [(3, (None, pytest.approx(0.00254), 2, 2)), (2, (None, None, 1, 2))],
    ids=["one refused", "one refused, one missing"],
)
@pytest.mark.parametrize("traced", [True, False])
def test_a_refused_call_hides_no_price_and_a_missing_one_does(
    tmp_path: Path, traced: bool, rows: int, expected: tuple[Any, ...]
) -> None:
    """The hub counted three requests. One with status 429 bills nothing, and one that
    the log lacks is not known to be free."""
    calls = [
        _hub_call("dev", LISTED, "", status=429),
        *[_hub_call("dev", LISTED, _tokens(500, 7, 200))] * 2,
    ][:rows]
    trace = _trace("claude-code", LISTED, _turn(0, metrics=_usage(700, 7, 200)))
    seat = _one_seat("dev", trace) if traced else {}
    usage = _hub_usage(requests=3, unpriced=3, usd=0)
    _write(tmp_path, {**seat, **usage, "agent/hub/model_calls.json": calls})
    assert _picked(_extract(tmp_path)[("", "dev")], *COST) == expected


@pytest.mark.parametrize(
    ("files", "named", "whole"),
    [
        ({"lifecycle": {"seats": {"dev": {"status": "unassigned"}}}}, {}, True),
        ({"usage": {"agents": {"dev": {"requests": 3}}}}, {}, False),
        ({"usage": {"agents": {"dev": {"requests": 0}}}}, {}, True),
        ({"model_calls": []}, {}, False),
        ({"model_calls": b"{"}, {}, False),
        ({}, {"dev": {"exit": 1}}, False),
        ({}, {"lead": {"exit": 0}}, True),
        ({}, {}, True),
    ],
    ids=[
        "life",
        "usage",
        "no request",
        "calls",
        "damaged",
        "named",
        "another named",
        "nothing",
    ],
)
def test_a_seat_that_a_steps_hub_or_result_may_hold_has_no_whole_total(
    tmp_path: Path, files: dict[str, Any], named: dict[str, Any], whole: bool
) -> None:
    """The other step's figures would pass for all of its work. One that the hub calls
    idle did none there."""
    hub = {f"steps/b/agent/hub/{name}.json": body for name, body in files.items()}
    _write(tmp_path, {"steps/a/agent/dev/trajectory.json": DEV_BUILD, **hub})
    steps = _steps("a", "b")
    steps["b"]["agent_result"] = {"metadata": {"team": {"seats": named}}}
    rows = _extract(tmp_path, steps)
    assert _picked(rows[("", "dev")], "status", "turns", "cost_usd") == (
        ("available", 2, 0.75) if whole else ("unavailable", None, None)
    )
    assert (("b", "dev") in rows) != whole
    # The step's own total has the same gap.
    assert rows[("a", "")]["turns"] == 2


def test_a_logged_call_is_priced_by_its_vendor_and_a_refused_one_is_free(
    tmp_path: Path,
) -> None:
    """The hub names the protocol: a DeepSeek call sent as `openai` pays DeepSeek's
    price. A listing names no model, and another seat's call is its own."""
    trace = _trace("claude-code", LISTED, _turn(0, metrics=_usage(700, 7, 200)))
    calls = [
        *[_hub_call("dev", LISTED, _tokens(500, 7, 200))] * 3,
        _hub_call("dev", LISTED, "", status=429),
        _hub_call("dev", "", "", 0, path="v1/models"),
        _hub_call("(unknown)", LISTED, _tokens(9, 9)),
    ]
    log = {"agent/hub/model_calls.json": calls}
    _write(tmp_path, {**_one_seat("dev", trace), **log})
    # 500 x $2 + 200 x $1 + 7 x $10, each per million, three times.
    row = _extract(tmp_path)[("", "dev")]
    assert _picked(row, *COST) == (None, pytest.approx(3 * 0.00127), 3, 3)
    assert row["cost_source"] == "openrouter"

    # No list here has a rate for a cache write, so a call that wrote has no price.
    wrote = _hub_call("dev", LISTED, {**_tokens(500, 7), "cache_write_1h": 9})
    own = {**_one_seat("dev", trace), "agent/hub/model_calls.json": [wrote]}
    _write(tmp_path / "wrote", own)
    row = _extract(tmp_path / "wrote")[("", "dev")]
    assert _picked(row, *COST) == (None, None, 0, 1)

    # Its totals count two more calls that the log lacks, so no amount is whole.
    _write(tmp_path, _hub_usage(requests=7, unpriced=7, usd=0))
    row = _extract(tmp_path)[("", "dev")]
    assert _picked(row, *COST) == (None, None, 3, 5)


def test_a_recorded_cost_wins_over_the_log_and_a_refused_call_is_no_call(
    tmp_path: Path, read: Counter[str]
) -> None:
    """The trace's own amount is what `trial_team_members` stores. A seat whose every
    call was refused is known to have paid for none."""
    calls = [
        _hub_call("dev", "gpt-6-luna", _tokens(100, 10), 9.0),
        _hub_call("qa", LISTED, "", status=429),
    ]
    log = {"agent/hub/model_calls.json": calls}
    _write(tmp_path, {**_one_seat("dev", DEV_BUILD), **log})
    _extract(tmp_path)
    # Pricing its calls would spend the budget on an amount that is known.
    assert "agent/hub/model_calls.json" not in read
    rows = _extract(tmp_path, seats=("dev", "qa", "idle"))
    assert read["agent/hub/model_calls.json"] == 1
    assert _picked(rows[("", "dev")], *COST) == (0.75, None, 2, 2)
    assert _picked(rows[("", "qa")], *COST) == (None, None, 0, 0)
    assert _picked(rows[("", "idle")], *COST) == (None, None, None, None)


@pytest.mark.parametrize(
    "log", [b"{", b"[{}", b'[{"agent": "dev"}] x', b"[1]", b"\xff"]
)
def test_a_call_log_that_is_not_whole_leaves_the_trace_its_price(
    tmp_path: Path, log: bytes
) -> None:
    """A part of the calls would pass for all of them."""
    trace = _trace("claude-code", LISTED, _turn(0, metrics=_usage(700, 7, 200)))
    _write(tmp_path, {**_one_seat("dev", trace), "agent/hub/model_calls.json": log})
    row = _extract(tmp_path)[("", "dev")]
    assert _picked(row, *COST) == (None, pytest.approx(0.00127), 1, 1)


@pytest.mark.parametrize(
    ("turn", "expected"),
    [
        ({"metrics": _usage(700, 7)}, (None, None, 1, 2)),
        ({"metrics": _usage(700, 7), "llm_call_count": 4}, (None, None, 1, 5)),
        # As Claude Code's converter writes a refused request, which used no tokens.
        ({"model_name": "<synthetic>", "llm_call_count": 1}, (0.1, None, 1, 1)),
    ],
    ids=["one call", "four calls", "an API error"],
)
def test_a_call_that_only_the_trace_recorded_leaves_the_hubs_sum_partial(
    tmp_path: Path, turn: dict[str, Any], expected: tuple[Any, ...]
) -> None:
    """The hub's log can miss a call that the seat's own trace counted tokens for."""
    logged = _turn(0, metrics=_usage(700, 7))
    trace = _trace("claude-code", LISTED, logged, _turn(9, **turn))
    calls = [_hub_call("dev", LISTED, _tokens(700, 7), 0.1)]
    log = {"agent/hub/model_calls.json": calls}
    _write(tmp_path, {**_one_seat("dev", trace), **log})
    assert _picked(_extract(tmp_path)[("", "dev")], *COST) == expected


@pytest.mark.parametrize("indent", [None, 4])
def test_a_call_log_is_read_whole_through_a_small_window(
    monkeypatch: pytest.MonkeyPatch, indent: int | None
) -> None:
    """Calls, spaces and letters of several bytes cross the edge of what is held, and a
    call longer than that is refused."""
    monkeypatch.setattr(team_hub, "ROW_CHARS", 128)
    rows = [{"n": n, "text": "é漢😀"[: n % 4], "in": {"list": [n]}} for n in range(200)]
    body = json.dumps(rows, ensure_ascii=False, indent=indent).encode()
    assert list(team_hub.logged_calls(b" \n" * 90 + body + b" " * 90)) == rows
    assert list(team_hub.logged_calls(b"[ ]")) == []
    for damaged in (body[:-1], body + b"]", body.replace(b"},", b"}", 1), b""):
        with pytest.raises(ValueError):
            list(team_hub.logged_calls(damaged))
    with pytest.raises(ValueError):
        list(team_hub.logged_calls(json.dumps([{"text": "x" * 300}]).encode()))


def test_a_hubs_long_text_is_let_go() -> None:
    """63 MB in one string of a log kept 126 MB (2026-12-29)."""
    text = "x" * 100_000
    life = {"launch_utc": _clock(0), "exit_utc": _clock(9), "error": text, text: text}
    entry = {"requests": 1, "usd": 0.1, "note": text}
    usage = {"agents": {"dev": entry, text: entry}}
    counted, written = team_hub.hub_usage(usage, {"dev"})
    assert set(counted) == {"dev"}
    lives = {"seats": {"dev": life, text: life}}
    records = StepRecords(lives, counted, None, {}, MessageLog())
    found = team_hub.hub_seats(records, written, {"dev"}, told=True)
    assert set(found) == {"dev"}
    assert (found["dev"].wall_seconds, found["dev"].usage.requests) == (9, 1)
    assert len(pickle.dumps(found)) < 1_000


def test_a_seat_launched_twice_in_one_step_shows_what_both_launches_left(
    tmp_path: Path,
) -> None:
    """Harbor seals a CLI's last session alone. First tokens and logged calls are
    of both; turns and tokens are the trace's, as in `trial_team_members`."""
    second = _trace("grok-build", LISTED, _turn(60, metrics=_usage(20, 2)))
    first = GROK.replace("sessions/", "sessions/first-", 1)
    _write(
        tmp_path,
        {
            **_one_seat("dev", second),
            f"agent/dev/{GROK}": _grok(500),
            f"agent/dev/{first}": _grok(100, 100, 100),
            "agent/hub/model_calls.json": [
                _hub_call("dev", LISTED, _tokens(100, 10)),
                _hub_call("dev", LISTED, _tokens(20, 2)),
            ],
            **_hub_usage(requests=2, unpriced=2, usd=0, tokens=_tokens(120, 12)),
        },
    )
    row = _extract(tmp_path)[("", "dev")]
    times = _picked(row, *actor_metrics.TTFT_COLUMNS)
    assert times == (100, pytest.approx(380), "session")
    assert _picked(row, "turns", "n_input_tokens", "n_output_tokens") == (1, 20, 2)
    # 120 x $2 + 12 x $10, each per million.
    assert _picked(row, *COST) == (None, pytest.approx(0.00036), 2, 2)
