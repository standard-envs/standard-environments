import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from harbor.models.agent.context import AgentContext
from harbor.models.trajectories.trajectory import Trajectory

from ge_core.benchmark_agents.atlas import MCPAtlasAgent
from ge_core.benchmark_agents.process import messages_to_atif
from ge_core.harbor.custom_agents import (
    custom_agent_binding,
    custom_agent_source_sha256,
)


class Environment:
    def __init__(self, native=None, cancel=False):
        self.native = native
        self.cancel = cancel
        self.commands = []
        self.uploads = {}

    async def exec(self, command, **kwargs):
        self.commands.append((command, kwargs))
        if " --input " in command and self.cancel:
            raise asyncio.CancelledError
        return SimpleNamespace(return_code=0)

    async def upload_file(self, source, target):
        self.uploads[target] = Path(source).read_text()

    async def download_file(self, source, target):
        if source.endswith("native.json") and self.native:
            Path(target).write_text(json.dumps(self.native))
        else:
            raise FileNotFoundError


def make_agent(tmp_path):
    return MCPAtlasAgent(
        logs_dir=tmp_path,
        model_name="model",
        image="image",
        sandbox_url="http://sandbox",
        extra_env={
            "OPENAI_API_KEY": "private-trial-key",
            "OPENAI_BASE_URL": "http://proxy/v1",
        },
    )


@pytest.mark.asyncio
async def test_transport_cancellation_stops_group_and_preserves_credentials(tmp_path):
    environment = Environment(cancel=True)
    context = AgentContext()
    with pytest.raises(asyncio.CancelledError):
        await make_agent(tmp_path).run("task", environment, context)
    assert context.metadata["model_api_operation"] == "chat_completions"
    assert context.metadata["native_source_sha256"] == custom_agent_source_sha256(
        custom_agent_binding("mcp-atlas-reference")
    )
    assert any(" --cancel " in command for command, _ in environment.commands)
    assert all(
        "private-trial-key" not in value for value in environment.uploads.values()
    )
    assert all(
        "private-trial-key" not in command for command, _ in environment.commands
    )
    assert any(key.endswith("/process_runtime.py") for key in environment.uploads)


@pytest.mark.asyncio
async def test_transport_keeps_failure_artifacts_and_does_not_invent_usage(tmp_path):
    environment = Environment(
        {"status": "error", "messages": [{"role": "user", "content": "task"}]}
    )
    context = AgentContext()
    with pytest.raises(RuntimeError, match="status=error"):
        await make_agent(tmp_path).run("task", environment, context)
    assert context.n_input_tokens is None
    assert (tmp_path / "trajectory.json").exists()
    assert (tmp_path / "native.json").exists()


def test_atif_retains_multiple_call_outcomes_and_unknown_observation():
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "first", "function": {"name": "read", "arguments": "{}"}},
                {"id": "second", "function": {"name": "write", "arguments": "broken"}},
            ],
        },
        {"role": "tool", "tool_call_id": "second", "content": "failed"},
        {"role": "tool", "tool_call_id": "first", "content": "value"},
        {"role": "tool", "tool_call_id": "discarded", "content": "retained"},
    ]
    trajectory = Trajectory.model_validate(
        messages_to_atif(
            messages, name="test", model="model", revision="pinned", session="session"
        )
    )
    assert [
        result.source_call_id for result in trajectory.steps[0].observation.results
    ] == ["second", "first"]
    assert trajectory.steps[0].tool_calls[1].extra == {"native_arguments": "broken"}
    assert trajectory.steps[1].observation.results[0].source_call_id is None


def test_real_runtime_cancellation_flushes_error_and_stops_child(tmp_path):
    from ge_core.benchmark_agents import process_runtime

    # Execute the real shared lifecycle with a sleeping child process. The
    # cancel command must address only the matching output-directory process.
    code = """
import asyncio, sys
from process_runtime import main
async def execute(payload, runtime):
    child = await asyncio.create_subprocess_exec(
        sys.executable, '-c', 'import time; time.sleep(90)')
    runtime.write('child.json', {'pid': child.pid})
    await child.wait()
    return {'status': 'completed'}
raise SystemExit(main(execute, []))
"""
    input_path = tmp_path / "input.json"
    input_path.write_text("{}")
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(Path(process_runtime.__file__).parent),
    }
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            code,
            "--input",
            str(input_path),
            "--output-dir",
            str(tmp_path),
            "--timeout",
            "30",
        ],
        env=env,
    )
    try:
        deadline = time.monotonic() + 5
        while not (tmp_path / "child.json").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (tmp_path / "child.json").exists()
        subprocess.run(
            [
                sys.executable,
                "-c",
                "from process_runtime import cancel; import sys; cancel(sys.argv[1])",
                str(tmp_path),
            ],
            env=env,
            check=True,
            timeout=10,
        )
        assert process.wait(timeout=5) == 130
        assert (
            json.loads((tmp_path / "native.json").read_text())["status"] == "cancelled"
        )
        assert not (tmp_path / "runtime.pid").exists()
        child_pid = json.loads((tmp_path / "child.json").read_text())["pid"]
        stat = Path(f"/proc/{child_pid}/stat")
        assert not stat.exists() or stat.read_text().split()[2] == "Z"
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
