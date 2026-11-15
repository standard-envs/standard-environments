"""Which LiteLLM paths keep OpenRouter's top-level `provider` on a reply.

Runs against a local server, so it stays out of the installed-wheel probe's suites."""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import litellm
import pytest

from ge_core.benchmark_agents.model import Usage

MODEL = "openrouter/deepseek/deepseek-v4-flash"
USAGE = {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}


def _chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
    """One OpenRouter stream chunk naming its serving provider."""
    return {
        "id": "gen-1",
        "provider": "Wafer",
        "model": "deepseek/deepseek-v4-flash",
        "object": "chat.completion.chunk",
        "created": 1,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


@pytest.fixture
def _openrouter_upstream() -> Iterator[str]:
    """A local server answering like OpenRouter, streamed or not."""

    class Handler(BaseHTTPRequestHandler):
        """Answer one chat completion with OpenRouter's reply shape."""

        def do_POST(self) -> None:
            """Return a whole reply, or SSE chunks when the request streams."""
            length = int(self.headers.get("Content-Length", "0"))
            request = json.loads(self.rfile.read(length))
            if request.get("stream"):
                chunks = [
                    _chunk({"role": "assistant", "content": "ok"}),
                    {**_chunk({}, "stop"), "usage": USAGE},
                ]
                lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
                data = ("".join(lines) + "data: [DONE]\n\n").encode()
                content_type = "text/event-stream"
            else:
                reply = {
                    **_chunk({}),
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "ok"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": USAGE,
                }
                data = json.dumps(reply).encode()
                content_type = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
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


def _request(api_base: str) -> dict[str, Any]:
    """The completion arguments a direct port sends to OpenRouter."""
    return {
        "model": MODEL,
        "messages": [{"role": "user", "content": "x"}],
        "api_base": api_base,
        "api_key": "sk-test",
        "num_retries": 0,
    }


async def test_a_non_streamed_openrouter_reply_counts_its_serving_provider(
    _openrouter_upstream: str,
) -> None:
    """LiteLLM keeps a whole reply's `provider`, so the tally counts it."""
    usage = Usage()
    usage.begin_call()
    usage.record(await litellm.acompletion(**_request(_openrouter_upstream)))

    assert usage.as_dict()["served_by_calls"] == {"Wafer": 1}


async def test_streamed_openrouter_chunks_lose_their_serving_provider(
    _openrouter_upstream: str,
) -> None:
    """Why Archipelago Singleshot, the one streaming port, records no providers.
    When this fails, LiteLLM keeps the field and that port can pass it to the tally."""
    request = _request(_openrouter_upstream)
    stream = await litellm.acompletion(
        **request, stream=True, stream_options={"include_usage": True}
    )
    chunks = [chunk async for chunk in stream]
    built = litellm.stream_chunk_builder(chunks, messages=request["messages"])

    assert chunks
    assert [getattr(chunk, "provider", None) for chunk in chunks] == [None] * len(
        chunks
    )
    assert getattr(built, "provider", None) is None
