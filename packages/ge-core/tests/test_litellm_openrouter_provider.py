"""LiteLLM's OpenRouter parsing keeps a reply's top-level `provider` for the tally.

Runs against a local server, so it stays out of the installed-wheel probe's suites."""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import litellm
import pytest
from harbor.models.agent.context import AgentContext

from ge_core.benchmark_agents.archipelago_singleshot import ArchipelagoSingleshotAgent
from ge_core.benchmark_agents.model import Usage

#: A non-streamed OpenRouter chat completion naming the provider that served it.
REPLY = {
    "id": "gen-1",
    "provider": "Wafer",
    "model": "deepseek/deepseek-v4-flash",
    "object": "chat.completion",
    "created": 1,
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
}


def _stream_reply(provider_on_usage: bool) -> bytes:
    """Put the provider on either the stop chunk or the usage-only chunk."""
    base = {
        "id": REPLY["id"],
        "model": REPLY["model"],
        "object": "chat.completion.chunk",
        "created": REPLY["created"],
    }
    chunks = [
        {"choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": None}]},
        {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        },
        {"choices": [], "usage": REPLY["usage"]},
    ]
    chunks[2 if provider_on_usage else 1]["provider"] = "Wafer"
    events = [f"data: {json.dumps({**base, **chunk})}\n\n" for chunk in chunks]
    return ("".join(events) + "data: [DONE]\n\n").encode()


@pytest.fixture
def _openrouter_upstream(
    request: pytest.FixtureRequest,
) -> Iterator[tuple[str, list[dict]]]:
    """A local OpenRouter-shaped server with JSON and SSE replies."""
    provider_on_usage = getattr(request, "param", False)
    requests: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        """Answer each completion in the requested wire format."""

        def do_POST(self) -> None:
            """Record the request body and return a streamed or whole reply."""
            request = json.loads(
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
            )
            requests.append(request)
            stream = request.get("stream", False)
            data = (
                _stream_reply(provider_on_usage)
                if stream
                else json.dumps(REPLY).encode()
            )
            self.send_response(200)
            self.send_header(
                "Content-Type", "text/event-stream" if stream else "application/json"
            )
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            """Drop the default access log."""
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/api/v1", requests
    finally:
        server.shutdown()


async def test_a_non_streamed_openrouter_reply_counts_its_serving_provider(
    _openrouter_upstream: tuple[str, list[dict]],
) -> None:
    """LiteLLM keeps a whole reply's `provider`, so the tally counts it."""
    api_base, _ = _openrouter_upstream
    usage = Usage()
    usage.begin_call()
    usage.record(
        await litellm.acompletion(
            model="openrouter/deepseek/deepseek-v4-flash",
            messages=[{"role": "user", "content": "x"}],
            api_base=api_base,
            api_key="sk-test",
            num_retries=0,
        )
    )

    assert usage.as_dict()["served_by_calls"] == {"Wafer": 1}


@pytest.mark.parametrize(
    "_openrouter_upstream",
    [False, True],
    ids=["stop chunk", "usage-only chunk"],
    indirect=True,
)
async def test_singleshot_counts_the_provider_from_a_later_openrouter_chunk(
    tmp_path: Path, _openrouter_upstream: tuple[str, list[dict]]
) -> None:
    """Keep one serving-provider count and the original token totals per call."""
    api_base, requests = _openrouter_upstream
    context = AgentContext()
    agent = ArchipelagoSingleshotAgent(
        logs_dir=tmp_path,
        model_name="openrouter/deepseek/deepseek-v4-flash",
        extra_env={"OPENROUTER_API_KEY": "sk-test", "OPENROUTER_BASE_URL": api_base},
    )
    await agent.run("Reply with ok", SimpleNamespace(), context)

    assert len(requests) == 1 and requests[0]["stream"] is True
    assert (context.n_input_tokens, context.n_output_tokens) == (12, 3)
    assert context.metadata["served_by_calls"] == {"Wafer": 1}
