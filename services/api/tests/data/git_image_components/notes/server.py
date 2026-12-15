"""The `notes` MCP server: write and list short notes under its own state root.

Newline-delimited JSON-RPC 2.0 over stdio, hand-rolled for the same reason as
`clock` -- the MCP SDK would be several hundred megabytes of transitive install
per selected server.

This one exists as the *second* component. One component proves a composed
image can carry an MCP; two prove the parts that only appear in the plural:
that `ge-roots` unions two independent state roots, that `ge-mcp --list`
advertises both so the contract checker probes both, and that adding the second
rebuilds one layer rather than the image.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys

PROTOCOL_VERSION = "2025-06-18"
STATE_ROOT = pathlib.Path(os.environ.get("NOTES_STATE_ROOT", "/.ge_state/notes"))

TOOLS = [
    {
        "name": "write_note",
        "description": "Append a note to the store.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "list_notes",
        "description": "Return every note written so far, oldest first.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

_STORE = STATE_ROOT / "notes.txt"


def _write(text: str) -> str:
    try:
        STATE_ROOT.mkdir(parents=True, exist_ok=True)
        with _STORE.open("a", encoding="utf-8") as handle:
            handle.write(text.replace("\n", " ") + "\n")
    except OSError as exc:  # pragma: no cover - depends on container mounts
        return f"notes: could not write: {exc}"
    return "ok"


def _list() -> str:
    try:
        return _STORE.read_text(encoding="utf-8")
    except OSError:
        # An empty store is the normal state of a fresh container, not an
        # error, and reporting it as one would make every first call look
        # like a broken server.
        return ""


def _handle(request: dict) -> dict | None:
    method = request.get("method")
    request_id = request.get("id")
    if request_id is None:
        return None

    if method == "initialize":
        result = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "ge-notes", "version": "0.1.0"},
        }
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = request.get("params") or {}
        arguments = params.get("arguments") or {}
        tool = params.get("name")
        if tool == "write_note":
            text = _write(str(arguments.get("text", "")))
        elif tool == "list_notes":
            text = _list()
        else:
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32602, "message": f"unknown tool {tool!r}"},
            }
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
            print(f"notes: malformed request: {exc}", file=sys.stderr)
            continue
        response = _handle(request)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
