#!/usr/bin/env python3
"""Strict deterministic OpenAI-compatible judge used only for fixture capture.

The server accepts exactly RewardKit's structured chat-completion request.  A
scenario is a closed script: expected rate limits and terminal failures are
responses, while an unknown path, model, method, or request shape is recorded
as an unexpected request and makes capture fail.
"""

from __future__ import annotations

import argparse
import json
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

MAX_REQUEST_BYTES = 1024 * 1024
EXPECTED_PATH = "/v1/chat/completions"


class Scenario:
    def __init__(self, name: str, log_path: Path) -> None:
        self.name = name
        self.log_path = log_path
        self.counts: dict[str, int] = {}
        self.events: list[dict[str, Any]] = []
        self.lock = threading.Lock()

    def handle(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        error = _validate_request(request)
        model = request.get("model")
        with self.lock:
            count = self.counts.get(str(model), 0) + 1
            self.counts[str(model)] = count
            event: dict[str, Any] = {
                "model": model,
                "ordinal": count,
                "unexpected": error,
            }
            self.events.append(event)
            self._flush()

        if error is not None:
            return 400, _error(error, "invalid_request_error")
        if self.name == "recovery":
            if model == "gpt-5-mini" and count <= 2:
                return 429, _error("scripted transient rate limit", "rate_limit_error")
            if model == "gpt-5-mini":
                return 200, _completion(request, "recovered after two rate limits")
            if model == "gpt-5-nano":
                return 200, _completion(request, "steady deterministic judgment")
        elif self.name == "terminal_error" and model == "gpt-5":
            return 429, _error("scripted terminal rate limit", "rate_limit_error")
        return 400, _error(f"unexpected model {model!r}", "invalid_request_error")

    def unexpected(self, detail: str) -> tuple[int, dict[str, Any]]:
        with self.lock:
            self.events.append({"model": None, "ordinal": None, "unexpected": detail})
            self._flush()
        return 400, _error(detail, "invalid_request_error")

    def _flush(self) -> None:
        self.log_path.write_text(
            json.dumps(
                {
                    "scenario": self.name,
                    "counts": self.counts,
                    "events": self.events,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )


class JudgeHandler(BaseHTTPRequestHandler):
    server: JudgeServer

    def do_POST(self) -> None:  # noqa: N802 - stdlib callback name
        if self.path != EXPECTED_PATH:
            self._send(
                *self.server.scenario.unexpected(f"unexpected path {self.path!r}")
            )
            return
        try:
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            length = -1
        if length < 0 or length > MAX_REQUEST_BYTES:
            self._send(
                *self.server.scenario.unexpected(f"invalid content length {length}")
            )
            return
        try:
            payload = json.loads(self.rfile.read(length))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send(
                *self.server.scenario.unexpected(
                    f"invalid JSON request: {type(exc).__name__}"
                )
            )
            return
        if not isinstance(payload, dict):
            self._send(*self.server.scenario.unexpected("request is not an object"))
            return
        self._send(*self.server.scenario.handle(payload))

    def do_GET(self) -> None:  # noqa: N802 - stdlib callback name
        self._send(*self.server.scenario.unexpected(f"unexpected GET {self.path!r}"))

    def log_message(self, format: str, *args: object) -> None:
        del format, args

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if status == 429:
            # OpenAI's SDK otherwise retries twice inside one RewardKit call,
            # hiding ge-criteria's durable outer attempt count.  This standard
            # provider header makes each scripted 429 one outer attempt.
            self.send_header("x-should-retry", "false")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class JudgeServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], scenario: Scenario) -> None:
        super().__init__(address, JudgeHandler)
        self.scenario = scenario


def _validate_request(request: dict[str, Any]) -> str | None:
    allowed = {"gpt-5-mini", "gpt-5-nano", "gpt-5"}
    if request.get("model") not in allowed:
        return f"unexpected model {request.get('model')!r}"
    messages = request.get("messages")
    if not isinstance(messages, list) or not messages:
        return "messages must be a nonempty list"
    if messages[0].get("role") != "system":
        return "first message must be the RewardKit system prompt"
    response_format = request.get("response_format")
    if (
        not isinstance(response_format, dict)
        or response_format.get("type") != "json_schema"
    ):
        return "response_format must be json_schema"
    schema_wrapper = response_format.get("json_schema")
    if not isinstance(schema_wrapper, dict) or schema_wrapper.get("strict") is not True:
        return "json_schema must be strict"
    schema = schema_wrapper.get("schema")
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return "structured response schema must be an object"
    return None


def _completion(request: dict[str, Any], reasoning: str) -> dict[str, Any]:
    schema = request["response_format"]["json_schema"]["schema"]
    model = request["model"]
    score = "no" if model == "gpt-5-nano" else "yes"
    content = _response_for_schema(schema, reasoning, score)
    return {
        "id": f"chatcmpl-{model}",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": json.dumps(content, separators=(",", ":")),
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def _response_for_schema(
    schema: dict[str, Any], reasoning: str, score: str
) -> dict[str, Any]:
    properties = schema.get("properties", {})
    if set(properties) == {"score", "reasoning"}:
        return {"score": score, "reasoning": reasoning}
    return {
        name: {"score": score, "reasoning": f"{reasoning}: {name}"}
        for name in schema.get("required", [])
    }


def _error(message: str, kind: str) -> dict[str, Any]:
    return {"error": {"message": message, "type": kind, "code": kind}}


def main() -> None:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument(
        "--scenario", choices=("recovery", "terminal_error"), required=True
    )
    parser.add_argument("--ready-file", type=Path, required=True)
    parser.add_argument("--log-file", type=Path, required=True)
    args = parser.parse_args()

    scenario = Scenario(args.scenario, args.log_file)
    scenario._flush()
    server = JudgeServer(("0.0.0.0", 0), scenario)
    port = server.server_address[1]
    args.ready_file.write_text(
        json.dumps(
            {
                "host_base_url": f"http://127.0.0.1:{port}/v1",
                "container_base_url": f"http://host.docker.internal:{port}/v1",
            },
            sort_keys=True,
        )
        + "\n"
    )

    def stop(signum: int, frame: object) -> None:
        del signum, frame
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    server.serve_forever()
    server.server_close()


if __name__ == "__main__":
    main()
