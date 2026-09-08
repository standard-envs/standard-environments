import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ge_core.benchmark_agents.enterpriseops import (
    EnterpriseOpsDecomposingPlannerAgent,
    EnterpriseOpsPlannerReactAgent,
    EnterpriseOpsReactAgent,
)


def make_agent(tmp_path, cls=EnterpriseOpsReactAgent, **kwargs):
    return cls(
        logs_dir=tmp_path,
        model_name="test-model",
        system_prompt="Benchmark policy",
        gym_servers_config=[
            {
                "mcp_server_name": "crm",
                "mcp_server_url": "http://gym:8000",
                "database_id": "existing-task-db",
                "auth_token_env": "GE_ENTERPRISEOPS_GYM_TOKEN_CRM",
            }
        ],
        **kwargs,
    )


@pytest.mark.parametrize(
    "cls,variant",
    [
        (EnterpriseOpsReactAgent, "react"),
        (EnterpriseOpsPlannerReactAgent, "planner_react"),
        (EnterpriseOpsDecomposingPlannerAgent, "decomposing_planner"),
    ],
)
def test_preserves_native_defaults_and_existing_database(tmp_path, cls, variant):
    agent = make_agent(tmp_path, cls)
    payload = agent.build_input("Resolve the case")
    assert payload["variant"] == variant
    assert payload["gym_servers_config"][0]["database_id"] == "existing-task-db"
    assert payload["orchestrator_options"] == {}
    assert payload["system_prompt"] == "Benchmark policy"
    assert "verifiers" not in payload


def test_credentials_only_cross_in_scoped_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "host-secret")
    agent = make_agent(
        tmp_path,
        extra_env={
            "OPENAI_API_KEY": "trial-secret",
            "OPENAI_BASE_URL": "http://proxy/v1",
            "GE_ENTERPRISEOPS_GYM_TOKEN_CRM": "gym-secret",
            "AWS_SECRET_ACCESS_KEY": "unrelated",
        },
    )
    payload = json.dumps(agent.build_input("task"))
    assert "trial-secret" not in payload and "gym-secret" not in payload
    env = agent.runtime_env()
    assert env["GE_ENTERPRISEOPS_LLM_API_KEY"] == "trial-secret"
    assert env["GE_ENTERPRISEOPS_LLM_BASE_URL"] == "http://proxy/v1"
    assert env["GE_ENTERPRISEOPS_GYM_TOKEN_CRM"] == "gym-secret"
    assert "AWS_SECRET_ACCESS_KEY" not in env


def test_missing_database_cannot_create_one(tmp_path):
    agent = make_agent(tmp_path)
    agent.gym_servers_config[0].pop("database_id")
    with pytest.raises(ValueError, match="database_id"):
        agent.build_input("task")


def test_openai_provider_rejects_ignored_custom_endpoint(tmp_path):
    agent = make_agent(
        tmp_path,
        provider="openai",
        extra_env={"OPENAI_API_KEY": "key", "OPENAI_BASE_URL": "http://proxy/v1"},
    )
    with pytest.raises(ValueError, match="vllm or openrouter"):
        agent.runtime_env()


def test_disallows_inline_gym_credentials(tmp_path):
    agent = make_agent(tmp_path)
    agent.gym_servers_config[0]["auth_config"] = {"token": "private"}
    with pytest.raises(ValueError, match="auth_token_env"):
        agent.build_input("task")


@pytest.mark.parametrize("variant", ["react", "planner_react", "decomposing_planner"])
def test_pinned_native_orchestrator_against_http_fixture(tmp_path, variant):
    """Opt-in proof uses real upstream clients, prompts, loops, and tool routing."""
    python = os.environ.get("GE_ENTERPRISEOPS_TEST_PYTHON")
    source = os.environ.get("GE_ENTERPRISEOPS_TEST_SOURCE")
    if not python or not source:
        pytest.skip(
            "Set GE_ENTERPRISEOPS_TEST_PYTHON and GE_ENTERPRISEOPS_TEST_SOURCE "
            "for native proof"
        )
    from ge_core.benchmark_agents import enterpriseops_runner
    from ge_core.benchmark_agents.enterpriseops import UPSTREAM_REVISION

    assert (
        subprocess.check_output(
            ["git", "-C", source, "rev-parse", "HEAD"], text=True
        ).strip()
        == UPSTREAM_REVISION
    )
    requests = []
    llm_turns = 0

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            nonlocal llm_turns
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, body, dict(self.headers)))
            if self.path == "/mcp":
                method = body["method"]
                if method == "tools/list":
                    value = {
                        "tools": [
                            {
                                "name": "lookup",
                                "description": "Look up a case",
                                "inputSchema": {"type": "object", "properties": {}},
                            }
                        ]
                    }
                elif method == "tools/call":
                    value = {"content": [{"type": "text", "text": "Case 42"}]}
                else:
                    value = {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "serverInfo": {"name": "fixture", "version": "1"},
                    }
                result = {"jsonrpc": "2.0", "id": body.get("id"), "result": value}
            elif self.path == "/v1/chat/completions":
                llm_turns += 1
                last = body["messages"][-1]
                text = str(last.get("content", ""))
                if "Memory Extraction Task" in text:
                    content = '{"case_id": 42}'
                elif variant == "decomposing_planner" and llm_turns == 1:
                    content = json.dumps(
                        {
                            "strategic_plan": "Find then report",
                            "subtasks": [
                                {
                                    "id": 1,
                                    "title": "Find case",
                                    "description": "Find the case",
                                },
                                {
                                    "id": 2,
                                    "title": "Report case",
                                    "description": "Report the case",
                                    "dependencies": [1],
                                },
                            ],
                        }
                    )
                else:
                    content = "Task complete"
                message = {"role": "assistant", "content": content}
                if body.get("tools") and last["role"] != "tool":
                    message = {
                        "role": "assistant",
                        "content": "Looking up case",
                        "tool_calls": [
                            {
                                "id": f"lookup-{llm_turns}",
                                "type": "function",
                                "function": {"name": "lookup", "arguments": "{}"},
                            }
                        ],
                    }
                result = {
                    "id": f"response-{llm_turns}",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "test-model",
                    "choices": [
                        {"index": 0, "message": message, "finish_reason": "stop"}
                    ],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 5,
                        "total_tokens": 15,
                    },
                }
            else:
                self.send_error(404)
                return
            data = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    payload = {
        "variant": variant,
        "model": "test-model",
        "provider": "vllm",
        "system_prompt": "Benchmark policy",
        "instruction": "Find case 42",
        "gym_servers_config": [
            {
                "mcp_server_name": "crm",
                "mcp_server_url": base,
                "database_id": "existing-db",
                "auth_token_env": "GE_ENTERPRISEOPS_GYM_TOKEN_CRM",
            }
        ],
        "llm_options": {},
        "orchestrator_options": {"max_iterations": 4},
    }
    input_path = tmp_path / "input.json"
    input_path.write_text(json.dumps(payload))
    try:
        completed = subprocess.run(
            [
                python,
                enterpriseops_runner.__file__,
                "--input",
                str(input_path),
                "--output-dir",
                str(tmp_path),
                "--timeout",
                "45",
            ],
            env={
                "PATH": os.environ["PATH"],
                "PYTHONPATH": source,
                "GE_ENTERPRISEOPS_LLM_BASE_URL": base + "/v1",
                "GE_ENTERPRISEOPS_LLM_API_KEY": "private-model-key",
                "GE_ENTERPRISEOPS_GYM_TOKEN_CRM": "private-gym-token",
                "GE_ENTERPRISEOPS_TOKEN_ENV_NAMES": json.dumps(
                    ["GE_ENTERPRISEOPS_GYM_TOKEN_CRM"]
                ),
            },
            capture_output=True,
            text=True,
            timeout=50,
        )
        native = json.loads((tmp_path / "native.json").read_text())
        assert completed.returncode == 0, (native, completed.stderr)
        assert native["status"] == "completed"
        assert native["final_answer"]
        assert any(
            path == "/mcp" and body["method"] == "tools/call"
            for path, body, _ in requests
        )
        assert all(path in {"/mcp", "/v1/chat/completions"} for path, _, _ in requests)
        assert all(
            headers.get("x-database-id") == "existing-db"
            for path, body, headers in requests
            if path == "/mcp" and body["method"] != "notifications/initialized"
        )
        if variant == "planner_react":
            assert native["metadata"]["generated_plan"] == "Task complete"
        if variant == "decomposing_planner":
            metadata = native["metadata"]["orchestration_metadata"]
            assert metadata["num_subtasks"] == 2
            assert metadata["working_memory"]["case_id"] == 42
        assert "private-model-key" not in (tmp_path / "native.log").read_text()
        assert "private-gym-token" not in (tmp_path / "native.json").read_text()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
