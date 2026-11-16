"""LiteLLM's OpenRouter parsing keeps a reply's top-level `provider` for the tally.

Runs against a local server, so it stays out of the installed-wheel probe's suites."""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import litellm
import pytest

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


@pytest.fixture
def _openrouter_upstream() -> Iterator[str]:
    """A local server answering every chat completion with `REPLY`."""

    class Handler(BaseHTTPRequestHandler):
        """Answer one chat completion with OpenRouter's reply shape."""

        def do_POST(self) -> None:
            """Read the request body and return `REPLY` as JSON."""
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            data = json.dumps(REPLY).encode()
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
    try:
        yield f"http://127.0.0.1:{server.server_port}/api/v1"
    finally:
        server.shutdown()


async def test_a_non_streamed_openrouter_reply_counts_its_serving_provider(
    _openrouter_upstream: str,
) -> None:
    """LiteLLM keeps a whole reply's `provider`, so the tally counts it."""
    usage = Usage()
    usage.begin_call()
    usage.record(
        await litellm.acompletion(
            model="openrouter/deepseek/deepseek-v4-flash",
            messages=[{"role": "user", "content": "x"}],
            api_base=_openrouter_upstream,
            api_key="sk-test",
            num_retries=0,
        )
    )

    assert usage.as_dict()["served_by_calls"] == {"Wafer": 1}
