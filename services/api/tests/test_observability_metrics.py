"""Metric projections preserve chart semantics without transferring messages."""

import json
from pathlib import Path
from uuid import uuid4

import pytest

from ge_api.services.trace_metrics import compact_trajectory, extract_metrics
from ge_api.services.trace_tool_metrics import tool_usage
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
from ge_core.harbor.trajectory_metrics import combine_trajectories

FIXTURES = (
    Path(__file__).resolve().parents[3] / "packages/plugins/run-analysis/tests/fixtures"
)


@pytest.mark.parametrize(
    "case",
    json.loads((FIXTURES / "tool_usage.json").read_text()),
    ids=lambda c: c["name"],
)
# Python recognizes each test's first body string below as its docstring.
def test_shared_tool_usage_contract(case):
    """The server, plugin and web chart retain the same code-mode and shell counts."""
    tools, commands = tool_usage(case["calls"])
    assert {"tools": tools, "commands": commands} == case["expected"]


def document(steps):
    """A recorded ATIF document with deliberately private message content."""
    return {
        "schema_version": "ATIF-v1.7",
        "agent": {"name": "codex", "version": "0.162.1"},
        "steps": steps,
        "final_metrics": {"total_cost_usd": 0.4},
    }


def test_turns_zero_missing_copied_context_and_no_message_bodies():
    """Missing values and copied context do not inflate costs or turn counts."""
    result = compact_trajectory(
        document(
            [
                {
                    "source": "agent",
                    "is_copied_context": True,
                    "metrics": {"prompt_tokens": 999},
                },
                {
                    "source": "agent",
                    "message": "SECRET",
                    "metrics": {"prompt_tokens": 100, "completion_tokens": 0},
                },
                {"source": "agent", "observation": "SECRET", "metrics": {}},
            ]
        )
    )
    assert result["trace_steps"] == [
        {
            "turn": 1,
            "input_tokens": 100,
            "output_tokens": 0,
            "cached_tokens": None,
            "cost_usd": None,
            "reasoning_tokens": None,
            "cache_write_tokens": None,
            "model": None,
            "at": None,
        },
        {
            "turn": 2,
            "input_tokens": None,
            "output_tokens": None,
            "cached_tokens": None,
            "cost_usd": None,
            "reasoning_tokens": None,
            "cache_write_tokens": None,
            "model": None,
            "at": None,
        },
    ]
    assert result["metrics"]["trace_cost_usd"]["value"] == 0.4
    assert "cost_usd" not in result["metrics"]
    assert "SECRET" not in json.dumps(result)


@pytest.mark.parametrize("missing", [False, True])
def test_multistep_counts_and_partial_coverage(missing):
    """Readable steps retain counts; incomplete trials have no aggregate trace."""
    step = {
        "source": "agent",
        "tool_calls": [{"function_name": "__proto__"}, {"function_name": "toString"}],
    }
    merged = combine_trajectories(
        [
            ("steps/security", document([step])),
            ("steps/tests", None if missing else document([step, step])),
        ]
    )
    result = compact_trajectory(merged)
    assert result["step_metrics"]["security"] == {"turns": 1, "tool_calls": 2}
    if missing:
        assert result["trace_status"] == "unavailable"
        assert "trace_steps" not in result
        assert result["tools"] == {}
        assert result["metrics"]["steps"] == {
            "value": None,
            "source": "primary ATIF trace",
            "covered": 1,
            "eligible": 2,
        }
        assert "llm_calls" not in result["metrics"]
    else:
        assert result["step_metrics"]["tests"] == {"turns": 2, "tool_calls": 4}
        assert len(result["trace_steps"]) == 3
        assert result["tools"] == {"__proto__": 3, "toString": 3}


def test_retained_step_paths_without_root_trajectory(tmp_path):
    """The retained reader uses step artifacts when no root trajectory exists."""
    for name, tokens in [("security", 10), ("review", 20)]:
        agent = tmp_path / "trial" / "steps" / name / "agent"
        agent.mkdir(parents=True)
        (agent / "trajectory.json").write_text(
            json.dumps(
                document(
                    [
                        {
                            "source": "agent",
                            "step_id": 1,
                            "metrics": {"prompt_tokens": tokens},
                        }
                    ]
                )
            )
        )
    result = extract_metrics(
        ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex"),
        step_names=["security", "review"],
    )
    assert len(result["trace_steps"]) == 2
    assert set(result["step_metrics"]) == {"security", "review"}

    assert [step["input_tokens"] for step in result["trace_steps"]] == [10, 20]
    partial = extract_metrics(
        ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex"),
        step_names=["security", "missing"],
    )
    assert partial["trace_status"] == "unavailable"
    assert partial["metrics"]["steps"]["eligible"] == 2
    assert partial["metrics"]["steps"]["covered"] == 1


@pytest.mark.parametrize(
    "final",
    [
        None,
        {"total_cost_usd": 0},
        {"total_cost_usd": 0.3, "extra": {"cost_source": "litellm_estimate"}},
    ],
)
def test_multistep_trace_cost_keeps_explicit_final_source(tmp_path, final):
    """Per-call inference never replaces an absent explicit final cost."""
    for name, metrics in [("first", {"total_cost_usd": 0.4}), ("second", final)]:
        agent = tmp_path / "steps" / name / "agent"
        agent.mkdir(parents=True)
        payload = document([{"source": "agent", "metrics": {"cost_usd": 99}}])
        payload["final_metrics"] = metrics
        (agent / "trajectory.json").write_text(json.dumps(payload))
    result = extract_metrics(
        ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, "codex"),
        ["first", "second"],
    )
    assert result["metrics"]["trace_cost_usd"] == {
        "value": 0.4 + (final["total_cost_usd"] if final else 0),
        "source": "primary ATIF final_metrics.total_cost_usd",
        "covered": 2 if final else 1,
        "eligible": 2,
    }


@pytest.mark.parametrize("names", [["../outside"], ["step"] * 1001])
def test_invalid_step_inventory_is_refused(tmp_path, names):
    """Path-unsafe names and oversized inventories cannot enter artifact reads."""
    assert (
        extract_metrics(
            ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, "codex"), names
        )
        is None
    )


@pytest.mark.parametrize("steps", [None, 3, False, "x", {"source": "agent"}])
def test_malformed_steps_do_not_break_native_projection_guard(
    tmp_path, monkeypatch, steps
):
    """Malformed step fields reach the tolerant compactor without native projection."""
    from unittest.mock import Mock

    from ge_api.services import trace_metrics
    from ge_api.services.trial_artifacts import TrajectoryMetricsSource

    monkeypatch.setattr(
        trace_metrics,
        "read_trajectory_metrics_source",
        Mock(
            return_value=TrajectoryMetricsSource(
                document(steps), (document(steps)["final_metrics"],)
            )
        ),
    )
    project = Mock()
    monkeypatch.setattr(trace_metrics, "project_single_step_transcript", project)
    result = extract_metrics(
        ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, "goose")
    )
    project.assert_not_called()
    assert result["trace_steps"] == []
    assert result["metrics"]["steps"]["value"] == 0
    assert result["metrics"]["trace_cost_usd"]["value"] == 0.4


@pytest.mark.parametrize("sealed", [None, document([{"source": "agent"}]), "refused"])
def test_missing_or_single_step_trace_keeps_native_projection(
    tmp_path, monkeypatch, sealed
):
    """Absent and single-step sealed traces still use the eligible native transcript."""
    from unittest.mock import Mock

    from ge_api.services import trace_metrics
    from ge_api.services.trial_artifacts import TrajectoryMetricsSource

    monkeypatch.setattr(
        trace_metrics,
        "read_trajectory_metrics_source",
        Mock(
            return_value=TrajectoryMetricsSource(None, (), terminal_refusal=True)
            if sealed == "refused"
            else TrajectoryMetricsSource(sealed, (sealed["final_metrics"],))
            if sealed
            else None
        ),
    )
    projected = Mock()
    projected.model_dump.return_value = document(
        [
            {"source": "agent", "metrics": {"prompt_tokens": 10}},
            {"source": "agent", "metrics": {"prompt_tokens": 20}},
        ]
    )
    project = Mock(return_value=projected)
    monkeypatch.setattr(trace_metrics, "project_single_step_transcript", project)
    extracted = trace_metrics.extract_metrics_result(
        ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, "goose")
    )
    result = extracted.document
    assert not extracted.terminal_refusal
    project.assert_called_once_with(
        tmp_path,
        "goose",
        None,
        max_bytes=trace_metrics.MAX_METRIC_FOLD_BYTES,
        raise_on_limit=True,
    )
    assert [step["input_tokens"] for step in result["trace_steps"]] == [10, 20]


@pytest.mark.parametrize("value", [None, "1.2.3", 42, False, ["model"], {"version": 2}])
def test_trace_metadata_matches_nullable_string_contract(value):
    """Agent metadata remains nullable strings even when the source types differ."""
    payload = document([])
    payload["agent"] = {"name": "codex", "version": value, "model_name": value}
    metadata = compact_trajectory(payload)["trace_metadata"]
    expected = None if value is None else str(value)
    assert metadata["version"] == expected
    assert metadata["model"] == expected


def test_malformed_optional_trace_objects_do_not_break_extraction():
    """Agent output with malformed optional metadata remains countable."""
    result = compact_trajectory(
        {
            "agent": "bad",
            "extra": "bad",
            "final_metrics": [],
            "steps": [
                {
                    "source": "agent",
                    "metrics": [],
                    "extra": {"trajectory_name": 3},
                    "tool_calls": None,
                }
            ],
        }
    )
    assert result["metrics"]["steps"]["value"] == 1
    assert result["metrics"]["tool_calls"]["value"] == 0
    assert result["trace_metadata"]["agent"] == "unknown"
    assert result["trace_steps"][0]["input_tokens"] is None


def test_deep_code_mode_argument_does_not_recurse():
    """Retain the removed browser regression: 50,000 brackets must not recurse
    or hide the outer exec_command call in the production parser."""
    tools, commands = tool_usage(
        [
            {
                "function_name": "exec",
                "arguments": {"input": "tools.exec_command({cmd:" + "[" * 50000 + "})"},
            }
        ]
    )
    assert tools == {"exec_command": 1}
    assert commands == {}


@pytest.mark.parametrize(
    "line,program",
    [
        ("cd repo && git status", "git"),
        ("cd repo; cd src", "cd"),
        ("FOO=1 BAR=2 node index.js", "node"),
        ("timeout 30 npm test | tail -5", "npm"),
        ("", None),
        # Stored command counts split on every operator, quoted or not (STA-1239).
        ("source 'a; cat'", "cat"),
        ("/usr/bin/sed -n 1p a", "sed"),
        ("(cd a && ls)", "ls"),
        ("env -S 'rm x' cat", "x"),
        ("case $x in a) rm y;; esac; cat z", "cat"),
        ("time -o out make", "make"),
        ("FOO=1; done", None),
    ],
)
def test_migrated_shell_program_cases(line, program):
    """Preserve the removed browser parser's shell-command examples."""
    from ge_api.services.trace_tool_metrics import shell_program

    assert shell_program(line) == program


async def test_cancelled_extraction_keeps_worker_alive_until_it_finishes(monkeypatch):
    """Cancellation retains artifact storage until its reader thread finishes."""
    import asyncio
    import threading

    import pytest

    from ge_api.services import trace_metrics

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def extract(*args):
        """Hold the reader until the test releases the storage operation."""
        entered.set()
        release.wait(timeout=5)
        finished.set()
        return None

    monkeypatch.setattr(trace_metrics, "extract_metrics_result", extract)
    task = asyncio.create_task(trace_metrics.extract_async(None, []))
    await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()


async def test_metrics_extraction_waits_for_a_projection_slot(monkeypatch):
    """It can re-fold a transcript, so it shares the projection folds' admission."""
    import asyncio
    import threading

    from ge_api.services import trace_metrics
    from ge_api.services.transcript_projection import PROJECTION_SLOTS

    entered = threading.Event()

    def extract(*args):
        """Record that extraction started."""
        entered.set()
        return None

    monkeypatch.setattr(trace_metrics, "extract_metrics_result", extract)
    held = 0
    while not PROJECTION_SLOTS.locked():
        await PROJECTION_SLOTS.acquire()
        held += 1
    try:
        task = asyncio.create_task(trace_metrics.extract_async(None, []))
        await asyncio.sleep(0.2)
        assert not entered.is_set()
    finally:
        for _ in range(held):
            PROJECTION_SLOTS.release()
    await task
    assert entered.is_set()


def test_multistep_aggregate_overflow_is_unavailable(tmp_path):
    """Finite source metrics cannot overflow into non-JSON projection values."""
    for name in ("first", "second"):
        agent = tmp_path / "steps" / name / "agent"
        agent.mkdir(parents=True)
        payload = document([{"source": "agent", "llm_call_count": (1 << 63) - 1}])
        payload["final_metrics"] = {"total_cost_usd": 1e308}
        (agent / "trajectory.json").write_text(json.dumps(payload))
    result = extract_metrics(
        ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, "codex"),
        ["first", "second"],
    )
    for name in ("trace_cost_usd", "llm_calls"):
        assert result["metrics"][name]["value"] is None
        assert result["metrics"][name]["covered"] == 0
        assert result["metrics"][name]["eligible"] == 2
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("copied_only", [False, True])
@pytest.mark.parametrize("missing", [False, True])
def test_readable_zero_step_sources_keep_named_metrics(tmp_path, copied_only, missing):
    """Empty and copied-only sources have zero counts; absent sources do not."""
    for name, steps in (
        (
            "empty",
            [{"source": "agent", "is_copied_context": True}] if copied_only else [],
        ),
        ("used", [{"source": "agent", "tool_calls": [{"function_name": "shell"}]}]),
    ):
        agent = tmp_path / "steps" / name / "agent"
        agent.mkdir(parents=True)
        (agent / "trajectory.json").write_text(json.dumps(document(steps)))
    result = extract_metrics(
        ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, "codex"),
        ["empty", "used"] + (["missing"] if missing else []),
    )
    assert result["step_metrics"] == {
        "empty": {"turns": 0, "tool_calls": 0},
        "used": {"turns": 1, "tool_calls": 1},
    }
    assert result["metrics"]["steps"]["covered"] == 2
    assert result["metrics"]["steps"]["eligible"] == (3 if missing else 2)
    assert result["trace_status"] == ("unavailable" if missing else "available")


def test_an_agy_trial_folded_from_its_stream_reports_its_thinking_tokens(tmp_path):
    """A one-step sealed trace is folded from `agent/antigravity-cli.txt`, and the
    `thinking_tokens` its usage names become the trial's reasoning count."""
    stream = (
        Path(__file__).resolve().parents[3]
        / "packages/ge-core/tests/fixtures/antigravity-cli-stream.jsonl"
    )
    agent = tmp_path / "agent"
    agent.mkdir()
    (agent / "antigravity-cli.txt").write_text(stream.read_text())
    (agent / "trajectory.json").write_text(
        json.dumps(
            {
                "schema_version": "ATIF-v1.7",
                "agent": {"name": "antigravity-cli", "version": "1.4.0"},
                "steps": [{"step_id": 1, "source": "agent", "message": "done"}],
                "final_metrics": {"total_prompt_tokens": 1},
            }
        )
    )
    result = extract_metrics(
        ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, "antigravity-cli")
    )
    assert result is not None
    reasoning = result["metrics"]["reasoning_tokens"]
    assert reasoning["source"] == "ATIF step metrics extra"
    # The stream reports 7,779, the first response's 295 on a step of its own.
    assert reasoning["value"] == 7779


def test_a_fold_budget_refusal_is_not_counted_as_a_native_trace(tmp_path, monkeypatch):
    """A metrics fold over budget returns no metrics and marks the refusal terminal."""
    from ge_api.services import trace_metrics
    from ge_api.services.trial_artifacts import TrajectoryMetricsSource
    from ge_core.storage_stream import TooLarge

    monkeypatch.setattr(
        trace_metrics,
        "read_trajectory_metrics_source",
        lambda *_args, **_kwargs: TrajectoryMetricsSource(
            {"steps": [{"source": "agent", "message": "x"}]}, ()
        ),
    )

    def refuse(*_args, **_kwargs):
        """Refuse the fold as over its output budget."""
        raise TooLarge("display_limit")

    monkeypatch.setattr(trace_metrics, "project_single_step_transcript", refuse)
    extracted = trace_metrics.extract_metrics_result(
        ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, "goose")
    )
    assert extracted.document is None
    assert extracted.terminal_refusal
