"""The browser and retained-artifact extractor share the tool and shell-program contract."""

import json
from pathlib import Path

import pytest
import ra_metrics
import ra_tool_usage

CASES = json.loads((Path(__file__).parent / "fixtures/tool_usage.json").read_text())


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["name"])
def test_tool_usage_contract(case):
    """Code-mode wrappers count the tools they call, and shell tools count their program."""
    assert ra_tool_usage.usage(case["calls"]) == case["expected"]


def test_deeply_nested_command_array_cannot_abort_the_report():
    """A trace cannot exhaust the stack: a command array holds strings only, never nested arrays."""
    call = {"function_name": "exec", "arguments": {"input": "tools.exec_command({cmd:" + "[" * 50000 + "})"}}
    assert ra_tool_usage.usage([call]) == {"tools": {"exec_command": 1}, "commands": {}}


def test_extract_reports_unwrapped_tools_and_shell_programs():
    """A Codex trace reports exec_command and its programs in `inner_tools` and `commands`.

    `tool_calls` and `tools` keep the version-1 unit: recorded call objects."""
    case = CASES[0]
    found = ra_metrics.extract({}, {"steps": [{"source": "agent", "tool_calls": case["calls"]}]})
    assert found["inner_tools"] == case["expected"]["tools"]
    assert found["commands"] == case["expected"]["commands"]
    assert found["tools"] == {"exec": len(case["calls"])}
    assert found["metrics"]["tool_calls"]["value"] == len(case["calls"])
