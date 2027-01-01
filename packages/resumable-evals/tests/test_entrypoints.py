import json
import subprocess
import sys
from pathlib import Path

EXAMPLE = Path(__file__).parents[1] / "examples" / "claude-code"


def test_python_dash_m_runs_the_cli_and_passes_its_exit_code():
    """``python -m resumable_evals`` reaches the orchestrator's parser."""
    done = subprocess.run(
        [sys.executable, "-m", "resumable_evals", "--no-such-flag"],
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
        [sys.executable, str(EXAMPLE / "counter_mcp_server.py"), str(tmp_path)],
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
