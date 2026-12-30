"""What a team's hub logged of its seats, in a step or over the trial (STA-1839-C)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from actor_metrics_support import (
    COST,
    DEV_BUILD,
    DEV_CHECK,
    LISTED,
    SavedRun,
    _extract,
    _hub_call,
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
from test_session_ttft import CODEX, GROK, _codex, _grok

from ge_api.services import (
    actor_metrics,
    team_hub,
)


async def test_seat_files_beside_a_steps_folder_keep_their_hub_and_session(
    prepare: Callable[..., Any], tmp_path: Path
) -> None:
    """The trial's own `agent/` is read by name, also beside a step's folder."""
    _write(
        tmp_path / "trial",
        {
            "agent/dev/trajectory.json": DEV_CHECK,
            f"agent/dev/{CODEX}": _codex(500, model=LISTED),
            "agent/hub/model_calls.json": [
                _hub_call("dev", LISTED, _tokens(9, 9), 0.2)
            ],
            "steps/build/verifier/reward.txt": b"1",
        },
    )
    run = SavedRun({"step_results": [{"step_name": "build"}]}, seats=("dev",))
    await prepare(run)
    row = run.actor_rows[("", "dev")]
    assert _picked(row, *COST) == (0.2, None, 1, 1)
    assert _picked(row, "ttft_p50_ms", "ttft_source") == (500, "session")


@pytest.mark.parametrize(
    ("files", "named", "whole"),
    [
        ({"lifecycle": {"seats": {"dev": {"status": "unassigned"}}}}, {}, False),
        ({"usage": {"agents": {"dev": {"requests": 3}}}}, {}, False),
        ({"model_calls": []}, {}, False),
        ({"model_calls": b"{"}, {}, False),
        ({}, {"dev": {"exit": 1}}, False),
        ({}, {"lead": {"exit": 0}}, True),
        ({}, {}, True),
    ],
    ids=["life", "usage", "calls", "damaged", "named", "another named", "nothing"],
)
def test_a_seat_that_a_steps_hub_or_result_may_hold_has_no_whole_total(
    tmp_path: Path, files: dict[str, Any], named: dict[str, Any], whole: bool
) -> None:
    """Whether it was idle or failed there is in logs that are not read yet, and the
    other step's figures would pass for all of its work."""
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


def test_a_recorded_cost_wins_over_the_log_and_a_refused_call_is_no_call(
    tmp_path: Path,
) -> None:
    """The trace's own amount is what `trial_team_members` stores. A seat whose every
    call was refused is known to have paid for none."""
    calls = [
        _hub_call("dev", "gpt-6-luna", _tokens(100, 10), 9.0),
        _hub_call("qa", LISTED, "", status=429),
    ]
    log = {"agent/hub/model_calls.json": calls}
    _write(tmp_path, {**_one_seat("dev", DEV_BUILD), **log})
    rows = _extract(tmp_path, seats=("dev", "qa", "idle"))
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
        },
    )
    row = _extract(tmp_path)[("", "dev")]
    times = _picked(row, *actor_metrics.TTFT_COLUMNS)
    assert times == (100, pytest.approx(380), "session")
    assert _picked(row, "turns", "n_input_tokens", "n_output_tokens") == (1, 20, 2)
    # 120 x $2 + 12 x $10, each per million.
    assert _picked(row, *COST) == (None, pytest.approx(0.00036), 2, 2)
