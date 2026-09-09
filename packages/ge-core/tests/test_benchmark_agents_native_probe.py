"""Opt-in actual upstream-loop tests using an isolated frozen runtime.

Set GE_ARCHIPELAGO_TEST_PYTHON and GE_ARCHIPELAGO_TEST_SOURCE after syncing
upstream's frozen lock into a temporary directory. Only transports are mocked;
the runner, loops, finalization, truncation and error handling are native.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

from ge_core.benchmark_agents import archipelago_runner

PROBE = r"""
import argparse, asyncio, importlib, importlib.util, json, sys
from pathlib import Path
from litellm import ModelResponse
from mcp.types import CallToolResult, TextContent

runner_path, directory, variant, max_steps = sys.argv[1:]
sys.path.insert(0, str(Path(runner_path).parent))
module = importlib.import_module("runner.agents." + variant + ".main")
calls = 0
mode = max_steps

class Client:
    def __init__(self, *args, **kwargs):
        self.session = self
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        pass

async def tools(*args, **kwargs):
    return [{"type": "function", "function": {
        "name": "echo", "description": "fixture",
        "parameters": {"type": "object", "properties": {}}}}]

async def tool(*args, **kwargs):
    call = args[1]
    if mode in ("recovery", "recovery_exhausted"):
        assert call.id not in ("rejected", "deferred")
    if call.id == "bad":
        raise RuntimeError("fixture tool failure")
    return CallToolResult(content=[TextContent(type="text", text="x" * 2000)])

async def completion(*args, **kwargs):
    global calls
    calls += 1
    if mode == "timeout":
        await asyncio.sleep(20)
    message = {"role": "assistant", "content": "done"}
    if variant == "react_toolbelt_agent":
        message["tool_calls"] = [{"id": "final", "type": "function", "function": {
            "name": "final_answer",
            "arguments": json.dumps({"answer": "done", "status": "completed"})}}]
    elif variant != "singleshot_agent" and calls == 1:
        message["tool_calls"] = [{"id": identity, "type": "function",
            "function": {"name": "echo", "arguments": "{}"}}
            for identity in ("good", "bad")]
    elif mode in ("empty_length", "empty_stop", "blank_stop", "literal_no_content"):
        endings = {"empty_length": None, "empty_stop": None,
                   "blank_stop": "   ", "literal_no_content": "No content"}
        message["content"] = endings[mode]
    if mode in ("recovery", "recovery_exhausted", "recovery_disabled"):
        if calls == 1 or mode == "recovery_exhausted":
            message["tool_calls"] = [{"id": "rejected", "type": "function",
                "function": {"name": "echo", "arguments": '{"broken":'}},
                {"id": "deferred", "type": "function",
                 "function": {"name": "echo", "arguments": "{}"}}]
        elif calls == 2 and mode == "recovery":
            message["tool_calls"] = [{"id": "good", "type": "function",
                "function": {"name": "echo", "arguments": "{}"}}]
    return ModelResponse(model="openai/gpt-4o", choices=[{
        "index": 0, "message": message,
        "finish_reason": "tool_calls" if message.get("tool_calls") else
                         "length" if mode == "empty_length" else "stop"}],
        usage={"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14})

async def responses(*args, **kwargs):
    if mode == "delivery_empty_response":
        return {"output": [], "usage": {"input_tokens": 10, "output_tokens": 0}}
    return {"output": [{"type": "message", "content": [
        {"type": "output_text", "text": "done"}]}],
        "usage": {"input_tokens": 10, "output_tokens": 4}}

module.FastMCPClient = Client
module.load_mcp_tools = tools
module.call_openai_tool = tool
module.generate_response = completion
module.call_responses_api = responses
initial = [{"role": "user", "content": "task"}]
if max_steps == "resum":
    resum = importlib.import_module("runner.agents.react_toolbelt_agent.resum")
    resum.get_model_info = lambda model: {"max_input_tokens": 100}
    async def summary(*args, **kwargs):
        return ModelResponse(model="openai/gpt-4o", choices=[{
            "index": 0, "message": {"role": "assistant",
            "content": "Compressed fixture history"}, "finish_reason": "stop"}])
    resum.generate_response = summary
    initial = [{"role": "user", "content": "Long prior fixture context " * 100}
               for _ in range(12)]
    max_steps = "3"
if mode in ("timeout", "empty_length", "empty_stop", "blank_stop",
            "literal_no_content", "recovery", "recovery_exhausted",
            "recovery_disabled"):
    max_steps = "3"
if mode.startswith("delivery_"):
    max_steps = "1" if mode == "delivery_failed" else "3"
payload = {"trajectory_id": "fixture", "initial_messages": initial,
    "mcp_gateway_url": "http://fixture.invalid/mcp", "mcp_gateway_auth_token": None,
    "orchestrator_model": "openai/gpt-4o", "orchestrator_extra_args": {},
    "agent_config_values": {"max_steps": int(max_steps), "max_output_chars": 60}}
payload["tool_call_recovery"] = mode in ("recovery", "recovery_exhausted")
path = Path(directory)
path.mkdir(exist_ok=True)
if mode.startswith("delivery_"):
    answer = path / "answer.md"
    payload["final_answer_path"] = str(answer)
    if mode == "delivery_empty":
        answer.touch()
    elif mode == "delivery_existing":
        answer.write_text("agent-authored answer")
    elif mode == "delivery_symlink":
        target = path / "protected.md"
        target.write_text("leave me alone")
        answer.symlink_to(target)
(path / "input.json").write_text(json.dumps(payload))
spec = importlib.util.spec_from_file_location("ge_native_runner", runner_path)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
exit_code = asyncio.run(runner.execute(argparse.Namespace(
    input=str(path / "input.json"), output_dir=directory,
    variant=variant, timeout=0.02 if mode == "timeout" else 10)))
print(json.dumps({"exit_code": exit_code, "calls": calls}))
"""


def test_empty_responses_output_does_not_deliver_the_logging_placeholder(tmp_path):
    python = os.environ.get("GE_ARCHIPELAGO_TEST_PYTHON")
    source = os.environ.get("GE_ARCHIPELAGO_TEST_SOURCE")
    if not python or not source:
        pytest.skip("requires an isolated frozen Archipelago runtime")
    result = subprocess.run(
        [
            python,
            "-c",
            PROBE,
            str(Path(archipelago_runner.__file__)),
            str(tmp_path),
            "responses_agent",
            "delivery_empty_response",
        ],
        env={**os.environ, "PYTHONPATH": source},
        capture_output=True,
        text=True,
        timeout=45,
        check=True,
    )
    assert json.loads(result.stdout)["exit_code"] == 1
    native = json.loads((tmp_path / "native.json").read_text())
    assert native["status"] == "completed"
    assert native["runtime_status"] == "delivery_error"
    assert native["usage"]["prompt_tokens"] == 10
    answer = tmp_path / "answer.md"
    assert not answer.exists() or not answer.read_bytes()


@pytest.mark.parametrize(
    "mode,expected,exit_code",
    [
        ("delivery_new", "done", 0),
        ("delivery_empty", "done", 0),
        ("delivery_existing", "agent-authored answer", 0),
        ("delivery_failed", None, 1),
        ("delivery_symlink", "leave me alone", 1),
    ],
)
def test_native_answer_delivery_is_explicit_and_preserves_existing_output(
    tmp_path, mode, expected, exit_code
):
    python = os.environ.get("GE_ARCHIPELAGO_TEST_PYTHON")
    source = os.environ.get("GE_ARCHIPELAGO_TEST_SOURCE")
    if not python or not source:
        pytest.skip("requires an isolated frozen Archipelago runtime")
    result = subprocess.run(
        [
            python,
            "-c",
            PROBE,
            str(Path(archipelago_runner.__file__)),
            str(tmp_path),
            "loop_truncated_tools_agent",
            mode,
        ],
        env={**os.environ, "PYTHONPATH": source},
        capture_output=True,
        text=True,
        timeout=45,
        check=True,
    )
    assert json.loads(result.stdout)["exit_code"] == exit_code
    native = json.loads((tmp_path / "native.json").read_text())
    answer = tmp_path / "answer.md"
    if expected is None:
        assert not answer.exists()
        assert native["status"] == "failed"
    else:
        assert answer.read_text() == expected
        if mode == "delivery_symlink":
            assert native["runtime_status"] == "delivery_error"
        else:
            assert native["answer_delivery"]["source"] == (
                "existing_file"
                if mode == "delivery_existing"
                else "native_final_answer"
            )
            assert native["answer_delivery"]["bytes"] == len(expected.encode())


@pytest.mark.parametrize("variant", archipelago_runner.VARIANTS)
@pytest.mark.parametrize("delivery", [False, True])
def test_actual_upstream_loop_through_boundary_runner(tmp_path, variant, delivery):
    python = os.environ.get("GE_ARCHIPELAGO_TEST_PYTHON")
    source = os.environ.get("GE_ARCHIPELAGO_TEST_SOURCE")
    if not python or not source:
        pytest.skip("requires an isolated frozen Archipelago runtime")
    result = subprocess.run(
        [
            python,
            "-c",
            PROBE,
            str(Path(archipelago_runner.__file__)),
            str(tmp_path),
            variant,
            "delivery_new" if delivery else "3",
        ],
        env={**os.environ, "PYTHONPATH": source},
        capture_output=True,
        text=True,
        timeout=45,
        check=True,
    )
    native = json.loads((tmp_path / "native.json").read_text())
    assert native["status"] == "completed", native
    assert json.loads(result.stdout)["exit_code"] == 0
    assert native["usage"]["prompt_tokens"] >= 10
    if delivery:
        assert (tmp_path / "answer.md").read_text() == "done"
        assert native["answer_delivery"]["source"] == "native_final_answer"
    else:
        assert not (tmp_path / "answer.md").exists()
        assert "answer_delivery" not in native
    if variant in ("loop_agent", "loop_truncated_tools_agent"):
        messages = [m for m in native["messages"] if m["role"] == "tool"]
        assert len(messages) == 2
        assert "fixture tool failure" in messages[1]["content"]
        if variant == "loop_truncated_tools_agent":
            assert len(messages[0]["content"]) < 2000


def test_actual_loop_step_exhaustion_is_failure(tmp_path):
    python = os.environ.get("GE_ARCHIPELAGO_TEST_PYTHON")
    source = os.environ.get("GE_ARCHIPELAGO_TEST_SOURCE")
    if not python or not source:
        pytest.skip("requires an isolated frozen Archipelago runtime")
    subprocess.run(
        [
            python,
            "-c",
            PROBE,
            str(Path(archipelago_runner.__file__)),
            str(tmp_path),
            "loop_agent",
            "1",
        ],
        env={**os.environ, "PYTHONPATH": source},
        capture_output=True,
        text=True,
        timeout=45,
        check=True,
    )
    native = json.loads((tmp_path / "native.json").read_text())
    assert native["status"] == "failed"


def test_actual_react_resum_trigger_retains_native_history(tmp_path):
    python = os.environ.get("GE_ARCHIPELAGO_TEST_PYTHON")
    source = os.environ.get("GE_ARCHIPELAGO_TEST_SOURCE")
    if not python or not source:
        pytest.skip("requires an isolated frozen Archipelago runtime")
    subprocess.run(
        [
            python,
            "-c",
            PROBE,
            str(Path(archipelago_runner.__file__)),
            str(tmp_path),
            "react_toolbelt_agent",
            "resum",
        ],
        env={**os.environ, "PYTHONPATH": source},
        capture_output=True,
        text=True,
        timeout=45,
        check=True,
    )
    native = json.loads((tmp_path / "native.json").read_text())
    assert native["status"] == "completed"
    assert native["usage"]["compaction_count"] == 1
    assert (
        sum(
            "Long prior fixture context" in str(m.get("content"))
            for m in native["messages"]
        )
        == 12
    )


def test_outer_timeout_is_distinct_even_when_native_catches_cancellation(tmp_path):
    python = os.environ.get("GE_ARCHIPELAGO_TEST_PYTHON")
    source = os.environ.get("GE_ARCHIPELAGO_TEST_SOURCE")
    if not python or not source:
        pytest.skip("requires an isolated frozen Archipelago runtime")
    subprocess.run(
        [
            python,
            "-c",
            PROBE,
            str(Path(archipelago_runner.__file__)),
            str(tmp_path),
            "loop_agent",
            "timeout",
        ],
        env={**os.environ, "PYTHONPATH": source},
        capture_output=True,
        text=True,
        timeout=45,
        check=True,
    )
    native = json.loads((tmp_path / "native.json").read_text())
    assert native["runtime_status"] == "timeout"
    assert native["status"] == "cancelled"


@pytest.mark.parametrize("variant", ["loop_agent", "loop_truncated_tools_agent"])
@pytest.mark.parametrize(
    "mode", ["empty_length", "empty_stop", "blank_stop", "literal_no_content"]
)
def test_empty_terminal_response_does_not_certify_native_completion(
    tmp_path, variant, mode
):
    python = os.environ.get("GE_ARCHIPELAGO_TEST_PYTHON")
    source = os.environ.get("GE_ARCHIPELAGO_TEST_SOURCE")
    if not python or not source:
        pytest.skip("requires an isolated frozen Archipelago runtime")
    result = subprocess.run(
        [
            python,
            "-c",
            PROBE,
            str(Path(archipelago_runner.__file__)),
            str(tmp_path),
            variant,
            mode,
        ],
        env={**os.environ, "PYTHONPATH": source},
        capture_output=True,
        text=True,
        timeout=45,
        check=True,
    )
    native = json.loads((tmp_path / "native.json").read_text())
    assert native["status"] == "completed"
    assert len([m for m in native["messages"] if m["role"] == "tool"]) == 2
    if mode == "literal_no_content":
        assert json.loads(result.stdout)["exit_code"] == 0
        assert native.get("runtime_status") is None
    else:
        assert json.loads(result.stdout)["exit_code"] == 1
        assert native["runtime_status"] == "incomplete"


@pytest.mark.parametrize("variant", ["loop_agent", "loop_truncated_tools_agent"])
@pytest.mark.parametrize(
    "mode", ["recovery", "recovery_exhausted", "recovery_disabled"]
)
def test_native_loop_regenerates_without_executing_rejected_batch(
    tmp_path, variant, mode
):
    python = os.environ.get("GE_ARCHIPELAGO_TEST_PYTHON")
    source = os.environ.get("GE_ARCHIPELAGO_TEST_SOURCE")
    if not python or not source:
        pytest.skip("requires an isolated frozen Archipelago runtime")
    result = subprocess.run(
        [
            python,
            "-c",
            PROBE,
            str(Path(archipelago_runner.__file__)),
            str(tmp_path),
            variant,
            mode,
        ],
        env={**os.environ, "PYTHONPATH": source},
        capture_output=True,
        text=True,
        timeout=45,
        check=True,
    )
    native = json.loads((tmp_path / "native.json").read_text())
    observed_ids = [
        m["tool_call_id"] for m in native["messages"] if m["role"] == "tool"
    ]
    if mode == "recovery_disabled":
        assert observed_ids == ["rejected", "deferred"]
        assert "recovery" not in native
    elif mode == "recovery":
        assert observed_ids == ["good"]
        assert json.loads(result.stdout)["calls"] == 3
        assert native["status"] == "completed"
        assert native["usage"]["prompt_tokens"] == 20
        assert native["recovery"]["discarded_usage"]["prompt_tokens"] == 10
    else:
        assert observed_ids == []
        assert json.loads(result.stdout)["calls"] == 3
        assert json.loads(result.stdout)["exit_code"] == 1
        assert native["status"] == "failed"
        assert native["recovery"]["discarded_usage"]["prompt_tokens"] == 30
