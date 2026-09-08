import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ge_core.benchmark_agents.osworld import predict_and_step


@pytest.mark.parametrize("terminal", ["DONE", "FAIL"])
def test_batch_preserves_actions_delay_and_terminal_semantics(terminal):
    click = {"action_type": "CLICK", "x": 17, "y": 29}
    actions = [click, "WAIT", terminal, "unreachable"]
    initial = {"screenshot": b"initial", "accessibility_tree": "native tree"}
    events = []
    records = []

    def predict(instruction, observation):
        assert instruction == "task instruction"
        assert observation is initial
        return "native response", actions

    def step(action, delay):
        events.append((action, delay))
        return {"screenshot": b"after"}, 0.0, action == terminal, {"native": True}

    result = predict_and_step(
        SimpleNamespace(predict=predict),
        SimpleNamespace(step=step),
        "task instruction",
        initial,
        sleep_after_execution=2.5,
        record_action=lambda **record: records.append(record),
    )
    assert events == [(click, 2.5), ("WAIT", 2.5), (terminal, 2.5)]
    assert len(records) == 3
    assert result.done and result.actions_executed == 3
    assert not result.needs_user_response
    assert records[-1]["info"] == {"native": True}


def test_empty_actions_request_user_simulation_instead_of_completion():
    obs = {"screenshot": b"native"}
    result = predict_and_step(
        SimpleNamespace(predict=lambda *_: ("Which document?", [])),
        object(),
        "task",
        obs,
        sleep_after_execution=0,
        record_action=lambda **_: None,
    )
    assert result.needs_user_response and not result.done
    assert result.observation is obs and result.actions_executed == 0


def test_desktop_failure_propagates_after_previous_actions_are_recorded():
    records = []

    def step(action, delay):
        if action == "FAIL_RPC":
            raise ConnectionError("desktop disconnected")
        return {}, 0, False, {}

    with pytest.raises(ConnectionError, match="disconnected"):
        predict_and_step(
            SimpleNamespace(predict=lambda *_: ("native", ["WAIT", "FAIL_RPC"])),
            SimpleNamespace(step=step),
            "task",
            {},
            sleep_after_execution=1,
            record_action=lambda **record: records.append(record),
        )
    assert [item["action"] for item in records] == ["WAIT"]


NATIVE_PROBE = r"""
import importlib.util, sys
from types import SimpleNamespace
from mm_agents.agent import PromptAgent

spec = importlib.util.spec_from_file_location("bridge", sys.argv[1])
bridge = importlib.util.module_from_spec(spec)
sys.modules["bridge"] = bridge
spec.loader.exec_module(bridge)
# The pinned computer_13 prompt has unescaped JSON braces; record this native
# failure rather than silently changing upstream prompt semantics.
try:
    PromptAgent(model="gpt-4o", action_space="computer_13",
        observation_type="screenshot")
except KeyError as exc:
    assert "action_type" in str(exc), exc
else:
    raise AssertionError("Reassess pinned computer_13 initialization blocker")
agent = PromptAgent(model="gpt-4o", action_space="pyautogui",
    observation_type="screenshot")
agent.reset()
replies = iter([
    '```python\npyautogui.click(17, 29)\n```\n'
    '```python\npyautogui.write("native")\n```',
    "WAIT", "DONE",
])
# Only the model transport is mocked. Prompt construction, history, reset,
# action parsing and prediction are the real pinned upstream implementation.
agent.call_llm = lambda payload: next(replies)
events = []
records = []
obs = {"screenshot": b"fixture image bytes"}
def step(action, delay):
    events.append((action, delay))
    return obs, 0, action == "DONE", {}
desktop = SimpleNamespace(step=step)
for _ in range(3):
    result = bridge.predict_and_step(agent, desktop, "fixture task", obs,
        sleep_after_execution=0.25, record_action=lambda **item: records.append(item))
    obs = result.observation
assert result.done and len(events) == 4, events
assert events[-2:] == [("WAIT", 0.25), ("DONE", 0.25)]
assert len(agent.actions) == 3 and len(agent.observations) == 3
assert len(records) == 4
agent.reset()
assert agent.actions == [] and agent.observations == [] and agent.thoughts == []
print("native OSWorld PromptAgent prediction/reset/action batch probe passed")
"""


def test_actual_native_prompt_agent_prediction(tmp_path):
    source = os.environ.get("GE_OSWORLD_TEST_SOURCE")
    interpreter = os.environ.get("GE_OSWORLD_TEST_PYTHON")
    if not source or not interpreter:
        pytest.skip(
            "Set GE_OSWORLD_TEST_SOURCE and GE_OSWORLD_TEST_PYTHON for native probe"
        )
    result = subprocess.run(
        [
            interpreter,
            "-c",
            NATIVE_PROBE,
            str(Path(sys.modules[predict_and_step.__module__].__file__)),
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": source},
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
