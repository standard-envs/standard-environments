import asyncio
import importlib
import json
import os
import re
import shutil
import tempfile
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from direct_port_fakes import ScopedEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import TaskOS
from harbor.models.trajectories.trajectory import Trajectory

KNOWN_USAGE = {"prompt_tokens": 7, "completion_tokens": 3}


def _module():
    return importlib.import_module("ge_core.benchmark_agents.apex_swe")


def _response(content: Any, usage: dict[str, int] | None = KNOWN_USAGE):
    response: dict[str, Any] = {"choices": [{"message": {"content": content}}]}
    if usage is not None:
        response["usage"] = deepcopy(usage)
    return response


def _agent(path, **kwargs):
    values = {
        "logs_dir": path,
        "model_name": "openai/test-model",
        "extra_env": {
            "OPENAI_API_KEY": "model-canary",
            "TASK_TOKEN": "task-canary",
        },
    }
    values.update(kwargs)
    return _module().ApexSWEAgent(**values)


def _transcript(path):
    return json.loads((path / "transcript.json").read_text())


def _trajectory(path):
    return Trajectory.model_validate_json((path / "trajectory.json").read_text())


@pytest.fixture
def apex_run(tmp_path, monkeypatch):
    async def run(
        replies,
        *,
        snapshots=("Current Terminal Screen:\n$ ",),
        results=(),
        instruction="repair it",
        agent_kwargs=None,
        enter_error=None,
        execute_error=None,
        snapshot_error=None,
        delayed_exit_code=0,
    ):
        module = _module()
        replies = iter(replies)
        snapshots = iter(snapshots)
        results = iter(results)
        requests: list[dict[str, Any]] = []
        commands: list[str] = []
        lifecycle: list[tuple[str, dict[str, str] | None]] = []
        waits: list[float] = []
        environment = ScopedEnvironment(
            persistent_env={
                "OPENAI_API_KEY": "host-model-canary",
                "HOST_ONLY": "host-value",
            },
            os=TaskOS.LINUX,
        )

        def mark(stage):
            lifecycle.append((stage, environment._merge_env(None)))

        class Terminal:
            def __init__(self, supplied, *, timeout_sec):
                assert supplied is environment
                self.timeout_sec = timeout_sec
                self.running = False
                self.running_command = None
                self.poll_count = 0
                mark("construct")

            async def __aenter__(self):
                mark("enter")
                if enter_error is not None:
                    raise enter_error
                return self

            async def __aexit__(self, *_):
                mark("exit")

                async def cleanup():
                    mark("cleanup")

                await asyncio.create_task(cleanup())

            async def execute(self, command, *, duration=None):
                mark("execute")
                commands.append((command, duration))
                if execute_error is not None:
                    raise execute_error
                result = deepcopy(
                    next(
                        results,
                        {
                            "success": True,
                            "stdout": command,
                            "stderr": "",
                            "exit_code": 0,
                            "terminal_state": command,
                        },
                    )
                )
                if result.get("running") is True:
                    self.running = True
                    self.running_command = command
                return result

            async def snapshot(self):
                mark("snapshot")
                if snapshot_error is not None:
                    raise snapshot_error
                return next(snapshots, "Current Terminal Screen:\n$ ")

            @property
            def has_running_actions(self):
                return self.running

            async def poll_running_actions(self):
                mark("poll")
                if not self.running:
                    return []
                self.poll_count += 1
                if self.poll_count == 1:
                    return []
                self.running = False
                return [self._completed_outcome()]

            async def wait_for_running_actions(self):
                mark("wait")
                if not self.running:
                    return []
                self.running = False
                return [self._completed_outcome()]

            def _completed_outcome(self):
                return {
                    "action": {
                        "tool": "terminal",
                        "command": self.running_command,
                    },
                    "result": {
                        "success": delayed_exit_code == 0,
                        "stdout": None,
                        "stderr": None,
                        "exit_code": delayed_exit_code,
                        "running": False,
                    },
                }

        async def completion(**kwargs):
            requests.append(deepcopy(kwargs))
            assert kwargs["api_key"] == "model-canary"
            value = next(replies)
            if value == "WAIT_FOR_OUTER_TIMEOUT":
                await asyncio.Future()
            if isinstance(value, BaseException):
                raise value
            return deepcopy(value)

        async def sleep(delay):
            waits.append(delay)

        monkeypatch.setattr(module, "ApexTerminal", Terminal)
        monkeypatch.setattr(module.litellm, "acompletion", completion)
        monkeypatch.setattr(module.asyncio, "sleep", sleep)
        agent = _agent(tmp_path, **(agent_kwargs or {}))
        context = AgentContext(metadata={"kept": True})
        error = None
        try:
            with environment.scoped_exec_env(agent.extra_env):
                await agent.run(instruction, environment, context)
        except BaseException as caught:
            error = caught
        return SimpleNamespace(
            agent=agent,
            commands=commands,
            context=context,
            environment=environment,
            error=error,
            lifecycle=lifecycle,
            requests=requests,
            waits=waits,
            transcript=_transcript(tmp_path),
            trajectory=_trajectory(tmp_path),
        )

    return run


async def test_actions_keep_source_precedence_and_raw_evidence(apex_run):
    content = """<tool_use>
{"tool":"todo","action":"add","title":"Inspect"}
</tool_use>
<keystrokes duration="9" timeout="999">first</keystrokes>
<tool_use>
{"tool":"todo","action":"update_status","id":1,"status":"done"}
</tool_use>
<keystrokes duration="0">second</keystrokes>"""
    first_result = {
        "success": True,
        "stdout": "first-output",
        "stderr": "",
        "exit_code": 0,
        "terminal_state": "first-output",
    }
    result = await apex_run(
        [_response(content), _response("<task_complete>true</task_complete>")],
        results=(first_result,),
        agent_kwargs={"agent_config_values": {"todo_tool_enabled": True}},
    )

    assert result.error is None
    assert result.commands == [("first", 9.0), ("second", 0.0)]
    evidence = [
        message
        for message in result.transcript["messages"]
        if "native_action" in message
    ]
    assert [message["native_action"]["tool"] for message in evidence] == [
        "terminal",
        "terminal",
        "todo",
        "todo",
    ]
    assert evidence[0]["native_result"] == first_result
    assistants = [
        message
        for message in result.transcript["messages"]
        if message["role"] == "assistant"
    ]
    assert assistants[0]["native_response"] == _response(content)
    assert "- [done] #1: Inspect" in result.requests[1]["messages"][-1]["content"]
    native = result.trajectory.steps[1].extra["native_fields"]
    assert native["native_response"] == _response(content)
    serialized = json.dumps(result.transcript["messages"])
    assert "tool_call_id" not in serialized and '"tool_calls"' not in serialized


async def test_outer_deadline_cancels_model_and_cleans_terminal(apex_run):
    result = await apex_run(
        ["WAIT_FOR_OUTER_TIMEOUT"],
        agent_kwargs={"agent_config_values": {"timeout": 0.01}},
    )

    assert isinstance(result.error, TimeoutError)
    assert result.transcript["status"] == "error"
    assert [stage for stage, _ in result.lifecycle][-2:] == ["exit", "cleanup"]


async def test_litellm_timeout_is_persisted_as_error(apex_run):
    from litellm.exceptions import Timeout

    failures = [Timeout("request timed out", "test-model", "openai") for _ in range(3)]
    result = await apex_run(failures)

    assert isinstance(result.error, Timeout)
    assert result.transcript["status"] == "error"


async def test_task_environment_masks_model_values_for_full_terminal_lifetime(apex_run):
    result = await apex_run([_response("<task_complete>true</task_complete>")])

    expected = {
        "OPENAI_API_KEY": "",
        "TASK_TOKEN": "task-canary",
        "HOST_ONLY": "host-value",
    }
    assert result.error is None
    assert all(values == expected for _, values in result.lifecycle)
    assert result.environment._merge_env(None) == {
        "OPENAI_API_KEY": "host-model-canary",
        "HOST_ONLY": "host-value",
    }
    assert result.agent.extra_env["OPENAI_API_KEY"] == "model-canary"


async def test_completion_does_not_take_unused_terminal_snapshot(apex_run):
    result = await apex_run(
        [_response("<task_complete>true</task_complete>")],
        snapshot_error=RuntimeError("must not snapshot"),
    )

    assert result.error is None
    assert "snapshot" not in [stage for stage, _ in result.lifecycle]


async def test_malformed_terminal_action_is_recorded_for_recovery(apex_run):
    result = await apex_run(
        [
            _response('<tool_use>{"tool":"terminal"}</tool_use>'),
            _response("<task_complete>true</task_complete>"),
        ]
    )

    assert result.error is None
    evidence = next(
        message
        for message in result.transcript["messages"]
        if "native_action" in message
    )
    assert evidence["native_result"]["success"] is False


def test_the_runs_sampling_replaces_the_built_in_temperature(tmp_path):
    """The run's values beat the source 0.1 and a configured value, except where the
    policy forces 1."""
    assert _agent(tmp_path).orchestrator_extra_args["temperature"] == 0.1
    run = _agent(tmp_path, sampling_temperature=0.6, sampling_top_p=0.95)
    assert run.orchestrator_extra_args["temperature"] == 0.6
    assert run.orchestrator_extra_args["top_p"] == 0.95
    configured = _agent(
        tmp_path,
        sampling_temperature=0.6,
        orchestrator_extra_args={"temperature": 0.2},
    )
    assert configured.orchestrator_extra_args["temperature"] == 0.6
    # A model that only accepts temperature 1 keeps it.
    fixed = _agent(tmp_path, model_name="openai/gpt-5.4", sampling_temperature=0.6)
    assert fixed.orchestrator_extra_args["temperature"] == 1.0


def test_provider_prefixed_model_defaults_and_context_limits():
    from ge_core.benchmark_agents.apex_swe_model import context_limit, request_options

    assert request_options("openai/gpt-5.4", {})["reasoning_effort"] == "high"
    assert request_options("openai/gpt-5.4", {})["temperature"] == 1.0
    assert context_limit("openai/gpt-5.4") == 272_000
    assert context_limit("openrouter/openai/gpt-5.4") == 272_000
    assert context_limit("google/gemini-3.1-pro-preview") == 1_000_000
    assert request_options("openai/gpt-5.4", {"temperature": 0.1})["temperature"] == 1.0
    anthropic = request_options("anthropic/claude-sonnet-4-6", {})
    assert anthropic["max_tokens"] > anthropic["thinking"]["budget_tokens"]
    with pytest.raises(ValueError, match="thinking budget"):
        request_options(
            "anthropic/claude-sonnet-4-6",
            {"reasoning_effort": "high", "max_tokens": 8192},
        )


def test_history_budget_includes_fixed_request_and_trims(monkeypatch):
    from ge_core.benchmark_agents import apex_swe_model

    monkeypatch.setattr(
        apex_swe_model,
        "count_history",
        lambda model, messages: sum(message["tokens"] for message in messages),
    )
    history = [
        {"role": "user", "tokens": 20},
        {"role": "assistant", "tokens": 20},
        {"role": "user", "tokens": 20},
        {"role": "assistant", "tokens": 20},
    ]

    assert (
        apex_swe_model.prepare_history("model", history, 100, fixed=[{"tokens": 20}])
        == history[-2:]
    )
    with pytest.raises(RuntimeError, match="fixed request"):
        apex_swe_model.prepare_history("model", history, 100, fixed=[{"tokens": 91}])


def test_history_trimming_keeps_complete_turns(monkeypatch):
    from ge_core.benchmark_agents import apex_swe_model

    monkeypatch.setattr(
        apex_swe_model,
        "count_history",
        lambda model, messages: sum(message.get("tokens", 0) for message in messages),
    )
    history = [
        {"role": "user", "tokens": 20},
        {"role": "assistant", "tokens": 20},
        {"role": "user", "tokens": 20},
        {"role": "assistant", "tokens": 20},
    ]

    retained = apex_swe_model.prepare_history(
        "model", history, 100, fixed=[{"tokens": 20}]
    )

    assert [message["role"] for message in retained] == ["user", "assistant"]


def test_history_fallback_counts_unicode_bytes(monkeypatch):
    from ge_core.benchmark_agents import apex_swe_model

    def fail(**kwargs):
        raise RuntimeError("no tokenizer")

    monkeypatch.setattr(apex_swe_model.litellm.utils, "token_counter", fail)
    ascii_count = apex_swe_model.count_history(
        "unknown", [{"role": "user", "content": "a" * 40}]
    )
    unicode_count = apex_swe_model.count_history(
        "unknown", [{"role": "user", "content": "😀" * 40}]
    )

    assert ascii_count >= 40
    assert unicode_count >= 160


def test_prompt_keeps_literal_newline_escapes_and_has_no_heredoc():
    from ge_core.benchmark_agents.apex_swe_policy import initial_prompt

    prompt = initial_prompt("work", todo_enabled=False)
    assert "printf '%s\\n'" in prompt
    assert "python3 <<" not in prompt


async def test_terminal_reports_actual_exit_status(monkeypatch):
    from ge_core.benchmark_agents.apex_terminal import ApexTerminal

    terminal = ApexTerminal(SimpleNamespace())
    terminal._entered = True
    operations = []

    async def checked(command, *, timeout_sec, operation, failure=None):
        operations.append((operation, command))
        if operation == "capture private terminal pane":
            return "command failed"
        if operation == "read terminal exit status":
            return "status=7\n"
        return ""

    monkeypatch.setattr(terminal, "_checked_exec", checked)
    result = await terminal.execute("false")

    assert result["success"] is False
    assert result["exit_code"] == 7
    assert result["stderr"] is None
    staged = next(
        command
        for operation, command in operations
        if operation == "stage terminal command"
    )
    assert "__ge_apex_status=$?" in staged
    assert "eval --" in staged
    assert "false\\n__ge_apex_status" not in staged


async def test_first_terminal_snapshot_uses_bounded_current_capture(monkeypatch):
    from ge_core.benchmark_agents.apex_terminal import ApexTerminal

    terminal = ApexTerminal(SimpleNamespace())
    terminal._entered = True
    captures = []

    async def capture(*, entire):
        captures.append(entire)
        return "old output\n$ "

    monkeypatch.setattr(terminal, "_capture", capture)

    assert await terminal.snapshot() == "Current Terminal Screen:\nold output\n$ "
    assert captures == [True]


async def test_terminal_reports_delayed_exit_status(monkeypatch):
    from ge_core.benchmark_agents.apex_terminal import ApexTerminal

    terminal = ApexTerminal(SimpleNamespace())
    terminal._entered = True
    terminal._pending_actions = {
        "status-name": {"tool": "terminal", "command": "false"}
    }

    async def checked(command, *, timeout_sec, operation, failure=None):
        assert operation == "check terminal command status"
        return "status-name=7\n"

    monkeypatch.setattr(terminal, "_checked_exec", checked)

    assert await terminal.poll_running_actions() == [
        {
            "action": {"tool": "terminal", "command": "false"},
            "result": {
                "success": False,
                "stdout": None,
                "stderr": None,
                "exit_code": 7,
                "running": False,
            },
        }
    ]
    assert terminal.has_running_actions is False


@pytest.mark.parametrize(
    ("duration", "signals", "hangs"), [(1, 2, False), (0, 2, True), (None, 1, False)]
)
async def test_duration_bounded_command_signals_a_second_durable_token(
    monkeypatch, duration, signals, hangs
):
    """A duration adds a second signal, on a token only the final wait reads."""
    from ge_core.benchmark_agents.apex_terminal import ApexTerminal

    terminal = ApexTerminal(SimpleNamespace())
    terminal._entered = True
    staged = []

    async def checked(command, *, timeout_sec, operation, failure=None):
        """Record the staged command, and hang the completion wait if the case says."""
        if operation == "stage terminal command":
            staged.append(command)
        if hangs and operation == "wait for terminal completion":
            await asyncio.Event().wait()
        return "status=0\n" if operation == "read terminal exit status" else ""

    monkeypatch.setattr(terminal, "_checked_exec", checked)
    await terminal.execute("true", duration=duration)

    tokens = re.findall(r"wait-for -S (\S+)", staged[0])
    status_name = re.search(r"set-environment -g (\S+)", staged[0]).group(1)
    assert len(tokens) == signals
    if duration is not None:
        assert tokens[1] == ApexTerminal._durable_token(status_name)
        assert tokens[0] != tokens[1]


class _LocalShell:
    """Run Harbor-style exec commands in a local bash, as buffered exec does."""

    def __init__(self, tmux_dir: str) -> None:
        """Give tmux its own socket folder, and track each process this shell starts."""
        self.env = {**os.environ, "TMUX_TMPDIR": tmux_dir}
        self.processes: list[Any] = []

    async def exec(self, *, command: str, timeout_sec: float) -> SimpleNamespace:
        """Await one command; a cancelled await leaves its process running."""
        process = await asyncio.create_subprocess_exec(
            "bash",
            "-c",
            command,
            env=self.env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self.processes.append(process)
        stdout, stderr = await process.communicate()
        return SimpleNamespace(
            stdout=stdout.decode(),
            stderr=stderr.decode(),
            return_code=process.returncode,
        )


@pytest.mark.skipif(shutil.which("tmux") is None, reason="needs a tmux binary")
async def test_final_wait_returns_on_durable_signal_with_real_tmux(monkeypatch):
    """Two expired commands end the final wait on their signals, with no timed sleep."""
    from ge_core.benchmark_agents import apex_terminal

    sleeps = []
    real_sleep = asyncio.sleep

    async def counted_sleep(delay, *args, **kwargs):
        """Record each delay, then sleep as asyncio does."""
        sleeps.append(delay)
        return await real_sleep(delay, *args, **kwargs)

    async def no_capture(*, entire):
        """Skip the pane capture, which stages a file under /tmp."""
        return ""

    with tempfile.TemporaryDirectory(
        prefix="ge-tmux-", dir=Path.home() / ".cache"
    ) as directory:
        shell = _LocalShell(directory)
        terminal = apex_terminal.ApexTerminal(shell, timeout_sec=10)
        terminal._tmux_path = shutil.which("tmux") or "tmux"
        terminal._entered = terminal._started = terminal._server_may_exist = True
        monkeypatch.setattr(terminal, "_capture", no_capture)
        try:
            await terminal._checked_exec(
                terminal._tmux(
                    *("-f", "/dev/null", "new-session", "-d", "-x", "160", "-y", "40"),
                    *("-s", apex_terminal.SESSION_NAME, "bash"),
                ),
                timeout_sec=10,
                operation="start private tmux server",
            )
            # Each foreground wait-for client outlives its expired duration.
            first = await terminal.execute("(sleep 0.6; exit 3)", duration=0.1)
            second = await terminal.execute("(sleep 0.6; exit 4)", duration=0.1)
            assert first["running"] and second["running"]
            # tmux keeps a signal sent before any waiter exists. On 3.8 a command done
            # 1.5 s before the final wait made it return in 0.02 s, so that order needs
            # no case of its own; this one covers a waiter that is already attached.
            monkeypatch.setattr(asyncio, "sleep", counted_sleep)
            outcomes = await terminal.wait_for_running_actions()
            monkeypatch.setattr(asyncio, "sleep", real_sleep)
            codes = sorted(outcome["result"]["exit_code"] for outcome in outcomes)
            assert codes == [3, 4]
            assert not terminal.has_running_actions
            assert [delay for delay in sleeps if delay] == []
        finally:
            monkeypatch.setattr(asyncio, "sleep", real_sleep)
            await terminal._cleanup_copied()
            await asyncio.wait_for(
                asyncio.gather(*(process.wait() for process in shell.processes)), 10
            )


async def test_final_wait_times_out_at_the_tool_deadline(monkeypatch):
    """A final wait that never returns ends at the tool deadline, actions kept."""
    from ge_core.benchmark_agents.apex_terminal import ApexTerminal

    terminal = ApexTerminal(SimpleNamespace(), timeout_sec=0.05)
    terminal._entered = True
    terminal._pending_actions = {
        "status-name": {"tool": "terminal", "command": "sleep 99"}
    }

    async def checked(command, *, timeout_sec, operation, failure=None):
        """Never return, so the final wait runs into its deadline."""
        await asyncio.Event().wait()

    monkeypatch.setattr(terminal, "_checked_exec", checked)

    with pytest.raises(TimeoutError):
        await terminal.wait_for_running_actions()
    assert terminal.has_running_actions


async def test_final_wait_rejects_a_return_that_left_an_action_pending(monkeypatch):
    """A lone wait client exits 0 when tmux dies, so a missing status must raise."""
    from ge_core.benchmark_agents.apex_terminal import ApexTerminal, ApexTerminalError

    terminal = ApexTerminal(SimpleNamespace(), timeout_sec=1)
    terminal._entered = True
    terminal._pending_actions = {
        "status-name": {"tool": "terminal", "command": "sleep 99"}
    }

    async def checked(command, *, timeout_sec, operation, failure=None):
        """Return as real tmux does with its server gone: no output, status 0."""
        return ""

    monkeypatch.setattr(terminal, "_checked_exec", checked)

    with pytest.raises(ApexTerminalError, match="ended before its commands finished"):
        await terminal.wait_for_running_actions()
    assert terminal.has_running_actions


def test_bash_fence_is_only_an_action_fallback():
    from ge_core.benchmark_agents.apex_swe_policy import parse_actions

    content = """<keystrokes>echo primary</keystrokes>
```bash
echo duplicate
```"""

    assert parse_actions(content) == [{"tool": "terminal", "command": "echo primary"}]


def test_malformed_keystroke_tags_are_scanned_without_regex_backtracking():
    from ge_core.benchmark_agents.apex_swe_policy import parse_actions

    assert parse_actions("<keystrokes" * 20_000) == []


async def test_action_results_feed_next_turn_and_running_action_defers_completion(
    apex_run,
):
    running = {
        "success": True,
        "stdout": "still working",
        "stderr": None,
        "exit_code": None,
        "running": True,
        "terminal_state": "still working",
    }
    result = await apex_run(
        [
            _response(
                '<keystrokes duration="0">long-task</keystrokes>'
                "<task_complete>true</task_complete>"
            ),
            _response("<task_complete>true</task_complete>"),
        ],
        results=(running,),
    )

    assert result.error is None
    assert len(result.requests) == 2
    followup = result.requests[1]["messages"][-1]["content"]
    assert "repair it" not in followup
    assert "ACTION RESULTS" in followup
    assert "still working" in followup


async def test_delayed_failed_action_is_reported_before_completion(apex_run):
    running = {
        "success": True,
        "stdout": "",
        "stderr": None,
        "exit_code": None,
        "running": True,
        "terminal_state": "",
    }
    result = await apex_run(
        [
            _response(
                '<keystrokes duration="0">false</keystrokes>'
                "<task_complete>true</task_complete>"
            ),
            _response("<task_complete>true</task_complete>"),
            _response("<task_complete>true</task_complete>"),
        ],
        results=(running,),
        delayed_exit_code=7,
    )

    assert result.error is None
    assert len(result.requests) == 3
    assert '"exit_code": 7' in result.requests[2]["messages"][-1]["content"]


async def test_failed_action_defers_completion(apex_run):
    failed = {
        "success": False,
        "stdout": "",
        "stderr": None,
        "exit_code": 1,
        "terminal_state": "",
    }
    result = await apex_run(
        [
            _response(
                "<keystrokes>false</keystrokes><task_complete>true</task_complete>"
            ),
            _response("<task_complete>true</task_complete>"),
        ],
        results=(failed,),
    )

    assert result.error is None
    assert len(result.requests) == 2
    assert '"success": false' in result.requests[1]["messages"][-1]["content"]


async def test_final_step_waits_for_running_action(apex_run):
    running = {
        "success": True,
        "stdout": "",
        "stderr": None,
        "exit_code": None,
        "running": True,
        "terminal_state": "",
    }
    result = await apex_run(
        [
            _response(
                '<keystrokes duration="0">finish</keystrokes>'
                "<task_complete>true</task_complete>"
            )
        ],
        results=(running,),
        agent_kwargs={"agent_config_values": {"max_steps": 1}},
    )

    assert result.error is None
    assert "wait" in [stage for stage, _ in result.lifecycle]


async def test_output_budget_is_reserved_from_history(apex_run, monkeypatch):
    module = _module()
    limits = []

    monkeypatch.setattr(module, "context_limit", lambda model: 100)

    def prepare(model, history, limit, *, fixed):
        limits.append(limit)
        return history

    monkeypatch.setattr(module, "prepare_history", prepare)
    result = await apex_run(
        [_response("<task_complete>true</task_complete>")],
        agent_kwargs={"orchestrator_extra_args": {"max_tokens": 25}},
    )

    assert result.error is None
    assert limits == [75]


async def test_terminal_pins_tmux_path_and_caps_capture_transport():
    from ge_core.benchmark_agents.apex_terminal import ApexTerminal

    commands = []

    class Environment:
        async def exec(self, *, command, timeout_sec):
            commands.append(command)
            located = {
                "command -v tmux": "/usr/bin/tmux\n",
                "command -v tail": "/usr/bin/tail\n",
                "command -v rm": "/usr/bin/rm\n",
            }
            output = located.get(command, "")
            return SimpleNamespace(stdout=output, stderr="", return_code=0)

    async with ApexTerminal(Environment()) as terminal:
        await terminal.snapshot()

    assert terminal._tmux_path == "/usr/bin/tmux"
    assert any(
        "capture-pane" in command and "tail -c" in command for command in commands
    )
    assert all(
        command == "command -v tmux"
        or "tmux" not in command
        or "/usr/bin/tmux" in command
        for command in commands
    )


def test_native_response_does_not_dump_whole_models():
    module = _module()

    class FieldObject(SimpleNamespace):
        def model_dump(self, **kwargs):
            raise AssertionError("must project fields before serialization")

    response = FieldObject(
        choices=[FieldObject(message=FieldObject(content="done"))],
        usage=FieldObject(prompt_tokens=1, completion_tokens=2),
    )

    assert module.ApexSWEAgent._bounded_native_response(response) == {
        "usage": {"prompt_tokens": 1, "completion_tokens": 2},
        "choices": [{"message": {"content": "done"}}],
    }


def test_native_response_obeys_aggregate_transcript_limit(monkeypatch):
    module = _module()
    monkeypatch.setattr(module, "MAX_TRANSCRIPT_BYTES", 100)

    with pytest.raises(ValueError, match="transcript exceeds"):
        module.ApexSWEAgent._record_response(
            module._Transcript([{"role": "user", "content": "x" * 80}]),
            _response("done"),
        )


def test_transcript_quota_serializes_only_new_entries(monkeypatch):
    module = _module()
    transcript = module._Transcript()
    original = module.json.dumps
    serialized = []

    def dumps(value, **kwargs):
        serialized.append(value)
        return original(value, **kwargs)

    monkeypatch.setattr(module.json, "dumps", dumps)
    transcript.append({"role": "user", "content": "first"})
    transcript.append({"role": "assistant", "content": "second"})

    assert serialized == [transcript[0], transcript[1]]


def test_native_response_retains_only_first_choice():
    module = _module()
    response = _response("done")
    response["choices"].append(
        {"message": {"content": "x" * (module.MAX_NATIVE_RESPONSE_BYTES * 2)}}
    )

    bounded = module.ApexSWEAgent._bounded_native_response(response)

    assert bounded == _response("done")
