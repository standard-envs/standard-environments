import importlib.metadata
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parents[3]
MAIN = ROOT / "packages/resumable-evals/src/resumable_evals/__main__.py"
COUNTER = ROOT / "packages/resumable-evals/examples/claude-code/counter_mcp_server.py"


def test_the_package_main_runs_the_cli_and_passes_its_exit_code():
    """``__main__.py``, what ``python -m resumable_evals`` runs, reaches the parser."""
    done = subprocess.run(
        [sys.executable, str(MAIN), "--no-such-flag"],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 2
    assert done.stderr.startswith("usage: resumable-evals")


def test_the_example_counter_server_keeps_its_count_in_the_state_dir(tmp_path):
    """The example's ``incr`` persists to ``argv[1]/counter`` and ``echo`` echoes."""
    calls = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "incr", "arguments": {"by": 2}},
        },
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "incr"}},
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "echo", "arguments": {"text": "hi"}},
        },
    ]
    done = subprocess.run(
        [sys.executable, str(COUNTER), str(tmp_path)],
        input="".join(json.dumps(c) + "\n" for c in calls),
        capture_output=True,
        text=True,
        check=True,
    )
    replies = [json.loads(line) for line in done.stdout.splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3, 4, 5]
    assert [t["name"] for t in replies[1]["result"]["tools"]] == ["incr", "echo"]
    texts = [r["result"]["content"][0]["text"] for r in replies[2:]]
    assert texts == ["2", "3", "hi"]
    assert (tmp_path / "counter").read_text() == "3"


def test_the_package_version_is_the_installed_distributions():
    """``__version__`` says what ``pyproject.toml`` published."""
    import resumable_evals

    assert resumable_evals.__version__ == importlib.metadata.version("resumable-evals")


def test_the_example_counter_server_answers_an_unknown_tool_and_goes_on(tmp_path):
    """An unknown tool gets MCP's -32602 error, the next call is still served, and
    each tool's schema names the argument it reads."""
    calls = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "nope"}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "echo", "arguments": {"text": "still here"}},
        },
    ]
    done = subprocess.run(
        [sys.executable, str(COUNTER), str(tmp_path)],
        input="".join(json.dumps(c) + "\n" for c in calls),
        capture_output=True,
        text=True,
        check=True,
    )
    listed, unknown, echoed = [json.loads(line) for line in done.stdout.splitlines()]
    schemas = {t["name"]: t["inputSchema"] for t in listed["result"]["tools"]}
    assert set(schemas["incr"]["properties"]) == {"by"}
    assert set(schemas["echo"]["properties"]) == {"text"}
    assert unknown["error"]["code"] == -32602
    assert echoed["result"]["content"][0]["text"] == "still here"


def test_the_example_counter_server_answers_bad_arguments_and_goes_on(tmp_path):
    """A wrongly typed argument gets MCP's -32602 error, not a crash, and the count
    is untouched for the next call."""
    calls = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "incr", "arguments": {"by": "x"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "incr", "arguments": {"by": 2}},
        },
    ]
    done = subprocess.run(
        [sys.executable, str(COUNTER), str(tmp_path)],
        input="".join(json.dumps(c) + "\n" for c in calls),
        capture_output=True,
        text=True,
    )
    replies = [json.loads(line) for line in done.stdout.splitlines()]
    assert [r["id"] for r in replies] == [1, 2], done.stderr
    assert replies[0]["error"]["code"] == -32602
    assert replies[1]["result"]["content"][0]["text"] == "2"


def test_the_example_counter_server_answers_non_object_arguments(tmp_path):
    """``arguments: null`` means none; a list, even empty, gets -32602 and counts
    nothing."""
    calls = [
        {
            "jsonrpc": "2.0",
            "id": i,
            "method": "tools/call",
            "params": {"name": "incr", "arguments": a},
        }
        for i, a in ((1, [1]), (2, None), (3, []), (4, {"by": 2}))
    ]
    done = subprocess.run(
        [sys.executable, str(COUNTER), str(tmp_path)],
        input="".join(json.dumps(c) + "\n" for c in calls),
        capture_output=True,
        text=True,
    )
    replies = [json.loads(line) for line in done.stdout.splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3, 4], done.stderr
    assert replies[0]["error"]["code"] == -32602
    assert replies[1]["result"]["content"][0]["text"] == "1"  # null: no arguments
    assert replies[2]["error"]["code"] == -32602
    assert replies[3]["result"]["content"][0]["text"] == "3"


def test_the_example_counter_server_answers_a_call_without_object_params(tmp_path):
    """Missing or non-object ``params`` get -32602, and the server goes on serving."""
    calls = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": ["incr"]},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "incr", "arguments": {"by": 2}},
        },
    ]
    done = subprocess.run(
        [sys.executable, str(COUNTER), str(tmp_path)],
        input="".join(json.dumps(c) + "\n" for c in calls),
        capture_output=True,
        text=True,
    )
    replies = [json.loads(line) for line in done.stdout.splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3], done.stderr
    assert [r.get("error", {}).get("code") for r in replies[:2]] == [-32602, -32602]
    assert replies[2]["result"]["content"][0]["text"] == "2"
