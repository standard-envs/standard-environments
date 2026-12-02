"""Retained evidence pagination, nested provenance and malformed-input behavior."""

import json
import threading
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ge_api.services import task_qa_tools
from ge_api.services.task_qa_tools import PAGE_SIZE, QaTools
from ge_api.services.trial_records import save_trial_records

#: Trajectories Harbor wrote for real runs, one per way a harness records tool failures.
CAPTURED = Path(__file__).resolve().parents[3] / "packages" / "ge-core" / "tests"
CLAUDE_CODE_TRACE = CAPTURED / "fixtures" / "claude-code-2.1.190-trajectory.json"
CODEX_TRACE = CAPTURED / "data" / "codex_live" / "trajectory.json"


@pytest.fixture
def evidence(monkeypatch):
    """Use the production tool projection with a controlled retained artifact."""
    turn = SimpleNamespace(evidence=[])
    tools = QaTools(None, None, None, turn, None)

    async def resolve(args):
        """Isolate pagination; retained_tools exercises real artifact authorization."""
        return object()

    async def not_recorded(args):
        """Read the controlled artifact; row reads have their own tests below."""
        return None

    monkeypatch.setattr(tools, "_trial", resolve)
    monkeypatch.setattr(tools, "_recorded", not_recorded)
    return tools


@pytest.mark.parametrize("method", ["trial_file", "trial_outline"])
@pytest.mark.parametrize(
    "raw", [b"{bad", b"[]", b'{"steps":[null]}', b"\xff", b"[" * 200_000]
)
async def test_malformed_trajectory_is_unavailable_not_a_score(
    evidence, monkeypatch, raw, method
):
    """Bad retained data stays explicit and cannot become a successful empty trace."""
    monkeypatch.setattr("ge_api.services.task_qa_tools._download", lambda *args: raw)
    result = await getattr(evidence, method)(
        {"trial_id": str(uuid4()), "path": "steps/review/agent/trajectory.json"}
    )
    assert "unavailable" in result
    assert "steps" not in result
    assert result["source"]["basis"] == "retrieved"
    assert result["source"]["bytes"] == len(raw)


async def test_nested_trace_pages_preserve_session_step_and_content(
    evidence, monkeypatch
):
    """An oversized child step remains readable without losing its locator."""
    raw = json.dumps(
        {
            "session_id": "child-session",
            "steps": [
                {"step_id": 8, "source": "agent", "message": "x" * 50000},
                {"step_id": 9, "source": "agent", "message": "finished"},
            ],
        }
    ).encode()
    monkeypatch.setattr("ge_api.services.task_qa_tools._download", lambda *args: raw)
    args = {
        "trial_id": str(uuid4()),
        "path": "steps/review/agent/child/trajectory.json",
    }
    first = await evidence.trial_file(args)
    assert first["source"]["session_id"] == "child-session"
    assert first["source"]["step_ids"] == [8]
    assert first["steps"][0]["truncated"] is True
    assert first["next_offset"] == 1
    second = await evidence.trial_file({**args, "offset": first["next_offset"]})
    assert second["steps"][0]["step_id"] == 9
    assert second["next_offset"] is None
    full = await evidence.trial_file({**args, "step_index": 0, "text_offset": 48000})
    assert full["content"].endswith('"}')
    assert full["next_offset"] is None
    assert full["source"]["digest"] == first["source"]["digest"]
    assert full["source"]["path"] == args["path"]


async def _outline(tools, monkeypatch, raw: bytes, **args):
    """Outline *raw* as a retained trajectory, passing any paging arguments through."""
    monkeypatch.setattr("ge_api.services.task_qa_tools._download", lambda *_: raw)
    return await tools.trial_outline(
        {"trial_id": str(uuid4()), "path": "agent/trajectory.json", **args}
    )


async def test_outline_gives_one_row_per_step_with_no_step_text(evidence, monkeypatch):
    """A chat plans its reads from numbers alone, by the index trial_file reads."""
    raw = CLAUDE_CODE_TRACE.read_bytes()
    steps = json.loads(raw)["steps"]

    result = await _outline(evidence, monkeypatch, raw)

    rows = result["steps"]
    assert [row["index"] for row in rows] == list(range(len(steps)))
    assert [row["step_id"] for row in rows] == [step["step_id"] for step in steps]
    assert [row["source"] for row in rows] == [step["source"] for step in steps]
    assert result["steps_total"] == len(steps)
    assert result["next_offset"] is None
    called = next(i for i, step in enumerate(steps) if step.get("tool_calls"))
    assert rows[called]["tool_names"] == [
        call["function_name"] for call in steps[called]["tool_calls"]
    ]
    for count in ("prompt_tokens", "completion_tokens", "cached_tokens"):
        assert rows[called][count] == steps[called]["metrics"][count]
    assert rows[called]["size_chars"] == len(json.dumps(steps[called]))
    written = [
        text
        for step in steps
        for text in (step.get("message"), step.get("reasoning_content"))
        if isinstance(text, str) and len(text) > 40
    ]
    assert written
    assert not any(text in json.dumps(rows) for text in written)


async def test_outline_is_cited_like_the_file_it_read(evidence, monkeypatch):
    """The citation names the exact bytes, session and steps the outline covered."""
    raw = CLAUDE_CODE_TRACE.read_bytes()
    trace = json.loads(raw)

    result = await _outline(evidence, monkeypatch, raw)

    source = result["source"]
    assert source["digest"].startswith("sha256:")
    assert source["session_id"] == trace["session_id"]
    assert source["step_ids"] == [step["step_id"] for step in trace["steps"]]
    assert evidence.turn.evidence == [source]
    assert result["agent"] == trace["agent"]
    assert result["final_metrics"] == trace["final_metrics"]


async def test_outline_counts_failed_tool_calls_by_the_harness_flag(
    evidence, monkeypatch
):
    """Claude Code marks each result, so the outline points at the failing steps."""
    result = await _outline(evidence, monkeypatch, CLAUDE_CODE_TRACE.read_bytes())

    assert [row["index"] for row in result["steps"] if row["tool_errors"]] == [1, 12]
    assert result["steps"][2]["tool_errors"] == 0


async def test_outline_keeps_unrecorded_failures_unknown(evidence, monkeypatch):
    """Codex records no failure flag, so its rows must not read as zero failures."""
    result = await _outline(evidence, monkeypatch, CODEX_TRACE.read_bytes())

    assert {row["tool_errors"] for row in result["steps"]} == {None}


@pytest.mark.parametrize(
    ("extra", "expected"),
    [({"status": "ERROR"}, 1), ({"status": "SUCCESS"}, 0), ({}, None)],
)
async def test_outline_needs_a_recorded_result_to_count_zero(
    evidence, monkeypatch, extra, expected
):
    """Antigravity flags only some results, and an unflagged one is not a success."""
    observation = {"results": [{"source_call_id": "call", "extra": extra}]}
    raw = json.dumps(
        {
            "agent": {"name": "antigravity-cli"},
            "steps": [{"step_id": 1, "source": "agent", "observation": observation}],
        }
    ).encode()

    result = await _outline(evidence, monkeypatch, raw)

    assert result["steps"][0]["tool_errors"] == expected


async def test_outline_gives_a_step_with_no_results_no_count(evidence, monkeypatch):
    """A user message ran no tools, so it has no failure count to report."""
    raw = json.dumps(
        {
            "agent": {"name": "claude-code"},
            "steps": [{"step_id": 1, "source": "user", "message": "start"}],
        }
    ).encode()

    result = await _outline(evidence, monkeypatch, raw)

    assert result["steps"][0]["tool_errors"] is None


async def test_outline_reads_a_json_string_observation(evidence, monkeypatch):
    """Some traces store the observation as a string, which still marks the failure."""
    observation = json.dumps({"results": [{"extra": {"tool_result_is_error": True}}]})
    raw = json.dumps(
        {
            "agent": {"name": "claude-code"},
            "steps": [{"step_id": 1, "source": "agent", "observation": observation}],
        }
    ).encode()

    result = await _outline(evidence, monkeypatch, raw)

    assert result["steps"][0]["tool_errors"] == 1


async def test_outline_survives_an_observation_past_the_structure_budget(
    evidence, monkeypatch
):
    """One hostile step loses only its failure count, and the outline still returns."""
    passed = {"results": [{"extra": {"tool_result_is_error": False}}]}
    raw = json.dumps(
        {
            "agent": {"name": "claude-code"},
            "steps": [
                {"step_id": 1, "source": "agent", "observation": "[" * 100_000},
                {"step_id": 2, "source": "agent", "observation": passed},
            ],
        }
    ).encode()

    result = await _outline(evidence, monkeypatch, raw)

    assert [row["tool_errors"] for row in result["steps"]] == [None, 0]


@pytest.mark.parametrize("name", ["_trajectory", "step_outline"])
async def test_outline_does_its_cpu_work_off_the_event_loop(
    evidence, monkeypatch, name
):
    """Parsing a 32 MiB trace on the loop would stall every other API request."""
    module = "ge_api.services.task_qa_tools"
    real = getattr(task_qa_tools, name)
    threads = []

    def recording(*args):
        """Note the thread this work ran on, then do it."""
        threads.append(threading.current_thread())
        return real(*args)

    monkeypatch.setattr(f"{module}.{name}", recording)
    await _outline(evidence, monkeypatch, CLAUDE_CODE_TRACE.read_bytes())

    assert threads
    assert threading.current_thread() not in threads


async def test_trial_file_parses_off_the_event_loop(evidence, monkeypatch):
    """Both trace readers share one parse, so neither stalls the API."""
    real = task_qa_tools._trajectory
    threads = []

    def recording(raw):
        """Note the thread the parse ran on, then parse."""
        threads.append(threading.current_thread())
        return real(raw)

    monkeypatch.setattr("ge_api.services.task_qa_tools._trajectory", recording)
    monkeypatch.setattr(
        "ge_api.services.task_qa_tools._download",
        lambda *_: CLAUDE_CODE_TRACE.read_bytes(),
    )
    await evidence.trial_file(
        {"trial_id": str(uuid4()), "path": "agent/trajectory.json"}
    )

    assert threads
    assert threading.current_thread() not in threads


async def test_outline_pages_past_a_full_page(evidence, monkeypatch):
    """A long trace pages by index, so each row still addresses its step."""
    raw = json.dumps(
        {
            "steps": [
                {"step_id": number, "source": "agent", "message": "step"}
                for number in range(1, PAGE_SIZE + 2)
            ]
        }
    ).encode()

    first = await _outline(evidence, monkeypatch, raw)
    second = await _outline(evidence, monkeypatch, raw, offset=first["next_offset"])

    assert len(first["steps"]) == PAGE_SIZE
    assert first["next_offset"] == PAGE_SIZE
    assert [row["index"] for row in second["steps"]] == [PAGE_SIZE]
    assert second["next_offset"] is None
    assert second["steps_total"] == PAGE_SIZE + 1


@pytest.fixture
async def retained_tools(client, session, users, tmp_path, api_app):
    """Use a shipped Harbor tree and real trial rows, with no local source files."""
    from test_plugin_inputs import _batch_trial, _reads
    from test_trial_artifacts_api import RUNNER

    from ge_core.ports.identity import Principal, Role

    trial, job, lane_outputs = await _batch_trial(
        session, tmp_path, submitted_by=RUNNER
    )
    turn = SimpleNamespace(context={"job_ids": [str(job.job_id)]}, evidence=[])
    tools = QaTools(
        session,
        Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
        None,
        turn,
        _reads(api_app, lane_outputs),
    )
    return tools, trial












async def _recorded_trial(tools, trial, session):
    """Copy the retained trial into rows, as the worker does at its last step."""
    from datetime import UTC, datetime

    trial.finished_at = datetime(2026, 11, 1, tzinfo=UTC)
    await session.commit()
    saved = await save_trial_records(
        session,
        trial.trial_id,
        secrets=tools.reads.services.secrets,
        storage=tools.reads.artifact_storage,
        original_storage=tools.reads.original_storage,
        lane_output_storage=tools.reads.lane_outputs,
    )
    assert saved is not None and saved["state"] == "available"
















