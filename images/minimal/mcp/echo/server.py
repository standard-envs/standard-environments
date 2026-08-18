"""A minimal MCP server over stdio, and nothing more.

`ge-minimal` ships one MCP server for a single reason: without it, the contract
checker's `mcp` probe would only ever exercise the dispatcher, and the part of
the check that matters -- that a named server actually completes an `initialize`
handshake -- would be asserted rather than verified. A server that starts and
then deadlocks is exactly the flaky-race class SPEC 5.3f exists to catch, and
"the process did not exit non-zero" does not catch it.

Hand-rolled against the base protocol rather than pulling in the MCP SDK: the
whole point of `ge-minimal` is that it is nearly nothing, and a dependency here
would be several hundred megabytes of transitive install in the image the
contract is supposed to prove degrades cleanly.

Protocol: newline-delimited JSON-RPC 2.0 on stdin/stdout. Exits 0 on EOF, which
is what makes the checker's probe terminate promptly instead of waiting out a
timeout on every server it inspects.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys

PROTOCOL_VERSION = "2025-06-18"
STATE_ROOT = pathlib.Path(os.environ.get("GE_ECHO_STATE_ROOT", "/.ge_state/echo"))

TOOLS = [
    {
        "name": "echo",
        "description": "Return the text it was given, and record the call.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    }
]


def _echo(text: str) -> str:
    """Write through to the state root so the server has gradeable state.

    Stateless would have been simpler and would have made this server useless
    as a fixture: `stage` and `collect` are only really exercised by an MCP
    whose data has to survive into the snapshot.
    """
    try:
        STATE_ROOT.mkdir(parents=True, exist_ok=True)
        with (STATE_ROOT / "calls.log").open("a", encoding="utf-8") as handle:
            handle.write(text + "\n")
    except OSError as exc:  # pragma: no cover - depends on container mounts
        print(f"echo: could not record call: {exc}", file=sys.stderr)
    return text


def _handle(request: dict) -> dict | None:
    method = request.get("method")
    request_id = request.get("id")

    # A notification carries no id and takes no reply. Answering one is a
    # protocol violation that some clients treat as a fatal desync.
    if request_id is None:
        return None

    if method == "initialize":
        result = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "ge-echo", "version": "0.1.0"},
        }
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = request.get("params") or {}
        arguments = params.get("arguments") or {}
        if params.get("name") != "echo":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": -32602,
                    "message": f"unknown tool {params.get('name')!r}",
                },
            }
        text = _echo(str(arguments.get("text", "")))
        result = {"content": [{"type": "text", "text": text}], "isError": False}
    elif method == "ping":
        result = {}
    else:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": f"method not found: {method}"},
        }

    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError as exc:
            # No id to answer against, so this can only go to stderr. Silence
            # here would look identical to a deadlock from the outside.
            print(f"echo: malformed request: {exc}", file=sys.stderr)
            continue
        response = _handle(request)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
