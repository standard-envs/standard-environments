import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ge_core.benchmark_agents.atlas import MCPAtlasAgent
from ge_core.benchmark_agents.atlas_runner import normalize as atlas_result


def make_agent(tmp_path, **kwargs):
    return MCPAtlasAgent(
        logs_dir=tmp_path,
        model_name="test-model",
        image="task-image@sha256:abc",
        sandbox_url="http://sandbox:1984",
        **kwargs,
    )


def test_request_preserves_native_parameters_and_default_limits(tmp_path):
    agent = make_agent(
        tmp_path,
        enabled_tools=["crm_lookup"],
        agent_options={"context_window_management": "compact", "max_turns": 7},
    )
    payload = agent.build_input("Find case")
    assert payload["request"] == {
        "image": "task-image@sha256:abc",
        "model": "test-model",
        "messages": [{"role": "user", "content": "Find case"}],
        "enabledTools": ["crm_lookup"],
        "context_window_management": "compact",
        "max_turns": 7,
    }
    assert "max_tool_calls" not in payload["request"]


def test_atlas_scopes_credentials_and_does_not_put_them_in_payload(tmp_path):
    agent = make_agent(
        tmp_path,
        extra_env={
            "OPENAI_API_KEY": "trial-secret",
            "OPENAI_API_BASE": "http://proxy/v1",
            "GITHUB_TOKEN": "unrelated",
        },
    )
    env = agent.runtime_env()
    assert env["LLM_API_KEY"] == "trial-secret"
    assert env["LLM_BASE_URL"] == "http://proxy"
    assert env["MCP_SANDBOX_URL"] == "http://sandbox:1984"
    assert "GITHUB_TOKEN" not in env
    assert "trial-secret" not in json.dumps(agent.build_input("task"))


@pytest.mark.parametrize(
    "option",
    [{"llm_base_url": "http://other"}, {"extra_llm_params": {"model": "override"}}],
)
def test_connection_and_route_overrides_are_rejected(tmp_path, option):
    with pytest.raises(ValueError):
        make_agent(tmp_path, agent_options=option)


def test_native_error_and_limit_exhaustion_are_failures():
    events = [
        {"type": "message", "data": {"role": "assistant", "content": "partial"}},
        {"type": "error", "data": {"message": "Maximum turns reached"}},
    ]
    result = atlas_result(events, [{"role": "user", "content": "task"}])
    assert result["status"] == "error"
    assert result["events"] == events
    assert result["final_answer"] is None


def test_tool_observation_is_not_a_final_answer():
    result = atlas_result(
        [
            {
                "type": "message",
                "data": {
                    "role": "tool",
                    "tool_call_id": "call",
                    "content": [{"type": "text", "text": "value"}],
                },
            }
        ],
        [],
    )
    assert result["status"] == "incomplete"
    assert result["final_answer"] is None


@pytest.mark.parametrize("limit", [False, True])
def test_pinned_typescript_agent_against_native_http_fixture(tmp_path, limit):
    source = os.environ.get("GE_ATLAS_TEST_SOURCE")
    if not source:
        pytest.skip(
            "Set GE_ATLAS_TEST_SOURCE to the pinned, npm-built source for native proof"
        )
    from ge_core.benchmark_agents import atlas_runner
    from ge_core.benchmark_agents.atlas import UPSTREAM_REVISION

    assert (
        subprocess.check_output(
            ["git", "-C", source, "rev-parse", "HEAD"], text=True
        ).strip()
        == UPSTREAM_REVISION
    )
    requests = []
    tool_definition = {
        "name": "lookup",
        "description": "Look up a case",
        "inputSchema": {"type": "object", "properties": {}},
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, result):
            data = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            requests.append((self.path, None, dict(self.headers)))
            self.respond({"status": "ok"})

        def do_POST(self):
            size = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(size)) if size else None
            requests.append((self.path, body, dict(self.headers)))
            if self.path == "/list-tools":
                self.respond([tool_definition, {**tool_definition, "name": "excluded"}])
            elif self.path == "/call-tool":
                self.respond([{"type": "text", "text": "Case 42"}])
            elif self.path == "/v1/chat/completions":
                last = body["messages"][-1]
                if last["role"] == "tool":
                    message = {"role": "assistant", "content": "Case 42 found"}
                else:
                    message = {
                        "role": "assistant",
                        "content": "Look up case",
                        "tool_calls": [
                            {
                                "id": "lookup-1",
                                "type": "function",
                                "function": {"name": "lookup", "arguments": "{}"},
                            }
                        ],
                    }
                self.respond({"choices": [{"message": message}]})
            else:
                self.send_error(404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    payload = {
        "request": {
            "image": "fixture-image",
            "model": "fixture-model",
            "messages": [{"role": "user", "content": "Find case 42"}],
            "enabledTools": ["lookup"],
            "max_turns": 1 if limit else 4,
        }
    }
    input_path = tmp_path / "input.json"
    input_path.write_text(json.dumps(payload))
    try:
        completed = subprocess.run(
            [
                sys.executable,
                atlas_runner.__file__,
                "--input",
                str(input_path),
                "--output-dir",
                str(tmp_path),
                "--timeout",
                "30",
            ],
            env={
                "PATH": os.environ["PATH"],
                "LLM_BASE_URL": base,
                "LLM_API_KEY": "private-model-key",
                "MCP_SANDBOX_URL": base,
                "GE_ATLAS_SOURCE": source + "/services/agent-harness",
            },
            capture_output=True,
            text=True,
            timeout=35,
        )
        native = json.loads((tmp_path / "native.json").read_text())
        assert completed.returncode == (1 if limit else 0), (native, completed.stderr)
        assert native["status"] == ("error" if limit else "completed")
        if limit:
            assert native["errors"] == [{"reason": "max_turns_reached", "maxTurns": 1}]
            assert native["final_answer"] is None
        else:
            assert native["final_answer"] == "Case 42 found"
        assert any(
            path == "/call-tool" and body == {"tool_name": "lookup", "tool_args": {}}
            for path, body, _ in requests
        )
        assert all(
            [tool["function"]["name"] for tool in body["tools"]] == ["lookup"]
            for path, body, _ in requests
            if path == "/v1/chat/completions"
        )
        assert all(
            headers.get("Authorization") == "Bearer private-model-key"
            for path, _, headers in requests
            if path == "/v1/chat/completions"
        )
        assert (tmp_path / "native-server.log").exists()
        assert "private-model-key" not in (tmp_path / "native-server.log").read_text()
        assert not list((tmp_path / "logs").glob("*.log"))
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
