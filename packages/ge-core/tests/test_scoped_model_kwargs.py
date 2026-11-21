"""Direct-lane cache markers: the shared kwargs reader and the SDK's stand-down."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import litellm
import pytest

from ge_core.benchmark_agents.model import scoped_model_kwargs
from ge_core.benchmark_agents.port_keys import PROMPT_CACHE_MODELS_ENV

_DEFAULT_POINTS = [
    {"location": "message", "role": "system"},
    {"location": "message", "index": -1},
]
_SYSTEM_POINT = [{"location": "message", "role": "system"}]
_QWEN = "openrouter/qwen/qwen3.7-flash"
_GEMINI = "openrouter/google/gemini-3.7-flash"
_GPT = "openrouter/openai/gpt-4.1"
# OpenRouter drops cache_control before the wire except for these families, so the
# SDK pin has to use one of them or the stand-down would be invisible.
_CLAUDE = "openrouter/anthropic/claude-test"


def _route_env(flag: dict[str, Any] | None = None) -> dict[str, str]:
    """Scoped OpenRouter credentials, plus the cache-model flag when given."""
    env = {
        "OPENROUTER_API_KEY": "scoped-key",
        "OPENROUTER_BASE_URL": "https://scoped.example/v1",
    }
    if flag is not None:
        env[PROMPT_CACHE_MODELS_ENV] = json.dumps(flag)
    return env


def test_scoped_model_kwargs_adds_injection_points_for_a_flagged_model() -> None:
    """A model named in the flag gets that model's injection points."""
    result = scoped_model_kwargs(_QWEN, _route_env({_QWEN: _DEFAULT_POINTS}))

    assert result["api_key"] == "scoped-key"
    assert result["api_base"] == "https://scoped.example/v1"
    assert result["cache_control_injection_points"] == _DEFAULT_POINTS


def test_scoped_model_kwargs_adds_nothing_without_the_flag() -> None:
    """No flag leaves the kwargs exactly the credential and base URL."""
    result = scoped_model_kwargs(_QWEN, _route_env())

    assert result == {
        "api_key": "scoped-key",
        "api_base": "https://scoped.example/v1",
    }


@pytest.mark.parametrize("raw", ["[]", "null", '"qwen"'])
def test_scoped_model_kwargs_rejects_a_cache_flag_that_is_not_an_object(
    raw: str,
) -> None:
    """A JSON array, null, or string is a bad flag, not an unmarked call."""
    env = _route_env()
    env[PROMPT_CACHE_MODELS_ENV] = raw

    with pytest.raises(ValueError, match=PROMPT_CACHE_MODELS_ENV):
        scoped_model_kwargs(_QWEN, env)


def test_scoped_model_kwargs_rejects_a_malformed_cache_flag() -> None:
    """A broken cache-model flag fails before the call and names the env var."""
    env = _route_env()
    env[PROMPT_CACHE_MODELS_ENV] = "{"

    with pytest.raises(ValueError, match=PROMPT_CACHE_MODELS_ENV):
        scoped_model_kwargs(_QWEN, env)


def test_scoped_model_kwargs_treats_a_blank_cache_flag_as_absent() -> None:
    """A blank cache-model flag leaves the call unmarked."""
    env = _route_env()
    env[PROMPT_CACHE_MODELS_ENV] = ""

    result = scoped_model_kwargs(_QWEN, env)

    assert "cache_control_injection_points" not in result


def test_scoped_model_kwargs_ignores_the_process_cache_flag(monkeypatch) -> None:
    """The process env cannot mark a model this call's env left out."""
    monkeypatch.setenv(PROMPT_CACHE_MODELS_ENV, json.dumps({_QWEN: _DEFAULT_POINTS}))

    result = scoped_model_kwargs(_QWEN, _route_env())

    assert "cache_control_injection_points" not in result


def test_scoped_model_kwargs_flag_is_per_model_in_a_matrix() -> None:
    """Only the flagged model in a two-model map receives points."""
    env = _route_env({_QWEN: _DEFAULT_POINTS})

    flagged = scoped_model_kwargs(_QWEN, env)
    other = scoped_model_kwargs(_GPT, env)

    assert flagged["cache_control_injection_points"] == _DEFAULT_POINTS
    assert "cache_control_injection_points" not in other


def test_scoped_model_kwargs_uses_the_models_own_points() -> None:
    """Gemini keeps the system-only point; Qwen keeps the default two."""
    env = _route_env({_GEMINI: _SYSTEM_POINT, _QWEN: _DEFAULT_POINTS})

    assert (
        scoped_model_kwargs(_GEMINI, env)["cache_control_injection_points"]
        == _SYSTEM_POINT
    )
    assert (
        scoped_model_kwargs(_QWEN, env)["cache_control_injection_points"]
        == _DEFAULT_POINTS
    )


def _cache_marks(body: dict[str, Any]) -> list[tuple[Any, ...]]:
    """Every cache_control on the completion body, in message then tool order."""
    found: list[tuple[Any, ...]] = []
    for index, message in enumerate(body.get("messages") or []):
        if not isinstance(message, dict):
            continue
        if message.get("cache_control") is not None:
            found.append(("message", index, message["cache_control"]))
        content = message.get("content")
        if isinstance(content, list):
            for part, block in enumerate(content):
                if isinstance(block, dict) and block.get("cache_control") is not None:
                    found.append(("block", index, part, block["cache_control"]))
    for index, tool in enumerate(body.get("tools") or []):
        if not isinstance(tool, dict):
            continue
        if tool.get("cache_control") is not None:
            found.append(("tool", index, tool["cache_control"]))
        function = tool.get("function")
        if isinstance(function, dict) and function.get("cache_control") is not None:
            found.append(("function", index, function["cache_control"]))
    return found


@pytest.fixture
def fake_upstream() -> Iterator[tuple[list[dict[str, Any]], str]]:
    """A local chat-completions server that records each request body."""
    bodies: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        """Record the JSON body and answer with one assistant message."""

        def do_POST(self) -> None:
            """Store the request and return a tiny completion."""
            length = int(self.headers.get("Content-Length", "0"))
            bodies.append(json.loads(self.rfile.read(length)))
            payload = {
                "id": "x",
                "object": "chat.completion",
                "created": 0,
                "model": "test",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            }
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            """Drop the default access log."""
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        yield bodies, f"http://{host}:{port}/api/v1"
    finally:
        server.shutdown()


async def test_litellm_sdk_injection_points_stand_down_on_client_markers(
    fake_upstream: tuple[list[dict[str, Any]], str],
) -> None:
    """Points mark a plain request, and apply alongside a client's own marks: litellm
    skips a target that already carries one and injects the rest."""
    bodies, api_base = fake_upstream
    plain = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
    ]
    marked_system = [
        {
            "role": "system",
            "content": "sys",
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
        },
        {"role": "user", "content": "hi"},
    ]
    tools = [
        {
            "type": "function",
            "function": {
                "name": "inspect",
                "cache_control": {"type": "ephemeral"},
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]
    cases: tuple[tuple[str, dict[str, Any], list[tuple[Any, ...]]], ...] = (
        ("none", {"messages": plain}, []),
        (
            "points",
            {"messages": plain, "cache_control_injection_points": _DEFAULT_POINTS},
            [
                ("block", 0, 0, {"type": "ephemeral"}),
                ("block", 1, 0, {"type": "ephemeral"}),
            ],
        ),
        (
            "client",
            {
                "messages": marked_system,
                "cache_control_injection_points": _DEFAULT_POINTS,
            },
            # The client's own mark stays, and the point on the last message is added.
            [
                ("block", 0, 0, {"type": "ephemeral", "ttl": "1h"}),
                ("block", 1, 0, {"type": "ephemeral"}),
            ],
        ),
        (
            "tool",
            {
                "messages": plain,
                "tools": tools,
                "cache_control_injection_points": _DEFAULT_POINTS,
            },
            # The client's tool mark stays, and the message points are added.
            [
                ("block", 0, 0, {"type": "ephemeral"}),
                ("block", 1, 0, {"type": "ephemeral"}),
                ("function", 0, {"type": "ephemeral"}),
            ],
        ),
    )

    for name, kwargs, expected in cases:
        before = len(bodies)
        await litellm.acompletion(
            model=_CLAUDE,
            api_base=api_base,
            api_key="sk-test",
            num_retries=0,
            timeout=20,
            **kwargs,
        )
        captured = bodies[before:]
        assert len(captured) == 1, name
        assert _cache_marks(captured[0]) == expected, name
        assert "provider" not in captured[0]
