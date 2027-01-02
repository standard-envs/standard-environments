"""Minimal deterministic stdio MCP server for tests.

State lives in a counter file under the directory given as argv[1], like an
MCP server persisting to app_data/.
"""

import json
import sys
from pathlib import Path

state = Path(sys.argv[1]) / "counter"


def call(name, args):
    """Run tool ``name`` with ``args`` and return its MCP result."""
    if name == "incr":
        n = int(state.read_text()) if state.exists() else 0
        by = args.get("by", 1)
        if not isinstance(by, int) or isinstance(by, bool):
            raise TypeError(f"incr: 'by' must be an integer, not {by!r}")
        n += by
        state.write_text(str(n))
        return {"content": [{"type": "text", "text": str(n)}]}
    if name == "echo":
        text = args.get("text", "")
        if not isinstance(text, str):
            raise TypeError(f"echo: 'text' must be a string, not {text!r}")
        return {"content": [{"type": "text", "text": text}]}
    raise ValueError(name)


for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue  # notification
    method = msg["method"]
    if method == "initialize":
        result = {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake", "version": "0"},
        }
    elif method == "tools/list":
        by = {"by": {"type": "integer", "description": "How much to add (1)."}}
        text = {"text": {"type": "string", "description": "The text to return."}}
        result = {
            "tools": [
                {
                    "name": "incr",
                    "description": "Increment the counter and return its new value.",
                    "inputSchema": {"type": "object", "properties": by},
                },
                {
                    "name": "echo",
                    "description": "Return the given text.",
                    "inputSchema": {"type": "object", "properties": text},
                },
            ]
        }
    elif method == "tools/call":
        try:
            params = msg.get("params")
            if not isinstance(params, dict):
                raise TypeError(f"params must be an object, not {params!r}")
            args = params.get("arguments")
            if args is None:  # only a missing or null value means no arguments
                args = {}
            if not isinstance(args, dict):
                raise TypeError(f"arguments must be an object, not {args!r}")
            result = call(params.get("name"), args)
        # Review, shown invalid: protocol 2025-06-18, which this server speaks, lists
        # invalid arguments as a JSON-RPC protocol error (-32602), not an isError one.
        except (ValueError, TypeError) as bad:
            # MCP's answer to an unknown tool or bad arguments; the server goes on.
            what = f"Unknown tool: {bad}" if isinstance(bad, ValueError) else str(bad)
            error = {"code": -32602, "message": what}
            sys.stdout.write(
                json.dumps({"jsonrpc": "2.0", "id": msg["id"], "error": error}) + "\n"
            )
            sys.stdout.flush()
            continue
    else:
        result = {}
    sys.stdout.write(
        json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\n"
    )
    sys.stdout.flush()
