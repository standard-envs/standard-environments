"""The `clock` MCP server: read the wall clock, and leave a trace of having done it.

Newline-delimited JSON-RPC 2.0 on stdin/stdout, hand-rolled against the base
protocol rather than pulling in the MCP SDK. The dependency would be several
hundred megabytes of transitive install per selected server, and the point of a
composed image is that selecting three MCPs does not produce apex's 8.9 GB of
duplicated virtualenvs.

Stateful on purpose. A stateless server would be useless as a component
fixture: `stage` and `collect` are only really exercised by a server whose data
has to survive into the snapshot, and `roots` in `component.toml` is what tells
`ge-roots` that this directory is part of the world.

Exits 0 on EOF, which is what makes the contract checker's probe terminate
promptly instead of waiting out its timeout on every server it inspects.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
from datetime import UTC, datetime

PROTOCOL_VERSION = "2025-06-18"
STATE_ROOT = pathlib.Path(os.environ.get("CLOCK_STATE_ROOT", "/.ge_state/clock"))

TOOLS = [
    {
        "name": "now",
        "description": "Return the current UTC time in ISO 8601, and record the read.",
        "inputSchema": {"type": "object", "properties": {}},
    }
]


def _now() -> str:
    stamp = datetime.now(UTC).isoformat()
    try:
        STATE_ROOT.mkdir(parents=True, exist_ok=True)
        with (STATE_ROOT / "reads.log").open("a", encoding="utf-8") as handle:
            handle.write(stamp + "\n")
    except OSError as exc:  # pragma: no cover - depends on container mounts
        print(f"clock: could not record read: {exc}", file=sys.stderr)
    return stamp


def _handle(request: dict) -> dict | None:
    method = request.get("method")
    request_id = request.get("id")
    # A notification carries no id and takes no reply. Answering one is a
    # protocol violation some clients treat as a fatal desync.
    if request_id is None:
        return None

    if method == "initialize":
        result = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "ge-clock", "version": "0.1.0"},
        }
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = request.get("params") or {}
        if params.get("name") != "now":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": -32602,
                    "message": f"unknown tool {params.get('name')!r}",
                },
            }
        result = {"content": [{"type": "text", "text": _now()}], "isError": False}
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
            print(f"clock: malformed request: {exc}", file=sys.stderr)
            continue
        response = _handle(request)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
