"""One trial's stored facts become per-metric values; trace documents come from
`compact_trajectory`, the writer of `trial_metric_projections.document`."""

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ge_api.services.analyze_stats import tool_names
from ge_api.services.metric_registry import (
    STORED_METRICS,
    RewardInput,
    TrialMetricInput,
    extract_metrics,
    metric_row,
)
from ge_api.services.trace_metrics import (
    FINAL_TOKEN_EXTRAS,
    STEP_TOKEN_EXTRAS,
    compact_trajectory,
)
from ge_api.services.trace_tool_metrics import TOOL_CLASSES, tool_class
from ge_core.harbor.import_environment import local_litellm_model_cost_map

# Pre-load Harbor's LiteLLM module at collection so the one-time import is not
# charged to the antigravity conversion test's phase.
with local_litellm_model_cost_map():
    import harbor.llms.litellm_config as _harbor_litellm_config  # noqa: F401


def _trace(agent: str, *calls: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    """The projection `compact_trajectory` writes for one ATIF step per call."""
    steps = [
        {
            "step_id": i + 1,
            "source": "agent",
            "llm_call_count": 1,
            "tool_calls": [
                {"tool_call_id": f"c{i}", "function_name": name, "arguments": args}
            ],
            "metrics": {"prompt_tokens": 10, "completion_tokens": 2},
        }
        for i, (name, args) in enumerate(calls)
    ]
    return compact_trajectory(
        {"schema_version": "ATIF-v1.6", "agent": {"name": agent}, "steps": steps}
    )


def _values(**fields: Any) -> dict[str, tuple[float, bool]]:
    """Extract every stored metric of one trial built from `fields`."""
    return {
        key: (m.value, m.complete)
        for key, m in extract_metrics(TrialMetricInput(**fields)).items()
    }


def test_registry_rows_are_unique_and_fully_described():
    """Every row carries what the page renders: label, unit, direction, method."""
    keys = [row.key for row in STORED_METRICS]
    assert len(keys) == len(set(keys))
    for row in STORED_METRICS:
        assert row.label and row.unit and row.method
        assert row.direction in {"higher", "lower", "neutral"}
        assert row.group in {
            "Quality",
            "Reliability",
            "Efficiency and cost",
            "Behaviour",
        }
        # A trial's own grade carries its Quality values, never its run's.
        assert row.graded or row.group != "Quality"
        assert row.needs == "stored"
        assert row.task_aggregate == "mean"
        assert row.config_aggregate in {"mean", "median"}
        assert metric_row(row.key) is row


def test_claude_code_counts_give_read_edit_ratio_and_class_shares():
    """Read 6, Grep 2, Edit 2, Bash 3: (read + search) / edit is 4.0."""
    calls = (
        [("Read", {"file_path": f"f{i}.py"}) for i in range(6)]
        + [("Grep", {"pattern": "x"})] * 2
        + [("Edit", {"file_path": "a.py"})] * 2
        + [("Bash", {"command": "pytest -q"})] * 3
    )
    values = _values(agent_name="claude-code", trace=_trace("claude-code", *calls))
    assert values["read_edit_ratio"] == (4.0, True)
    shares = {k: values[f"share_{k}"][0] for k in ("read", "search", "edit", "run")}
    assert shares == pytest.approx(
        {"read": 6 / 13, "search": 2 / 13, "edit": 2 / 13, "run": 3 / 13}
    )
    assert values["share_other"] == (0.0, True)
    assert values["commands"] == (3.0, True)
    assert values["tool_calls"] == (13.0, True)
    assert values["turns"] == (13.0, True)
    assert values["llm_calls"] == (13.0, True)


def test_codex_exec_and_apply_patch_map_through_their_own_rows():
    """Codex shell and patch tools are run and edit, not claude-code's names."""
    calls = [
        ("exec_command", {"cmd": "rg foo"}),
        ("exec_command", {"cmd": "pytest"}),
        ("apply_patch", {"input": "*** Begin Patch"}),
    ]
    values = _values(agent_name="codex", trace=_trace("codex", *calls))
    # `rg` through the shell is a search (COMMAND_CLASSES); `pytest` stays a run.
    assert values["share_run"][0] == pytest.approx(1 / 3)
    assert values["share_search"][0] == pytest.approx(1 / 3)
    assert values["share_edit"][0] == pytest.approx(1 / 3)
    assert values["share_other"] == (0.0, True)
    # The same names under claude-code are unknown there, so they count as other.
    other = _values(agent_name="claude-code", trace=_trace("claude-code", *calls))
    assert other["share_other"] == (1.0, True)


def test_shell_reads_and_searches_count_by_program_for_every_harness():
    """Codex reads through its shell: `cat` is a read and `rg` a search, not a run."""
    calls = [
        ("exec_command", {"cmd": "cat a.py"}),
        ("exec_command", {"cmd": "rg foo"}),
        ("exec_command", {"cmd": "pytest -q"}),
        ("apply_patch", {"input": "*** Begin Patch"}),
    ]
    values = _values(agent_name="codex", trace=_trace("codex", *calls))
    shares = {k: values[f"share_{k}"][0] for k in ("read", "search", "edit", "run")}
    assert shares == pytest.approx(
        {"read": 0.25, "search": 0.25, "edit": 0.25, "run": 0.25}
    )
    assert values["read_edit_ratio"] == (2.0, True)


def test_environment_setup_reads_the_trial_start_where_no_phase_is_recorded():
    """2,604 recent trials carry `environment_setup: null` with a trial start and an
    agent setup start (2026-11-04); the gap is their environment setup."""
    agent_setup = {
        "started_at": "2026-10-29T02:20:15.945239Z",
        "finished_at": "2026-10-29T02:20:38.479569Z",
    }
    payload = {
        "started_at": "2026-10-29T02:19:46.507431Z",
        "environment_setup": None,
        "agent_setup": agent_setup,
    }
    values = _values(harbor_payload=payload)
    assert values["setup_seconds"] == (pytest.approx(29.438, abs=1e-3), True)
    recorded = {
        "started_at": "2026-10-29T02:19:47Z",
        "finished_at": "2026-10-29T02:20:07Z",
    }
    values = _values(harbor_payload=payload | {"environment_setup": recorded})
    assert values["setup_seconds"] == (20.0, True)
    assert "setup_seconds" not in _values(harbor_payload={"environment_setup": None})


@pytest.mark.parametrize(
    ("harness", "name", "expected"),
    [
        # Names and agents from production trial_metric_projections, 2026-10-20.
        ("antigravity-cli", "view_file", "read"),
        ("antigravity-cli", "grep_search", "search"),
        ("antigravity-cli", "replace_file_content", "edit"),
        ("antigravity-cli", "run_command", "run"),
        # The 2026 agy file tools and grok-build's tool router, 2026-11-04.
        ("antigravity-cli", "read_file", "read"),
        ("antigravity-cli", "write_file", "edit"),
        ("antigravity-cli", "edit_file", "edit"),
        ("antigravity-cli", "call_mcp_tool", "other"),
        ("grok-build", "get_command_or_subagent_output", "run"),
        ("claude-code", "bash", "run"),
        ("goose", "shell", "run"),
        ("goose", "edit", "edit"),
        ("grok-build", "read_file", "read"),
        ("grok-build", "search_replace", "edit"),
        ("grok-build", "run_terminal_command", "run"),
        ("opencode", "apply_patch", "edit"),
        ("opencode-v2", "shell", "run"),
        ("opencode-v2", "read", "read"),
        ("kiro-cli", "fs_write", "edit"),
        ("kiro-cli", "run_command", "run"),
        ("terminus-2", "bash_command", "run"),
        ("trae-agent", "str_replace_based_edit_tool", "edit"),
    ],
)
def test_every_agent_seen_in_production_has_tool_class_rows(harness, name, expected):
    """Each agent with stored traces classifies its own tool names."""
    assert tool_class(harness, name) == expected


def test_a_harness_without_tool_class_rows_stores_no_class_shares():
    """With no rows for its tools, shares would all read "other": none are stored."""
    values = _values(
        agent_name="new-agent",
        trace=_trace("new-agent", ("bash", {"command": "cat a.py"}), ("edit", {})),
    )
    assert values["tool_calls"] == (2.0, True)
    assert not {k for k in values if k.startswith("share_") or k == "read_edit_ratio"}


def test_unknown_tool_counts_as_other_and_is_not_a_table_row():
    """A name without a row is `other`, and the table can say it is unknown."""
    assert tool_class("claude-code", "Read") == "read"
    assert tool_class("claude-code", "BrandNewTool") == "other"
    assert ("claude-code", "BrandNewTool") not in TOOL_CLASSES
    values = _values(
        agent_name="claude-code",
        trace=_trace("claude-code", ("BrandNewTool", {}), ("Edit", {})),
    )
    assert values["share_other"] == (0.5, True)
    assert "read_edit_ratio" in values  # edit is 1, read+search is 0


def test_no_edit_leaves_the_ratio_unstored():
    """A trial that never edited has no read:edit, not infinity."""
    values = _values(
        agent_name="claude-code", trace=_trace("claude-code", ("Read", {}))
    )
    assert "read_edit_ratio" not in values and values["share_read"] == (1.0, True)


def test_a_trial_without_a_trace_stores_no_trace_metrics():
    """No projection means no turns, tool calls or shares at all."""
    values = _values(agent_name="claude-code", n_input_tokens=5)
    # Uncached input needs the cached count too: an unreported cache is not zero.
    assert values == {"input_tokens": (5.0, True)}


def test_partial_trace_stores_no_counts_beyond_what_the_writer_kept():
    """`compact_trajectory` keeps only unavailable counts when coverage is short."""
    trace = compact_trajectory(
        {
            "schema_version": "ATIF-v1.6",
            "agent": {"name": "codex"},
            "extra": {
                "_ge_retained_metrics": {
                    "total_trajectories": 2,
                    "observed_trajectories": 1,
                }
            },
            "steps": [
                {"step_id": 1, "source": "agent", "tool_calls": [], "llm_call_count": 1}
            ],
        }
    )
    values = _values(agent_name="codex", trace=trace)
    assert "turns" not in values and "share_run" not in values
    assert "commands" not in values and "llm_calls" not in values


def test_tokens_cost_time_and_cache_rate_come_from_the_trial():
    """Tokens and cost are the trial's own; cached over input is the cache rate."""
    values = _values(
        n_input_tokens=1000,
        n_cache_tokens=250,
        n_output_tokens=40,
        cost_usd=0.5,
        runtime_seconds=90.0,
    )
    assert values == {
        "input_tokens": (1000.0, True),
        "uncached_input_tokens": (750.0, True),
        "cached_tokens": (250.0, True),
        "output_tokens": (40.0, True),
        "cost_usd": (0.5, True),
        "wall_seconds": (90.0, True),
        "cache_hit_rate": (0.25, True),
    }


def test_measured_zero_is_stored_and_missing_is_not():
    """Zero cached tokens is a measurement; a null one is not recorded."""
    zero = _values(n_input_tokens=100, n_cache_tokens=0)
    assert zero["cached_tokens"] == (0.0, True) and zero["cache_hit_rate"] == (
        0.0,
        True,
    )
    missing = _values(n_input_tokens=100)
    assert "cached_tokens" not in missing and "cache_hit_rate" not in missing
    assert "cache_hit_rate" not in _values(n_input_tokens=0, n_cache_tokens=0)


def _payload(**fields: Any) -> dict[str, Any]:
    """Harbor result.json timings and gateway usage as ingest stores them."""
    return fields


def _phase(start: str, finish: str) -> dict[str, str]:
    """One Harbor `TimingInfo`."""
    return {"started_at": start, "finished_at": finish}


def test_phase_times_come_from_the_payload():
    """Agent, setup, agent setup and verifier seconds are read from timings."""
    payload = _payload(
        agent_execution=_phase(
            "2026-10-20T10:00:00+00:00", "2026-10-20T10:01:30+00:00"
        ),
        environment_setup=_phase(
            "2026-10-20T09:59:00+00:00", "2026-10-20T09:59:45+00:00"
        ),
        agent_setup=_phase("2026-10-20T09:59:45+00:00", "2026-10-20T10:00:00+00:00"),
        verifier=_phase("2026-10-20T10:01:30+00:00", "2026-10-20T10:01:40+00:00"),
    )
    values = _values(harbor_payload=payload)
    assert values == {
        "agent_execution_seconds": (90.0, True),
        "setup_seconds": (45.0, True),
        "agent_setup_seconds": (15.0, True),
        "verifier_seconds": (10.0, True),
    }


def test_step_phases_sum_and_a_short_step_makes_agent_time_incomplete():
    """Without a whole-run timing, agent time sums the steps that recorded one."""
    payload = _payload(
        step_results=[
            {"agent_execution": _phase("2026-10-20T10:00:00Z", "2026-10-20T10:00:30Z")},
            {"agent_execution": None},
        ]
    )
    values = _values(harbor_payload=payload)
    assert values["agent_execution_seconds"] == (30.0, False)
    # A verifier sum over only some steps is not the trial's verifier time.
    assert "verifier_seconds" not in values


def test_a_step_that_started_no_agent_leaves_agent_time_complete():
    """A step Harbor skipped has no agent phase to miss."""
    payload = _payload(
        step_results=[
            {"agent_execution": _phase("2026-10-20T10:00:00Z", "2026-10-20T10:00:30Z")},
            {"agent_execution": None, "agent_skipped": True},
        ]
    )
    assert _values(harbor_payload=payload)["agent_execution_seconds"] == (30.0, True)


def test_unordered_or_malformed_timings_stay_unrecorded():
    """A finish before its start, or a non-timing value, records nothing."""
    payload = _payload(
        agent_execution=_phase("2026-10-20T10:01:00Z", "2026-10-20T10:00:00Z"),
        verifier="not a timing",
    )
    assert _values(harbor_payload=payload) == {}
    assert _values(harbor_payload=["not", "an", "object"]) == {}


def test_output_tokens_per_second_divide_output_by_agent_time():
    """Output speed is output tokens over agent time, incomplete with agent time."""
    whole = _payload(
        agent_execution=_phase("2026-10-20T10:00:00+00:00", "2026-10-20T10:01:30+00:00")
    )
    values = _values(n_output_tokens=4500, harbor_payload=whole)
    assert values["output_tokens_per_second"] == (50.0, True)
    short = _payload(
        step_results=[
            {"agent_execution": _phase("2026-10-20T10:00:00Z", "2026-10-20T10:00:30Z")},
            {"agent_execution": None},
        ]
    )
    assert _values(n_output_tokens=300, harbor_payload=short)[
        "output_tokens_per_second"
    ] == (10.0, False)
    assert "output_tokens_per_second" not in _values(harbor_payload=whole)
    instant = _payload(
        agent_execution=_phase("2026-10-20T10:00:00+00:00", "2026-10-20T10:00:00+00:00")
    )
    assert "output_tokens_per_second" not in _values(
        n_output_tokens=10, harbor_payload=instant
    )


def test_gateway_counts_need_a_single_trial_job_when_job_scoped():
    """Job-scoped usage is copied into every trial, so it is a trial's own only
    when the job ran one trial."""
    usage = {
        "_ge_gateway_usage": {"scope": "job", "requests": 17, "failed_requests": 3}
    }
    shared = _values(harbor_payload=usage, job_trial_count=2)
    assert "gateway_requests" not in shared
    alone = _values(harbor_payload=usage, job_trial_count=1)
    assert alone == {
        "gateway_requests": (17.0, True),
        "gateway_failed_requests": (3.0, True),
    }
    trial_scope = {"_ge_gateway_usage": {"scope": "trial", "requests": 4}}
    scoped = _values(harbor_payload=trial_scope, job_trial_count=5)
    assert scoped == {"gateway_requests": (4.0, True)}


def test_projected_ttft_rows_are_complete():
    """The registry keeps SQL's p50 and p90 in their own complete metric rows."""
    assert _values(ttft_ms=(300.0, 760.0)) == {
        "ttft_p50_ms": (300.0, True),
        "ttft_p90_ms": (760.0, True),
    }


def test_ttft_accepts_equal_percentiles_and_omits_unmeasured_trials():
    """A single sample gives equal percentiles. An absent aggregate gives no rows."""
    assert _values(ttft_ms=(554.0, 554.0)) == {
        "ttft_p50_ms": (554.0, True),
        "ttft_p90_ms": (554.0, True),
    }
    assert _values(ttft_ms=None) == {}


def _session_trace(p50: float, p90: float) -> dict[str, object]:
    """A projection whose session timed two of the trial's three calls."""
    timed = {"source": "the CLI's saved session", "covered": 2, "eligible": 3}
    return {
        "metrics": {
            "ttft_p50_ms": {"value": p50, **timed},
            "ttft_p90_ms": {"value": p90, **timed},
        }
    }


def test_ttft_from_a_partly_timed_session_is_complete_and_keeps_a_zero():
    """A board drops an incomplete value, and a call can start at once."""
    assert _values(trace=_session_trace(0, 640.0)) == {
        "ttft_p50_ms": (0.0, True),
        "ttft_p90_ms": (640.0, True),
    }


def test_the_gateways_ttft_wins_over_the_sessions():
    """Both percentiles come from one source, the gateway when it timed the trial."""
    assert _values(ttft_ms=(300.0, 760.0), trace=_session_trace(1, 2)) == {
        "ttft_p50_ms": (300.0, True),
        "ttft_p90_ms": (760.0, True),
    }


def _recall_rewards(recall: float, findings: float) -> tuple[RewardInput, ...]:
    """The scored `recall` and `findings` reward dimensions of a code review."""
    return (
        RewardInput("recall", recall, "scored"),
        RewardInput("findings", findings, "scored"),
    )


def test_no_measure_is_derived_from_a_named_grader_dimension():
    """A code review's `recall` and `findings` stay the grader's own, with no
    precision, F1 or bug counts computed from them by name."""
    values = _values(rewards=_recall_rewards(0.5, 5))
    assert values["reward:recall"] == (0.5, True)
    assert values["reward:findings"] == (5.0, True)
    named = {
        "weighted_recall",
        "key_recall",
        "key_precision",
        "key_f1",
        "weighted_key_f1",
        "known_bugs",
        "matched_bugs",
        "submitted_findings",
    }
    assert not named & set(values)
    assert not named & {row.key for row in STORED_METRICS}


def test_every_scored_reward_dimension_is_a_metric():
    """Each recorded scored dimension is stored under `reward:<dimension>`."""
    rewards = (
        RewardInput("reward", 0.5, "scored"),
        RewardInput("style", 0.9, "scored"),
        RewardInput("broken", None, "errored"),
    )
    values = _values(rewards=rewards)
    assert values == {"reward:reward": (0.5, True), "reward:style": (0.9, True)}
    row = metric_row("reward:style")
    assert row is not None and row.label == "style" and row.group == "Quality"
    assert metric_row("reward:") is None and metric_row("nonsense") is None


@pytest.mark.parametrize(
    ("agent", "name", "args"),
    [
        # Argument shapes read from production trajectories, 2026-10-20.
        ("grok-build", "run_terminal_command", {"command": "cat a.py"}),
        ("antigravity-cli", "run_command", {"CommandLine": "cat a.py", "Cwd": "/app"}),
        ("kiro-cli", "run_command", {"command": "cat a.py"}),
    ],
)
def test_shell_calls_count_programs_using_harness_fields(agent, name, args):
    """Their shell tools record the program, so `cat` is a command and a read."""
    values = _values(agent_name=agent, trace=_trace(agent, (name, args)))
    assert values["commands"] == (1.0, True)
    assert values["share_read"] == (1.0, True)


def test_every_classed_agent_has_a_shell_tool_the_extractor_reads():
    """An agent with tool rows but no SHELL_TOOLS entry would store zero commands."""
    from ge_api.services.trace_tool_metrics import _TOOL_CLASS_ROWS, SHELL_TOOLS

    missing = [
        agent
        for agent, classes in _TOOL_CLASS_ROWS.items()
        if not set(classes.get("run", ())) & set(SHELL_TOOLS)
    ]
    assert missing == []


def test_terminus_keystrokes_count_their_program():
    """Terminus sends `keystrokes`, as terminus_2.py writes its bash_command calls."""
    trace = _trace(
        "terminus-2", ("bash_command", {"keystrokes": "cat a.py\n", "duration": 0.1})
    )
    values = _values(agent_name="terminus-2", trace=trace)
    assert values["commands"] == (1.0, True)
    assert values["share_read"] == (1.0, True)


def test_a_blank_reward_dimension_stores_no_metric():
    """`reward:` has no registry row, so a blank dimension is not stored."""
    values = _values(rewards=[RewardInput("", 1.0, "scored")])
    assert not [k for k in values if k.startswith("reward:")]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("cat > report.txt << 'EOF'\nhello\nEOF", "run"),
        ("cat a.py | tee b.py", "run"),
        ("rg foo > hits.txt", "run"),
        ("cat a.py 2>/dev/null | head -5", "read"),
        ("cd src && rg foo", "search"),
        ("cat a.py | python3 x.py", "run"),
    ],
)
def test_a_shell_call_moves_to_read_or_search_only_when_wholly_read_only(
    command, expected
):
    """A heredoc write through `cat` or a redirect into a file stays a run."""
    trace = _trace("claude-code", ("Bash", {"command": command}))
    values = _values(agent_name="claude-code", trace=trace)
    assert values[f"share_{expected}"] == (1.0, True)


def test_a_background_command_chain_stays_a_run():
    """`cat a & rm b` runs rm too, so the call is not a read."""
    trace = _trace("claude-code", ("Bash", {"command": "cat a.py & rm generated.py"}))
    values = _values(agent_name="claude-code", trace=trace)
    assert values["share_run"] == (1.0, True)


@pytest.mark.parametrize(
    "command",
    [
        "find . -name '*.pyc' -delete",
        "find . -exec rm {} +",
        "find . -fprint0 results",
        "find . -fprintf out '%p'",
        "find . -fls listing",
    ],
)
def test_a_find_that_deletes_or_executes_stays_a_run(command):
    """`find -delete` and `find -exec` change files, so the call is not a search."""
    trace = _trace("claude-code", ("Bash", {"command": command}))
    values = _values(agent_name="claude-code", trace=trace)
    assert values["share_run"] == (1.0, True)


@pytest.mark.parametrize(
    "line",
    [
        'cat "' + "a" * 200_000,
        'cat "' + r"\a" * 100_000,
        "cat <" + "a" * 200_000 + "$(",
        "sed -n '/" + "a" * 200_000 + "' a.py",
    ],
    ids=["open quote", "escapes in quotes", "input file", "sed address"],
)
def test_a_long_shell_word_keeps_no_backtracking_state(line):
    """Reading a line needs memory for a few copies of it, not for each character."""
    import tracemalloc

    from ge_api.services.trace_tool_metrics import shell_class

    shell_class("cat a.py")
    tracemalloc.start()
    try:
        assert shell_class(line) is None
        assert tracemalloc.get_traced_memory()[1] < 8 * len(line)
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("piece", [";", "&&", "\n ", "cat a;"])
def test_a_line_of_many_commands_is_read_one_at_a_time(piece):
    """4 MB of `;` took 276 MiB when each one kept an empty command."""
    import tracemalloc

    from ge_api.services.trace_tool_metrics import shell_class

    line = "cat a " + piece * 20_000
    shell_class("cat a.py")
    tracemalloc.start()
    try:
        assert shell_class(line) == "read"
        assert tracemalloc.get_traced_memory()[1] < len(line)
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("program", ["cat", "rg"])
def test_a_command_of_many_words_keeps_one_list_of_them(program):
    """48 MB of one-letter words took 321 MiB, against 138 for one list."""
    import tracemalloc

    from ge_api.services.trace_tool_metrics import shell_class

    line = f"{program} " + "a " * 100_000
    shell_class("cat a.py")
    tracemalloc.start()
    try:
        assert shell_class(line) is not None
        # A list holds 8 bytes for each word, which is 4 for each byte of this line.
        assert tracemalloc.get_traced_memory()[1] < 6.5 * len(line)
    finally:
        tracemalloc.stop()


def test_a_long_digit_run_classifies_in_linear_time():
    """A model-written command of 40,000 characters must not backtrack quadratically."""
    import time

    from ge_api.services.trace_tool_metrics import shell_class

    started = time.perf_counter()
    shell_class("cat " + "1" * 40_000)
    shell_class("sed -n '" + "1p;\n" * 10_000 + "x' a.py")
    shell_class("sed -n '1p" + "\n" * 40_000 + "x' a.py")
    for before in ("", "1", "1p;"):
        shell_class(f"sed -n '{before}" + " " * 40_000 + "x' a.py")
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize("piece", [r"\a", "''", "'a'"])
def test_a_word_of_many_pieces_is_kept_as_one_text(piece):
    """32 MB of escapes took 160 MiB when each piece was kept until the word ended."""
    import tracemalloc

    from ge_api.services.trace_tool_metrics import shell_class

    line = "cat " + piece * 100_000
    shell_class("cat a.py")
    tracemalloc.start()
    try:
        assert shell_class(line) == "read"
        assert tracemalloc.get_traced_memory()[1] < 2 * len(line)
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("piece", [r"\a", "''", "'a'"])
def test_a_flag_of_many_pieces_is_unquoted_in_parts(piece):
    """Taken off in one go, the quotes of a flag needed 26 times its size."""
    import tracemalloc

    from ge_api.services.trace_tool_metrics import shell_class

    line = "rg -" + piece * 100_000
    shell_class(r"rg -\a")
    tracemalloc.start()
    try:
        assert shell_class(line) == "search"
        assert tracemalloc.get_traced_memory()[1] < 5 * len(line)
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("piece", [r"\a", "''", "'a'"])
@pytest.mark.parametrize("start", ["cat ", "rg -"])
def test_a_word_of_many_pieces_takes_no_step_for_each(start, piece):
    """32 MB of escapes took 8.6 s when Python joined them one by one."""
    import sys

    from ge_api.services.trace_tool_metrics import shell_class

    steps: list[str] = []
    before = sys.getprofile()
    sys.setprofile(lambda _frame, event, _arg: steps.append(event))
    try:
        shell_class(start + piece * 20_000)
    finally:
        sys.setprofile(before)
    assert len(steps) < 1_000


@pytest.mark.parametrize("flag", ["'-delete'", '"-delete"', r"\-delete", "''-del'ete'"])
def test_a_flag_hidden_in_quotes_still_makes_the_call_a_run(flag):
    """The shell passes `find` the same `-delete` however it is quoted."""
    from ge_api.services.trace_tool_metrics import shell_class

    assert shell_class(f"find . {flag}") is None
    assert shell_class(f"find . {flag.replace('-', '')}") == "search"


def test_a_word_of_many_pieces_is_joined_once():
    """1.28 MB of escapes took 3.6 s when each piece copied the word so far."""
    import time

    from ge_api.services.trace_tool_metrics import shell_class

    line = "cat " + r"\a" * 640_000
    started = time.perf_counter()
    assert shell_class(line) == "read"
    assert time.perf_counter() - started < 1.5


@pytest.mark.parametrize(
    "command", ['cat "$(touch marker.txt)"', "cat `rm -f x`", "cat <(rm a)"]
)
def test_a_command_substitution_keeps_a_shell_call_a_run(command):
    """A substitution runs a command the program split never sees, so it stays a run."""
    trace = _trace("claude-code", ("Bash", {"command": command}))
    values = _values(agent_name="claude-code", trace=trace)
    assert values["share_run"] == (1.0, True)


@pytest.mark.parametrize(
    "command", ["source ./mutate.sh && cat a.py", ". ./mutate.sh; ls"]
)
def test_sourcing_a_script_keeps_a_shell_call_a_run(command):
    """A sourced script runs commands nobody parsed, so the call stays a run."""
    trace = _trace("claude-code", ("Bash", {"command": command}))
    values = _values(agent_name="claude-code", trace=trace)
    assert values["share_run"] == (1.0, True)


@pytest.mark.parametrize(
    ("command", "share"),
    [
        ("fd -e py -x rm", "share_run"),
        ("fd --exec-batch rm", "share_run"),
        ("tree -o listing.txt", "share_run"),
        ("rg --pre ./decode.sh secret", "share_run"),
        ("rg --pre=./decode.sh secret", "share_run"),
        ("cat a.py >/dev/null.txt", "share_run"),
        ("grep -o needle a.py", "share_search"),
        ("grep -e -delete README.md", "share_search"),
        ("cat a.py >/dev/null 2>&1", "share_read"),
    ],
)
def test_write_flags_count_only_for_the_program_that_writes(command, share):
    """fd/tree/rg write or execute flags keep a call a run; the same letters on
    grep do not, and only a complete /dev/null target is a harmless redirect."""
    trace = _trace("claude-code", ("Bash", {"command": command}))
    values = _values(agent_name="claude-code", trace=trace)
    assert values[share] == (1.0, True)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ('rg "a|b" file', "search"),
        ("rg 'a|b' file", "search"),
        ("grep -E 'foo|bar' file", "search"),
        ("grep -e 'a|b' file", "search"),
        ('rg "a|b" file | head -5', "search"),
        ("cd src && rg 'a|b' file", "search"),
        ("sed -n '1,20p' file", "read"),
        ("sed -n 1,20p file", "read"),
        ("sed -n '1,5p' file | head", "read"),
        ("head -n 5 file | sed -n '1,3p'", "read"),
    ],
)
def test_a_quoted_pipe_or_a_print_only_sed_is_a_read_or_search(command, expected):
    """A `|` inside a quoted pattern is not a pipe, and `sed -n` that only prints
    reads, so both move out of run."""
    trace = _trace("claude-code", ("Bash", {"command": command}))
    values = _values(agent_name="claude-code", trace=trace)
    assert values[f"share_{expected}"] == (1.0, True)


@pytest.mark.parametrize(
    "command",
    [
        "sed -i 's/a/b/' file",
        "sed --in-place 's/a/b/' file",
        "sed -n 'w out' file",
        "sed -n 'W out' file",
        "sed -n 'e' file",
        "sed -n 'r other' file",
        "sed -n 'R other' file",
        "sed -f script.sed file",
        "sed --file=script.sed file",
        "rg foo > hits.txt",
        "rg foo >> hits.txt",
        "cat a.py | tee b.py",
        'rg "$(touch marker.txt)" file',
        "rg `rm -f x` file",
        'rg "a|b',
        "sed -n '1,20p",
        "awk '{print $1}' file",
        "sed 's/a/b/' file",
        "sed -n '1,20p' file && rm out",
        "sed -n 's/a/b/w out' file",
        "sed -n -i '1,5p' file",
        "sed -n '1,5p' file | sed -i 's/a/b/' other",
    ],
)
def test_a_sed_that_can_write_or_a_broken_line_stays_a_run(command):
    """Any sed that edits, writes, reads a script or runs a command, a redirect,
    a substitution or an unclosed quote stays a run."""
    trace = _trace("claude-code", ("Bash", {"command": command}))
    values = _values(agent_name="claude-code", trace=trace)
    assert values["share_run"] == (1.0, True)


@pytest.mark.parametrize(
    "script",
    [
        "sed -n '1p;w out' file",
        "sed -n '1p;e touch x' file",
        "sed -n '1p\nw out' file",
    ],
)
def test_a_sed_script_that_writes_after_a_print_stays_a_run(script):
    """A `w` or `e` after a `;` or newline inside the script writes, so it stays
    a run even though the script also prints."""
    trace = _trace("claude-code", ("Bash", {"command": script}))
    values = _values(agent_name="claude-code", trace=trace)
    assert values["share_run"] == (1.0, True)


@pytest.mark.parametrize(
    ("wrapped", "expected"),
    [
        ("timeout 5 cat a.py", "read"),
        ("FOO=1 cat a.py", "read"),
        ("if true; then cat a.py; fi", "run"),
        ("cd src && rg 'a|b' file", "search"),
    ],
)
def test_a_wrapper_or_assignment_before_a_read_still_reads(wrapped, expected):
    """A launch wrapper, an assignment or a shell keyword before a read does not
    make the call a run."""
    trace = _trace("claude-code", ("Bash", {"command": wrapped}))
    values = _values(agent_name="claude-code", trace=trace)
    assert values[f"share_{expected}"] == (1.0, True)


@pytest.mark.parametrize(
    "late_edit",
    [
        "sed -n '1,20p' file -i",
        "sed -n '1,20p' -i file",
        "sed '1,20p' file",
    ],
)
def test_a_sed_without_quiet_or_with_a_later_edit_flag_stays_a_run(late_edit):
    """A print script without `-n`, or `-i` after the file, edits, so it stays a run."""
    trace = _trace("claude-code", ("Bash", {"command": late_edit}))
    values = _values(agent_name="claude-code", trace=trace)
    assert values["share_run"] == (1.0, True)


def test_a_wrapped_print_only_sed_is_a_read():
    """`timeout` before `sed -n` does not hide the print, so the call is a read."""
    command = "timeout 5 sed -n '1,20p' file"
    trace = _trace("claude-code", ("Bash", {"command": command}))
    values = _values(agent_name="claude-code", trace=trace)
    assert values["share_read"] == (1.0, True)


@pytest.mark.parametrize(
    "hidden",
    [
        "rg 'a\\' ; rm x ; echo \"",
        'cat \\" ; rm x ; cat "',
    ],
)
def test_a_backslash_that_hides_a_command_stays_a_run(hidden):
    """A backslash at the end of single quotes, or one before a quote, can hide
    `rm`, so the call stays a run."""
    trace = _trace("claude-code", ("Bash", {"command": hidden}))
    values = _values(agent_name="claude-code", trace=trace)
    assert values["share_run"] == (1.0, True)


@pytest.mark.parametrize(
    "command",
    [
        # Each of these three deleted files when run in bash (2026-12-23).
        "cat a.py # don't\nrm -rf build # it's stale",
        "cat $'\\'' x; rm y # '",
        "find . \\\n-delete",
        "case $x in a) rm y;; esac; cat z",
        "for f do rm $f; done; cat z",
        "cat a.py >&2x",
        "env -S 'rm x' cat",
        "cat a.py; env -S 'rm x'",
        "cat run.sh | sudo -s",
        "env -i -S 'rm x' cat",
        "env --split-string='rm x' cat",
        "env -S 'A=1 rm x' cat",
        "env -S rm cat",
        "env --split-string=rm cat",
        "time -o out cat a.py",
        "time --output=out cat a.py",
        "cd src && time -vo out cat a.py",
        "env timeout --signal=TERM 5 cat a.py",
        "env -S 'rm;x' cat",
        "cat a.py\r#; rm x",
        "find . ';' cat -delete",
        "sed -n 1p ';' cat -i",
        "for f; do cat a.py; done junk",
        # The line does not say what `$p` or `$x` holds.
        "p='w out'; sed -n \"$p\" a.py",
        "find . -delete$x",
        'for f in a b; do cat "$f"; done',
        'cat < "$HOME/a.py"',
        "fd -xrm foo",
        "fd -Hx rm",
        "cat a.py | less -olog",
        "less -No log a.py",
        "less --log-file=log a.py",
        "cat <<EOF",
        "source 'a.py; cat'",
        # A parenthesis can be a subshell, arithmetic, an array, a function or a branch.
        "((cat))",
        "(cat a.py)",
        "(cd src && cat < a.py)",
        "cat a.py;(cat b.py)",
        "cmd=(rg needle)",
        "cat () (rg x)",
        "case $x in a) cat a.py;; esac",
    ],
)
def test_a_write_the_line_hides_stays_a_run(command):
    """No quote, comment, joined line, launcher option or bundled flag hides a write."""
    from ge_api.services.trace_tool_metrics import shell_class

    assert shell_class(command) is None


@pytest.mark.parametrize(
    "command",
    [
        # GNU sed runs `w out` here: with POSIXLY_CORRECT, options end at the script.
        "POSIXLY_CORRECT=1 sed -n 'w out' -e 1p a.py",
        "sed -n q a.py",
        "sed -n = a.py",
        "sed -n '1p;=' a.py",
        "sed -n -- 1p a.py",
        "sed -n 1p -- a.py",
        "sed -ne 1p a.py",
        "sed -n -e 1p a.py",
        "sed -n --expression=1p a.py",
        "sed -E -n 1p a.py",
        "sed -n",
    ],
)
def test_a_sed_outside_the_one_shape_read_stays_a_run(command):
    """Only `sed -n SCRIPT [FILE...]` that prints lines is a read."""
    from ge_api.services.trace_tool_metrics import shell_class

    assert shell_class(command) is None


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("for f in a b; do cat a.py; done", "read"),
        ("for f; do cat a.py; done", "read"),
        ("select f; do cat a.py; done", "read"),
        ("FOO=1; cat a.py", "read"),
        ("cat a.py # don't rm it", "read"),
        ("cat a.py \\\n  b.py", "read"),
        ("cd src && cat < a.py", "read"),
        ("sed -n '1p;/a\\/b/,$p' a.py", "read"),
        ("sed --quiet '5q;l' a.py", "read"),
        ("sed --silent 1p a.py b.py", "read"),
        ("sed -n '1!P' a.py", "read"),
        ("env A=1 timeout 5 cat a.py", "read"),
        ("time cat a.py", "read"),
        ("A='x; rm y' cat a.py", "read"),
        ("cat ''a.py", "read"),
        ("sed -n '1~2p\n5,+3p' a.py", "read"),
        ("sed -n ' 1 ! p ; $p; ' a.py", "read"),
        ("rg '#include' src", "search"),
        ("rg '|' src", "search"),
        ("rg '(a|b)' src", "search"),
        ("rg 'a => `b` & $(c)' src", "search"),
        ("rg 'end$' src 2>/dev/null", "search"),
        ("find . \\( -name a -o -name b \\)", "search"),
        ("fd -e xml -tx foo", "search"),
        ("less -poops a.py", "read"),
    ],
)
def test_a_line_that_only_reads_is_not_mistaken_for_a_write(command, expected):
    """Quoted operators, comments, loops and flag values do not make a read a run."""
    from ge_api.services.trace_tool_metrics import shell_class

    assert shell_class(command) == expected


@pytest.mark.parametrize(
    ("command", "loaded"),
    [
        ("sed -n -e '1,20p' {}", False),
        ("sed -n --expression='1,20p' {}", False),
        ("/usr/bin/sed -n '1,20p' {}", True),
        ("sed -n '/needle/p' {}", True),
        ("sed --quiet 1,20p {}", True),
        ("sed -n '1,20p' {} 2>/dev/null", True),
        ("cat {} # load", True),
        ("for f in a; do cat {}; done", True),
        ("(cat {})", False),
        ("source '{}; cat'", False),
        ("sed -n '1,20p' {} >/dev/null", False),
        ("sed -n -e 1p -i {}", False),
        ("sed -n 'w out; q' {}", False),
        ("sed -n 'w out\nq' {}", False),
        ("sed -n 1p -e 2p {}", False),
        ("sed -n '1!p' {}", True),
        ("sed -n '1, 20p' {}", True),
        ("sed --posix -n '/needle/Ip' {}", False),
        ("sed -n 'w {}&&q' a.py", False),
        ("sed -n 'w {}||q' a.py", False),
        ("sed -n 'w {}&q' a.py", False),
        ("sed -n 'w {}>q' a.py", False),
        ("sed -n 'w {}`q' a.py", False),
        ("sed -n 1p {} 2>&1", True),
        ("sed -n 'w /tmp/copy' {}", False),
        ("env -u PAGER sed -n '1p' {}", False),
        ("time -o out sed -n 1p {}", False),
        ("env PAGER= cat {}", True),
        ("time cat {}", True),
        ("env -u PAGER cat {}", False),
        ("sed -n 1p {} && rm x", False),
        ("sed -n 1p {} `rm x`", False),
        ("cat a.md {}\r\n", True),
    ],
)
def test_a_skill_load_counts_however_the_read_is_spelled(command, loaded):
    """A line that Tool mix calls a read loads the skill; a `sed` it calls a run does
    not, whatever its script prints."""
    line = command.format("skills/pdf/SKILL.md")
    trace = _steps_trace("codex", _call("exec_command", {"cmd": line}))
    assert trace["skills"] == ({"pdf": 1} if loaded else {})


def _steps_trace(agent: str, *steps: dict[str, Any]) -> dict[str, Any]:
    """The projection of agent steps shaped as the prod survey of 2026-10-21 found."""
    return compact_trajectory(
        {
            "schema_version": "ATIF-v1.6",
            "agent": {"name": agent},
            "steps": [
                {"step_id": i + 1, "source": "agent", "llm_call_count": 1, **step}
                for i, step in enumerate(steps)
            ],
        }
    )


def _call(name: str, args: dict[str, Any], **result_extra: Any) -> dict[str, Any]:
    """One step with one tool call and, when given, its observation result extra."""
    step: dict[str, Any] = {
        "tool_calls": [
            {"tool_call_id": f"c-{name}", "function_name": name, "arguments": args}
        ]
    }
    if result_extra:
        step["observation"] = {
            "results": [{"source_call_id": f"c-{name}", "extra": result_extra}]
        }
    return step


def test_skill_names_come_from_the_skill_tool_and_shell_reads_of_skill_files():
    """Claude Code names a skill in `Skill.skill`; Codex reads its SKILL.md."""
    claude = _steps_trace(
        "claude-code",
        _call("Skill", {"skill": "review-tests"}),
        _call("Skill", {"skill": "review-tests", "args": "--strict"}),
        _call("Skill", {"skill": "review-security"}),
    )
    assert claude["skills"] == {"review-tests": 2, "review-security": 1}
    values = _values(agent_name="claude-code", trace=claude)
    assert values["skill_calls"] == (3.0, True)
    assert values["skills_used"] == (2.0, True)
    codex = _steps_trace(
        "codex",
        _call("exec_command", {"cmd": "cat /root/.codex/skills/pdf/SKILL.md"}),
        _call("exec_command", {"cmd": "pytest -q"}),
    )
    assert codex["skills"] == {"pdf": 1}
    assert _values(agent_name="codex", trace=codex)["skill_calls"] == (1.0, True)
    # Only the skill's name is kept, never another argument's text.
    assert "--strict" not in str(claude)


def test_mcp_servers_come_from_each_harnesss_tool_names_and_dispatcher():
    """mcp__server__tool (Claude Code), server__tool (Goose), Antigravity ServerName."""
    claude = _steps_trace(
        "claude-code",
        _call("mcp__sheets_server__sheets", {"action": "read"}),
        _call("mcp__sheets_server", {}),
        _call("mcp__pdf_server__pdf", {}),
        _call("Bash", {"command": "ls"}),
    )
    assert claude["mcp_servers"] == {"sheets_server": 2, "pdf_server": 1}
    values = _values(agent_name="claude-code", trace=claude)
    assert values["mcp_calls"] == (3.0, True)
    assert values["mcp_servers_used"] == (2.0, True)
    agy = _steps_trace(
        "antigravity-cli",
        _call(
            "call_mcp_tool",
            {
                "ServerName": "mail_server",
                "ToolName": "mail",
                "Arguments": {"to": "a@example.com"},
                "toolAction": "send",
                "toolSummary": "send it",
            },
        ),
    )
    assert agy["mcp_servers"] == {"mail_server": 1}
    assert "a@example.com" not in str(agy)
    goose = _steps_trace("goose", _call("sheets_server__sheets", {}))
    assert goose["mcp_servers"] == {"sheets_server": 1}
    # Codex's own tools reach no MCP server, so a trace of them alone shows no call.
    codex = _steps_trace("codex", _call("exec_command", {"cmd": "ls"}))
    values = _values(agent_name="codex", trace=codex)
    assert values["mcp_calls"] == values["mcp_servers_used"] == (0.0, True)


def test_mcp_calls_and_tools_called_average_over_the_same_attempts():
    """An attempt whose read trace shows no MCP call counts as 0 on both cards, script
    or none; one whose trace was not read counts on neither."""
    send = "await tools.mcp__mail__send({to:1});"
    read = [
        _steps_trace("codex", _call("exec", {"input": send + send})),
        _steps_trace("codex", _call("update_goal", {}), _call("write_stdin", {})),
        _steps_trace("codex"),
    ]
    measured = [_values(agent_name="codex", trace=trace) for trace in [*read, None]]
    calls = [v["mcp_calls"][0] for v in measured if "mcp_calls" in v]
    [mail] = tool_names(
        [
            SimpleNamespace(
                config="c0",
                harness="codex",
                kind="server",
                name="mail",
                calls=sum(trace["mcp_servers"].get("mail", 0) for trace in read),
                trials=1,
                task="org/a",
                read=len(read),
                tasks=1,
                traced=len(read),
            )
        ]
    )
    assert sum(calls) / len(calls) == mail["per_trial"] == 2 / 3


def test_codex_mcp_calls_inside_code_mode_name_their_servers():
    """Codex calls MCP tools from `exec` scripts as `tools.mcp__server__tool(...)`;
    trial 43437e1f (2026-11-01) made 6 such calls across 4 servers, none top-level."""
    codex = _steps_trace(
        "codex",
        _call(
            "exec",
            {
                "input": "const a = await Promise.all([tools.mcp__pdf_server__pdf("
                '{request:{action:"read_pages",file_path:p,pages:[1,2]}}),'
                "tools.mcp__code_execution_server__code_exec({request:{code:"
                "\"python -c 'print(1)'\"}})]);"
                " for (const x of a) text(JSON.stringify(x));"
            },
        ),
        _call(
            "exec",
            {
                "input": "const r=await tools.mcp__code_execution_server__code_exec("
                "{request:{code:\"python - <<'PY'\\nprint(2)\\nPY\"}}); text(r);"
            },
        ),
        _call(
            "exec",
            {
                "input": "const t = await tools."
                "mcp__filesystem_server__get_directory_tree("
                '{request:{path:"/app"}}); text(JSON.stringify(t));'
            },
        ),
        _call(
            "exec",
            {
                "input": "const d = await tools.mcp__codex_apps__remote_desktop_"
                'commander_list_directory({path:"/app"}); text(JSON.stringify(d));'
            },
        ),
        _call(
            "exec",
            {
                "input": "const p = await tools.mcp__pdf_server__pdf({request:"
                '{action:"read_pages",file_path:"/app/a.pdf",pages:[3]}}); text(p);'
            },
        ),
        _call("exec", {"input": 'await tools.apply_patch("*** Begin Patch");'}),
    )
    assert codex["mcp_servers"] == {
        "pdf_server": 2,
        "code_execution_server": 2,
        "filesystem_server": 1,
        "codex_apps": 1,
    }
    values = _values(agent_name="codex", trace=codex)
    assert values["mcp_servers_used"] == (4.0, True)
    assert values["mcp_calls"] == (6.0, True)


def test_codex_mcp_measures_stay_unknown_outside_code_mode():
    """An MCP tool Codex calls outside a script is stored under its bare name, so a
    trace with no script and a tool no row names may hide one and stays unknown."""
    bare = _steps_trace(
        "codex",
        _call("list_mcp_resources", {}),
        _call("clock__curr_time", {}),
        _call("exec_command", {"cmd": "date"}),
    )
    values = _values(agent_name="codex", trace=bare)
    assert "mcp_servers_used" not in values and "mcp_calls" not in values


def test_a_call_a_script_writes_in_a_loop_counts_once():
    """A script that maps one MCP call over its files runs it once per file; the call
    it writes counts once, in Tool calls and MCP calls as in Tools called."""
    looped = _steps_trace(
        "codex",
        _call(
            "exec",
            {
                "input": "const files = ['/app/a.pdf', '/app/b.pdf', '/app/c.pdf'];"
                " const r = await Promise.all(files.map((f) => tools."
                'mcp__pdf_server__pdf({request:{action:"read_pages",file_path:f}})));'
                " text(JSON.stringify(r));"
            },
        ),
    )
    assert looped["mcp_servers"] == {"pdf_server": 1}
    values = _values(agent_name="codex", trace=looped)
    assert values["mcp_servers_used"] == (1.0, True)
    assert values["mcp_calls"] == values["tool_calls"] == (1.0, True)


def test_tool_calls_count_the_calls_tool_mix_and_tools_called_count():
    """A script naming three calls beside one direct call is four calls, in Tool calls
    as in the shares and in the map Tools called lists; the script is not one more."""
    scripted = _steps_trace(
        "codex",
        _call(
            "exec",
            {
                "input": 'await tools.exec_command({cmd:"ls"});'
                ' await tools.exec_command({cmd:"make"});'
                ' await tools.mcp__pdf_server__pdf({request:{action:"read"}});'
            },
        ),
        _call("apply_patch", {"input": "*** Begin Patch"}),
    )
    assert scripted["metrics"]["tool_calls"]["value"] == 2
    values = _values(agent_name="codex", trace=scripted)
    assert values["tool_calls"] == (4.0, True)
    assert values["mcp_calls"] == (1.0, True)
    assert sum(scripted["inner_tools"].values()) == 4
    assert values["share_edit"] == (0.25, True)


def test_a_direct_harness_keeps_its_count_and_a_trace_without_calls_counts_zero():
    """Unpacking moves no harness that calls its tools directly; a read trace with no
    call is a recorded 0, one read in part records nothing."""
    direct = _steps_trace(
        "claude-code",
        _call("Bash", {"command": "ls"}),
        _call("mcp__sheets_server__sheets", {"action": "read"}),
    )
    values = _values(agent_name="claude-code", trace=direct)
    assert values["tool_calls"] == (2.0, True)
    assert values["mcp_calls"] == (1.0, True)
    silent = _values(agent_name="claude-code", trace=_steps_trace("claude-code"))
    assert silent["tool_calls"] == silent["mcp_calls"] == (0.0, True)
    partial = compact_trajectory(
        {
            "schema_version": "ATIF-v1.6",
            "agent": {"name": "claude-code"},
            "steps": [{"step_id": 1, "source": "agent", **_call("Bash", {})}],
            "extra": {
                "_ge_retained_metrics": {
                    "total_trajectories": 2,
                    "observed_trajectories": 1,
                }
            },
        }
    )
    assert partial["trace_status"] == "unavailable"
    assert "tool_calls" not in _values(agent_name="claude-code", trace=partial)
    # A harness with no tool classes still has a count.
    unclassed = _steps_trace("openhands", _call("lookup", {}))
    assert _values(agent_name="openhands", trace=unclassed)["tool_calls"] == (1.0, True)


def test_tool_errors_come_from_each_harnesss_result_flag():
    """Claude Code flags a result `tool_result_is_error`, and leaves the flag off
    successful Read, Write and Skill results (prod, 2026-10-21): a result without
    it succeeded. Antigravity writes a status on every result."""
    claude = _steps_trace(
        "claude-code",
        _call("Bash", {"command": "false"}, tool_result_is_error=True),
        _call("Bash", {"command": "true"}, tool_result_is_error=False),
        _call("Read", {"file_path": "a.py"}, tool_result_metadata={}),
        _call("Write", {"file_path": "b.py"}, tool_result_metadata={}),
    )
    values = _values(agent_name="claude-code", trace=claude)
    assert values["tool_errors"] == (1.0, True)
    assert values["tool_error_rate"] == (0.25, True)
    agy = _steps_trace(
        "antigravity-cli",
        _call("run_command", {"CommandLine": "x"}, status="ERROR", type="t"),
        _call("run_command", {"CommandLine": "y"}, status="DONE", type="t"),
        _call("run_command", {"CommandLine": "z"}, status="RUNNING", type="t"),
    )
    values = _values(agent_name="antigravity-cli", trace=agy)
    assert values["tool_errors"] == (1.0, True)
    assert values["tool_error_rate"] == (pytest.approx(1 / 3), True)
    codex = _steps_trace("codex", _call("exec_command", {"cmd": "false"}))
    assert "tool_error_rate" not in _values(agent_name="codex", trace=codex)


def test_claude_code_results_flagged_only_on_failure_rate_over_every_result():
    """Older Claude Code traces flag only failed results: 1 of 5 results failed."""
    trace = _steps_trace(
        "claude-code",
        _call("Bash", {"command": "false"}, tool_result_is_error=True),
        *(
            _call("Read", {"file_path": f"{i}.py"}, tool_result_metadata={})
            for i in range(4)
        ),
    )
    values = _values(agent_name="claude-code", trace=trace)
    assert values["tool_error_rate"] == (0.2, True)


@pytest.mark.parametrize(
    ("agent", "extra", "reasoning", "cache_write"),
    [
        (
            "claude-code",
            {
                "output_tokens_details": {"thinking_tokens": 40},
                "cache_creation_input_tokens": 900,
            },
            40,
            900,
        ),
        (
            "codex",
            {"reasoning_output_tokens": 70, "cache_write_input_tokens": 5},
            70,
            5,
        ),
        ("opencode", {"reasoning_tokens": 12, "cache_write_tokens": 33}, 12, 33),
    ],
)
def test_reasoning_and_cache_write_tokens_come_from_each_harnesss_step_extra(
    agent, extra, reasoning, cache_write
):
    """Each harness records these in its own `metrics.extra` path."""
    step = {"metrics": {"prompt_tokens": 10, "completion_tokens": 100, "extra": extra}}
    trace = _steps_trace(agent, step, step)
    values = _values(agent_name=agent, trace=trace)
    assert values["reasoning_tokens"] == (2.0 * reasoning, True)
    assert values["cache_write_tokens"] == (2.0 * cache_write, True)
    assert trace["trace_steps"][0]["reasoning_tokens"] == reasoning
    assert trace["trace_steps"][0]["cache_write_tokens"] == cache_write


def test_mini_swe_agent_turns_give_reasoning_tokens_without_a_sealed_total():
    """mini-swe-agent records each turn's reasoning in `completion_tokens_details`, so
    the projection still sums its nine turns when the trace has no sealed total."""
    evidence = Path(__file__).resolve().parents[3] / "okf/research"
    path = evidence / "harness-enablement-evidence/mini-swe-agent/trajectory.json"
    document = json.loads(path.read_text())
    del document["final_metrics"]["extra"]["total_reasoning_tokens"]
    trace = compact_trajectory(document)
    values = _values(agent_name="mini-swe-agent", trace=trace)
    turns = [s["reasoning_tokens"] for s in trace["trace_steps"]]
    assert values["reasoning_tokens"] == (666.0, True)
    assert turns == [109, 166, 24, 150, 79, 24, 59, 18, 37]


def test_the_trial_page_reads_the_thinking_paths_the_projection_reads():
    """The browser reads raw ATIF without the API, so `web/src/lib/atif.ts` copies the
    server's `reasoning_tokens` registry rows, and the copy must equal them in order."""
    atif = (Path(__file__).resolve().parents[3] / "web/src/lib/atif.ts").read_text()
    step = re.search(r"STEP_THINKING_PATHS[^=]*= \[\n(.*?)\n\];", atif, re.S)
    final = re.search(r"FINAL_THINKING_KEYS[^=]*= \[\n(.*?)\n\];", atif, re.S)
    assert step and final
    rows = step[1].splitlines()
    paths = tuple(tuple(re.findall(r'"([^"]+)"', row)) for row in rows)
    assert paths == STEP_TOKEN_EXTRAS["reasoning_tokens"]
    keys = tuple(re.findall(r'"([^"]+)"', final[1]))
    assert keys == FINAL_TOKEN_EXTRAS["reasoning_tokens"]


def test_stop_reasons_models_and_timestamps_are_kept_per_turn():
    """A max_tokens stop is a truncated turn; mixed step models are counted."""
    trace = _steps_trace(
        "claude-code",
        {
            "model_name": "anthropic/claude-sonnet-5-5",
            "timestamp": "2026-10-21T12:00:00.000Z",
            "extra": {"stop_reason": "tool_use"},
        },
        {
            "model_name": "anthropic/claude-haiku-5-5",
            "timestamp": "2026-10-21T12:00:09.000Z",
            "extra": {"stop_reason": "max_tokens"},
        },
    )
    values = _values(agent_name="claude-code", trace=trace)
    assert values["truncated_turns"] == (1.0, True)
    assert values["models_used"] == (2.0, True)
    assert [t["model"] for t in trace["trace_steps"]] == [
        "anthropic/claude-sonnet-5-5",
        "anthropic/claude-haiku-5-5",
    ]
    assert trace["trace_steps"][1]["at"] == "2026-10-21T12:00:09.000Z"
    # A harness that records no stop reasons leaves truncation unknown, not zero.
    codex = _steps_trace("codex", {"model_name": "openai/gpt-6-luna"})
    assert "truncated_turns" not in _values(agent_name="codex", trace=codex)


def test_the_kept_trace_facts_survive_the_projection_read():
    """`current_projection` re-validates a saved document through its read schema,
    which would silently drop any field the schema does not name."""
    from ge_api.db.tables import TrialMetricProjection
    from ge_api.services.trace_metrics import EXTRACTOR_VERSION, current_projection

    document = _steps_trace(
        "claude-code",
        {
            **_call("Skill", {"skill": "review-tests"}),
            "model_name": "m",
            "timestamp": "2026-10-21T12:00:00.000Z",
            "extra": {"stop_reason": "tool_use"},
            "metrics": {"extra": {"cache_creation_input_tokens": 9}},
        },
        _call("mcp__pdf_server__pdf", {}, tool_result_is_error=True),
    )
    saved = TrialMetricProjection(
        source_revision="r", extractor_version=EXTRACTOR_VERSION, document=document
    )
    read = current_projection(saved, "r")
    assert read is not None
    for field in ("skills", "mcp_servers", "stop_reasons", "models"):
        assert read[field] == document[field] != {}
    assert read["metrics"]["tool_errors"]["value"] == 1
    assert read["trace_steps"][0]["model"] == "m"
    assert read["trace_steps"][0]["at"] == "2026-10-21T12:00:00.000Z"
    assert read["trace_steps"][0]["cache_write_tokens"] == 9


@pytest.mark.parametrize(
    ("command", "loaded"),
    [
        ("cat $HOME/{}", True),
        ('cat "${{CODEX_HOME}}/{}"', True),
        ('cat < "$HOME/{}"', True),
        ("find $HOME/{} -delete", False),
        # An assignment names the file and reads none of it.
        ("HOME=$HOME/{} cat unrelated.txt", False),
        ("p='w out'; sed -n \"$p\" {}", False),
    ],
)
def test_a_skill_loads_through_a_variable_that_begins_its_path(command, loaded):
    """Codex can name its home by a variable; Tool mix still calls the line a run."""
    from ge_api.services.trace_tool_metrics import shell_class

    line = command.format("skills/pdf/SKILL.md")
    trace = _steps_trace("codex", _call("exec_command", {"cmd": line}))
    assert trace["skills"] == ({"pdf": 1} if loaded else {})
    assert shell_class(line) is None


@pytest.mark.parametrize(
    ("script", "loaded"),
    [
        ("'${a},${b}p'", True),
        ("'${a},${b}w out'", False),
        ("'${a}p'", False),
        ('"${a},${b}p"', False),
        ("''${a},${b}p''", False),
        ("' '${a},${b}p' '", False),
    ],
)
def test_a_skill_read_in_ranges_a_script_fills_in_loads_it(script, loaded):
    """A Codex script read a SKILL.md in parts, with JavaScript line numbers."""
    cmd = f"sed -n {script} /root/.codex/skills/pdf/SKILL.md"
    code = f"await tools.exec_command({{cmd:`{cmd}`}});"
    trace = _steps_trace("codex", _call("exec", {"input": code}))
    assert trace["skills"] == ({"pdf": 1} if loaded else {})


def test_a_glob_over_skill_files_names_no_skill():
    """`cat skills/*/SKILL.md` lists every skill; `*` is not a skill's name."""
    trace = _steps_trace(
        "codex", _call("exec_command", {"cmd": "cat /root/.codex/skills/*/SKILL.md"})
    )
    assert trace["skills"] == {}


@pytest.mark.parametrize(
    "command",
    [
        "cat > skills/x/SKILL.md <<EOF",
        "git add skills/x/SKILL.md",
        "rm skills/x/SKILL.md",
        "cp skills/x/SKILL.md /out/",
    ],
)
def test_writing_or_moving_a_skill_file_invokes_no_skill(command):
    """Authoring a skill touches its SKILL.md without loading it."""
    trace = _steps_trace("codex", _call("exec_command", {"cmd": command}))
    assert trace["skills"] == {}


def test_a_print_only_sed_of_a_skill_file_loads_that_skill():
    """Codex reads files with `sed -n`; that loads the skill."""
    trace = _steps_trace(
        "codex", _call("exec_command", {"cmd": "sed -n '1,200p' skills/pdf/SKILL.md"})
    )
    assert trace["skills"] == {"pdf": 1}


def test_an_over_long_skill_name_keeps_the_rest_of_the_projection():
    """A model-written skill name over the key limit is shortened, not a refusal."""
    trace = _steps_trace(
        "claude-code",
        _call("Skill", {"skill": "s" * 400}),
        _call("Bash", {"command": "ls"}),
    )
    assert trace["trace_status"] == "available"
    assert trace["tools"] == {"Skill": 1, "Bash": 1}
    (name,) = trace["skills"]
    assert len(name.encode()) <= 256 and name.startswith("sss")


def test_skill_metrics_are_unknown_for_a_harness_that_cannot_record_skills():
    """Goose has no skill dispatcher and loads no SKILL.md through its shell."""
    goose = _steps_trace("goose", _call("shell", {"command": "ls"}))
    values = _values(agent_name="goose", trace=goose)
    assert "skill_calls" not in values and "skills_used" not in values
    codex = _steps_trace("codex", _call("exec_command", {"cmd": "ls"}))
    assert _values(agent_name="codex", trace=codex)["skill_calls"] == (0.0, True)


def test_a_harness_given_skill_files_reports_the_ones_it_reads_through_the_shell():
    """Grok's skills folder is on its CLI row, so its loads and its zeros show."""
    skill = {"command": "cat /root/.grok/skills/pdf/SKILL.md"}
    loaded = _steps_trace("grok-build", _call("run_terminal_command", skill))
    values = _values(agent_name="grok-build", trace=loaded)
    assert (values["skill_calls"], values["skills_used"]) == ((1.0, True), (1.0, True))
    none = _steps_trace("grok-build", _call("run_terminal_command", {"command": "ls"}))
    assert _values(agent_name="grok-build", trace=none)["skill_calls"] == (0.0, True)


def test_any_harness_whose_trace_holds_a_skill_reports_it():
    """A load the trace shows is counted, whatever the harness is said to do."""
    trace = _steps_trace("goose", _call("shell", {"command": "cat skills/a/SKILL.md"}))
    assert _values(agent_name="goose", trace=trace)["skill_calls"] == (1.0, True)


@pytest.mark.parametrize(
    ("agent", "tool", "path_argument"),
    [
        ("grok-build", "read_file", "target_file"),
        ("antigravity-cli", "view_file", "AbsolutePath"),
        ("antigravity-cli", "read_file", "Path"),
    ],
)
def test_a_skill_file_opened_with_the_harness_read_tool_is_a_load(
    agent, tool, path_argument
):
    """Production calls name the file in these arguments (read-only, 2026-12-24)."""
    skill = "/root/skills/pdf/SKILL.md"
    trace = _steps_trace(
        agent,
        # Antigravity repeats the path in its label; one call is one load.
        _call(tool, {path_argument: skill, "toolSummary": f"Read {skill}"}),
        _call(tool, {path_argument: "/app/a.py", "toolSummary": f"After {skill}s"}),
    )
    assert trace["skills"] == {"pdf": 1}
    assert _values(agent_name=agent, trace=trace)["skill_calls"] == (1.0, True)


def test_a_projection_from_before_read_tools_were_checked_stores_no_zero():
    """Its empty map may hide a load by read tool; a skill it does hold still counts."""
    trace = _steps_trace("grok-build", _call("read_file", {"target_file": "/a.py"}))
    assert _values(agent_name="grok-build", trace=trace)["skill_calls"] == (0.0, True)
    del trace["skill_reads"]
    assert "skill_calls" not in _values(agent_name="grok-build", trace=trace)
    trace["skills"] = {"pdf": 2}
    assert _values(agent_name="grok-build", trace=trace)["skill_calls"] == (2.0, True)


def test_a_harness_with_a_skill_tool_also_loads_the_skill_files_it_reads():
    """Claude Code opens a skill it was not given as one with Read or Bash."""
    trace = _steps_trace(
        "claude-code",
        _call("Skill", {"skill": "pdf"}),
        _call("Read", {"file_path": "/opt/review-skills/review-tests/SKILL.md"}),
        _call("Bash", {"command": "cat /opt/review-skills/review-security/SKILL.md"}),
    )
    assert trace["skills"] == {"pdf": 1, "review-tests": 1, "review-security": 1}


@pytest.mark.parametrize(
    "path", ["./SKILL.md", "../SKILL.md", "$DIR/SKILL.md", "/SKILL.md", "SKILL.md"]
)
def test_a_skill_file_with_no_folder_to_name_it_counts_no_skill(path):
    """The folder is the skill's name, and here the line does not give one."""
    trace = _steps_trace("codex", _call("exec_command", {"cmd": f"cat {path}"}))
    assert trace["skills"] == {}


def test_opencode_names_a_skill_in_its_skill_tool():
    """OpenCode 1.19.6 loads one with `skill` and its `name`."""
    trace = _steps_trace("opencode", _call("skill", {"name": "git-release"}))
    assert trace["skills"] == {"git-release": 1}


@pytest.mark.parametrize("agent", ["pi", "langgraph", "cursor-cli", "goose"])
def test_a_harness_whose_loads_would_not_show_stores_no_zero(agent):
    """No classed tools (Pi, LangGraph, Cursor) or no skills folder (Goose)."""
    trace = _steps_trace(agent, _call("read", {"path": "/app/a.py"}))
    assert "skill_calls" not in _values(agent_name=agent, trace=trace)


def test_truncated_turns_is_incomplete_when_some_turns_record_no_stop_reason():
    """One turn of two recorded its stop reason."""
    trace = _steps_trace(
        "claude-code", {"extra": {"stop_reason": "max_tokens"}}, {"extra": {}}
    )
    assert _values(agent_name="claude-code", trace=trace)["truncated_turns"] == (
        1.0,
        False,
    )


def test_an_over_long_shell_read_skill_name_keeps_the_projection():
    """A skill name from a shell read is cut to the key limit like a dispatcher's."""
    trace = _steps_trace(
        "codex", _call("exec_command", {"cmd": f"cat skills/{'s' * 400}/SKILL.md"})
    )
    assert trace["trace_status"] == "available"
    (label,) = trace["skills"]
    assert len(label.encode()) <= 256


def test_models_used_is_incomplete_when_a_turn_records_no_model():
    """One turn of two named its model, so the distinct count may be short."""
    trace = _steps_trace("codex", {"model_name": "openai/gpt-6-luna"}, {})
    assert _values(agent_name="codex", trace=trace)["models_used"] == (1.0, False)


def test_an_over_long_turn_model_name_keeps_the_projection():
    """A model name past the key limit is cut in the turn row and the map alike."""
    trace = _steps_trace("codex", {"model_name": "m" * 2_000_000})
    assert trace["trace_status"] == "available"
    assert len(trace["trace_steps"][0]["model"].encode()) <= 256
    assert [len(k.encode()) <= 256 for k in trace["models"]] == [True]


@pytest.mark.parametrize(
    "command",
    [
        "ls skills/pdf/SKILL.md",
        "find skills/pdf/SKILL.md",
        "grep -l x skills/pdf/SKILL.md",
    ],
)
def test_listing_or_searching_a_skill_file_loads_no_skill(command):
    """Only a command that prints the file's contents loads the skill."""
    trace = _steps_trace("codex", _call("exec_command", {"cmd": command}))
    assert trace["skills"] == {}


def test_turns_without_their_own_model_take_the_trajectorys():
    """A harness that names its model only on the trajectory still counts it."""
    trace = compact_trajectory(
        {
            "schema_version": "ATIF-v1.6",
            "agent": {"name": "codex", "model_name": "openai/gpt-6-luna"},
            "steps": [
                {"step_id": 1, "source": "agent"},
                {"step_id": 2, "source": "agent"},
            ],
        }
    )
    assert trace["models"] == {"openai/gpt-6-luna": 2}
    assert trace["trace_steps"][0]["model"] == "openai/gpt-6-luna"
    assert _values(agent_name="codex", trace=trace)["models_used"] == (1.0, True)


def test_a_failed_tool_in_a_projected_claude_code_transcript_is_a_tool_error():
    """The native-transcript fallback now carries Harbor's error flag."""
    trace = _steps_trace(
        "claude-code",
        {
            "tool_calls": [
                {"tool_call_id": "t1", "function_name": "Bash", "arguments": {}}
            ],
            "observation": {
                "results": [
                    {
                        "source_call_id": "t1",
                        "content": "x",
                        "extra": {"tool_result_is_error": True},
                    }
                ]
            },
        },
    )
    assert _values(agent_name="claude-code", trace=trace)["tool_errors"] == (1.0, True)


@pytest.mark.parametrize(
    ("agent", "extra", "reasoning", "cache_write"),
    [
        (
            "grok-build",
            {
                "total_cache_creation_input_tokens": 0,
                "total_cache_read_input_tokens": 36032,
                "total_reasoning_tokens": 136,
            },
            136,
            0,
        ),
        ("mini-swe-agent", {"total_reasoning_tokens": 724}, 724, None),
    ],
)
def test_sealed_final_totals_give_reasoning_and_cache_write_tokens(
    agent, extra, reasoning, cache_write
):
    """Grok Build and mini-swe-agent seal these only in `final_metrics.extra`
    (okf/research/harness-enablement-evidence)."""
    trace = compact_trajectory(
        {
            "schema_version": "ATIF-v1.6",
            "agent": {"name": agent},
            "steps": [
                {"step_id": 1, "source": "agent", "metrics": {"prompt_tokens": 1}}
            ],
            "final_metrics": {"total_prompt_tokens": 1, "extra": extra},
        }
    )
    values = _values(agent_name=agent, trace=trace)
    assert values["reasoning_tokens"] == (float(reasoning), True)
    if cache_write is None:
        assert "cache_write_tokens" not in values
    else:
        assert values["cache_write_tokens"] == (float(cache_write), True)


def test_a_sealed_total_wins_over_the_sum_of_turns():
    """The sealed total counts every call, including turns that recorded none."""
    trace = compact_trajectory(
        {
            "schema_version": "ATIF-v1.6",
            "agent": {"name": "codex"},
            "steps": [
                {
                    "step_id": 1,
                    "source": "agent",
                    "metrics": {"extra": {"reasoning_output_tokens": 10}},
                },
                {"step_id": 2, "source": "agent"},
            ],
            "final_metrics": {"extra": {"total_reasoning_tokens": 25}},
        }
    )
    assert _values(agent_name="codex", trace=trace)["reasoning_tokens"] == (25.0, True)


def test_antigravity_cli_sealed_reasoning_total_reads_in_ge_metrics(tmp_path: Path):
    """`AntigravityCli` trajectory seals `total_reasoning_tokens` for GE metrics."""
    from harbor.agents.installed.antigravity_cli import AntigravityCli
    from harbor.models.agent.context import AgentContext

    def compact_from_stream(
        name: str, *stream_events: dict[str, Any]
    ) -> dict[str, Any]:
        """Convert one stream with `populate_context_post_run` and compact it."""
        logs_dir = tmp_path / name
        logs_dir.mkdir()
        (logs_dir / "antigravity-cli.trajectory.jsonl").write_text(
            json.dumps(
                {
                    "type": "USER_INPUT",
                    "step_index": 0,
                    "content": "do the task",
                    "created_at": "2026-08-25T12:00:00Z",
                }
            ),
            encoding="utf-8",
        )
        (logs_dir / "antigravity-stream.jsonl").write_text(
            "\n".join(json.dumps(event) for event in stream_events),
            encoding="utf-8",
        )
        AntigravityCli(
            logs_dir=logs_dir, model_name="gemini/gemini-3.5-flash"
        ).populate_context_post_run(AgentContext())
        return compact_trajectory(
            json.loads((logs_dir / "trajectory.json").read_text(encoding="utf-8"))
        )

    sealed_trace = compact_from_stream(
        "with_thinking",
        {
            "event": "result",
            "result": {
                "conversation_id": "c1",
                "usage": {
                    "input_tokens": 500,
                    "output_tokens": 100,
                    "cache_read_tokens": 50,
                    "thinking_tokens": 63,
                },
            },
        },
    )
    assert _values(agent_name="antigravity-cli", trace=sealed_trace)[
        "reasoning_tokens"
    ] == (63.0, True)

    absent_trace = compact_from_stream(
        "without_thinking",
        {
            "event": "result",
            "result": {
                "conversation_id": "c1",
                "usage": {"input_tokens": 10, "output_tokens": 20},
            },
        },
    )
    assert "reasoning_tokens" not in _values(
        agent_name="antigravity-cli", trace=absent_trace
    )


def test_grok_use_tool_dispatches_name_their_mcp_server():
    """Grok Build 1.0.13 dispatches MCP tools through `use_tool.tool_name`."""
    trace = _steps_trace(
        "grok-build",
        _call(
            "use_tool",
            {"tool_name": "task-files__write_csv", "tool_input": {"filename": "s.csv"}},
        ),
        _call("use_tool", {"tool_name": "read_file", "tool_input": {}}),
    )
    assert trace["mcp_servers"] == {"task-files": 1}
    assert "s.csv" not in str(trace)


def test_a_call_whose_result_never_arrived_is_not_a_recorded_success():
    """The preview marks a synthesized placeholder result, which is unrecorded."""
    trace = _steps_trace(
        "claude-code",
        _call("Bash", {"command": "sleep 99"}, tool_result_missing=True),
        _call("Bash", {"command": "true"}, tool_result_is_error=False),
    )
    assert _values(agent_name="claude-code", trace=trace)["tool_error_rate"] == (
        0.0,
        False,
    )


def test_a_short_label_with_an_unpaired_surrogate_keeps_the_projection():
    """A malformed model name is normalized, not a refusal of every metric."""
    trace = _steps_trace("codex", {"model_name": "gpt\ud800"})
    assert trace["trace_status"] == "available"
    assert trace["models"] == {"gpt?": 1}


@pytest.mark.parametrize(
    "command",
    ["cat skills/pdf/SKILL.md >/dev/null", "cat skills/pdf/SKILL.md &>/dev/null"],
)
def test_a_skill_file_read_whose_output_is_discarded_loads_no_skill(command):
    """No skill text reaches the agent when stdout goes to /dev/null."""
    trace = _steps_trace("codex", _call("exec_command", {"cmd": command}))
    assert trace["skills"] == {}


def test_a_skill_file_read_discarding_only_errors_loads_the_skill():
    """`2>/dev/null` drops only stderr; the contents still reach the agent."""
    trace = _steps_trace(
        "codex", _call("exec_command", {"cmd": "cat skills/pdf/SKILL.md 2>/dev/null"})
    )
    assert trace["skills"] == {"pdf": 1}


def test_multi_step_sealed_totals_sum_over_each_source_trajectory():
    """A combined document carries no sealed extras; each source's do count."""
    trace = compact_trajectory(
        {
            "schema_version": "ATIF-v1.6",
            "agent": {"name": "grok-build"},
            "steps": [{"step_id": 1, "source": "agent"}],
        },
        source_finals=[
            {"extra": {"total_reasoning_tokens": 136}},
            {"extra": {"total_reasoning_tokens": 64}},
        ],
    )
    assert _values(agent_name="grok-build", trace=trace)["reasoning_tokens"] == (
        200.0,
        True,
    )


def test_cline_names_its_mcp_server_as_server__tool():
    """cline-cli calls `task-files__write_csv` (harness-enablement evidence)."""
    trace = _steps_trace("cline-cli", _call("task-files__write_csv", {}))
    assert trace["mcp_servers"] == {"task-files": 1}


def test_a_json_string_observation_still_counts_tool_errors():
    """The legacy shape the trajectory combiner keeps: observation as a string."""
    trace = _steps_trace(
        "claude-code",
        {
            "tool_calls": [
                {"tool_call_id": "t1", "function_name": "Bash", "arguments": {}}
            ],
            "observation": json.dumps(
                {
                    "results": [
                        {
                            "source_call_id": "t1",
                            "extra": {"tool_result_is_error": True},
                        }
                    ]
                }
            ),
        },
    )
    assert _values(agent_name="claude-code", trace=trace)["tool_errors"] == (1.0, True)


def test_skill_names_stop_at_the_map_cap_without_reading_every_match(monkeypatch):
    """The 1,025th distinct name refuses; later matches are never produced."""
    from ge_api.services import trace_tool_metrics

    produced = []
    pattern = trace_tool_metrics.SKILL_FILE

    class Counting:
        """SKILL_FILE stand-in that records every match it produces."""

        def finditer(self, line):
            """Yield each match lazily, recording it."""
            for match in pattern.finditer(line):
                produced.append(match)
                yield match

        def findall(self, line):
            """Build every match at once, recording them all."""
            matches = pattern.findall(line)
            produced.extend(matches)
            return matches

    monkeypatch.setattr(trace_tool_metrics, "SKILL_FILE", Counting())
    line = "cat " + " ".join(f"skills/s{i}/SKILL.md" for i in range(5000))
    with pytest.raises(trace_tool_metrics.TraceProjectionLimitExceeded):
        _steps_trace("codex", _call("exec_command", {"cmd": line}))
    assert len(produced) == 1025


def test_codexs_sealed_reasoning_total_wins_over_partial_turns():
    """Codex seals `reasoning_output_tokens` in final_metrics.extra (evidence: 67)."""
    trace = compact_trajectory(
        {
            "schema_version": "ATIF-v1.6",
            "agent": {"name": "codex"},
            "steps": [
                {
                    "step_id": 1,
                    "source": "agent",
                    "metrics": {"extra": {"reasoning_output_tokens": 40}},
                },
                {"step_id": 2, "source": "agent"},
            ],
            "final_metrics": {"extra": {"reasoning_output_tokens": 67}},
        }
    )
    assert _values(agent_name="codex", trace=trace)["reasoning_tokens"] == (67.0, True)


@pytest.mark.parametrize("harness", ["cline-cli", "openhands"])
def test_mcp_error_flags_serialized_in_result_content_count(harness):
    """Cline and OpenHands keep MCP `isError` inside the result's JSON content."""
    failed = {"content": [{"type": "text", "text": "Error"}], "isError": True}
    wrote = {"content": [{"type": "text", "text": "Wrote 4 rows"}], "isError": False}
    trace = _steps_trace(
        harness,
        {
            "tool_calls": [
                {"tool_call_id": "t1", "function_name": "task-files__write_csv"},
                {"tool_call_id": "t2", "function_name": "task-files__write_csv"},
            ],
            "observation": {
                "results": [
                    {"source_call_id": "t1", "content": json.dumps(failed)},
                    {"source_call_id": "t2", "content": json.dumps(wrote)},
                ]
            },
        },
    )
    assert _values(agent_name=harness, trace=trace)["tool_errors"] == (1.0, True)


def test_a_malformed_turn_timestamp_keeps_the_projection():
    """A timestamp with an unpaired surrogate is normalized, not a refusal."""
    trace = _steps_trace("codex", {"timestamp": "2026-10-21T13:00:00\ud800"})
    assert trace["trace_status"] == "available"
    assert trace["trace_steps"][0]["at"] == "2026-10-21T13:00:00?"


def test_mcp_error_flags_are_read_without_decoding_the_result(monkeypatch):
    """A hostile result body is never parsed whole; only its trailing flag is read."""
    body = json.dumps({"structuredContent": [{}] * 1000, "isError": True})

    def refuse(*_args, **_kwargs):
        """Fail the test if the whole result body is decoded."""
        raise AssertionError("decoded a tool result body")

    monkeypatch.setattr(json, "loads", refuse)
    trace = _steps_trace(
        "cline-cli",
        {
            "tool_calls": [{"tool_call_id": "t1", "function_name": "task-files__w"}],
            "observation": {"results": [{"source_call_id": "t1", "content": body}]},
        },
    )
    assert _values(agent_name="cline-cli", trace=trace)["tool_errors"] == (1.0, True)


@pytest.mark.parametrize(
    ("agent", "extra", "key", "value"),
    [
        ("qwen-coder", {"thoughts_tokens": 35}, "reasoning_tokens", 35.0),
        (
            "mini-swe-agent",
            {"prompt_tokens_details": {"cache_write_tokens": 0}},
            "cache_write_tokens",
            0.0,
        ),
    ],
)
def test_per_turn_token_aliases_from_the_evidence(agent, extra, key, value):
    """Qwen's `thoughts_tokens`, mini-swe-agent's nested cache writes (evidence)."""
    trace = _steps_trace(agent, {"metrics": {"prompt_tokens": 1, "extra": extra}})
    assert _values(agent_name=agent, trace=trace)[key] == (value, True)


def test_codexs_built_in_system_skills_load_by_leaf_name():
    """Codex keeps built-in skills under `skills/.system/<name>/SKILL.md`."""
    trace = _steps_trace(
        "codex",
        _call("exec_command", {"cmd": "cat /h/skills/.system/imagegen/SKILL.md"}),
    )
    assert trace["skills"] == {"imagegen": 1}


def test_a_blank_turn_model_takes_the_trajectorys():
    """An empty `model_name` is unnamed, like `trajectory_model_calls` treats it."""
    trace = compact_trajectory(
        {
            "schema_version": "ATIF-v1.6",
            "agent": {"name": "codex", "model_name": "openai/gpt-6-luna"},
            "steps": [{"step_id": 1, "source": "agent", "model_name": ""}],
        }
    )
    assert trace["models"] == {"openai/gpt-6-luna": 1}


def test_hermes_tool_call_dispatches_name_their_mcp_server():
    """Hermes dispatches MCP through `tool_call.name` (harness-enablement evidence)."""
    trace = _steps_trace(
        "hermes",
        _call("tool_call", {"name": "mcp__task_files__write_csv", "arguments": {}}),
        _call("tool_search", {"queries": ["write_csv"]}),
    )
    assert trace["mcp_servers"] == {"task_files": 1}


def test_a_string_observation_over_the_structure_budget_is_refused_undecoded():
    """The root-only path budgets embedded JSON as the combiner already does."""
    from ge_api.services.trace_tool_metrics import TraceProjectionLimitExceeded

    huge = json.dumps({"results": [{}] * 100_001})
    with pytest.raises(TraceProjectionLimitExceeded):
        _steps_trace(
            "claude-code",
            {
                "tool_calls": [{"tool_call_id": "t1", "function_name": "Bash"}],
                "observation": huge,
            },
        )


def test_a_skill_file_loads_its_skill_in_whatever_folder_it_sits():
    """The Code Review evals keep theirs in `/opt/review-skills` (2026-12-24)."""
    cmd = "cat /opt/review-skills/review-tests/SKILL.md"
    trace = _steps_trace("codex", _call("exec_command", {"cmd": cmd}))
    assert trace["skills"] == {"review-tests": 1}


def test_an_unused_oversized_observation_does_not_refuse_a_codex_projection():
    """Codex records no tool-error flag, so its results are never decoded."""
    huge = json.dumps({"results": [{}] * 100_001})
    trace = _steps_trace(
        "codex",
        {
            "tool_calls": [{"tool_call_id": "t1", "function_name": "exec_command"}],
            "observation": huge,
        },
    )
    assert trace["trace_status"] == "available"


def test_a_tool_call_whose_result_never_arrived_leaves_tool_errors_incomplete():
    """A call with no observation is eligible but unrecorded, never a complete 0."""
    trace = _steps_trace(
        "claude-code",
        {"tool_calls": [{"tool_call_id": "t1", "function_name": "Bash"}]},
    )
    assert _values(agent_name="claude-code", trace=trace)["tool_errors"] == (0.0, False)


def test_no_judge_criterion_criteria_count_or_rubric_row_is_a_measure():
    """STA-110 stopped computing them: the registry names none, so the projector stores
    none and `BASE` reads none."""
    for key in (
        "criterion_pass_fraction",
        "criterion_all_pass",
        "criteria_passed:recall",
        "criteria_scored:recall",
        "criteria_pass:recall",
        "judge:accuracy",
    ):
        assert metric_row(key) is None, key
    assert all(m.group != "Rubric" for m in STORED_METRICS)
