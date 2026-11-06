#!/usr/bin/env python3
"""Stateful newline-delimited MCP fixture for Harbor task-tool tests."""

import argparse
import fcntl
import json
import os
import sys
import time
from pathlib import Path
from typing import Any


def _send(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _receive() -> dict[str, Any]:
    line = sys.stdin.readline()
    if not line:
        raise EOFError
    message = json.loads(line)
    if not isinstance(message, dict):
        raise ValueError("message is not an object")
    return message


def _record(path: str | None, value: str) -> None:
    if path:
        with Path(path).open("a", encoding="utf-8") as stream:
            stream.write(value + "\n")


def _tools(count: int) -> list[dict[str, Any]]:
    base = [
        {
            "name": "increment",
            "description": "Increment the in-memory counter.",
            "inputSchema": {
                "type": "object",
                "properties": {"amount": {"type": "integer"}},
            },
        },
        {
            "name": "read_counter",
            "description": "Read the in-memory counter.",
            "inputSchema": {"type": "object", "properties": {}},
        },
    ]
    if count <= 2:
        return base[:count]
    return [
        {
            "name": f"tool_{index}",
            "description": f"Tool {index}",
            "inputSchema": {"type": "object"},
        }
        for index in range(count)
    ]


def main() -> int:
    """Serve the configured MCP fixture over standard input and output."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--protocol-version", default="2025-11-25")
    parser.add_argument("--order-file")
    parser.add_argument("--initialize-gate")
    parser.add_argument("--call-file")
    parser.add_argument("--pid-file")
    parser.add_argument("--paginate", action="store_true")
    parser.add_argument("--repeat-cursor", action="store_true")
    parser.add_argument("--notify", action="store_true")
    parser.add_argument("--ping", action="store_true")
    parser.add_argument("--unknown-request", action="store_true")
    parser.add_argument("--flood-stderr", action="store_true")
    parser.add_argument("--hang-tool", action="store_true")
    parser.add_argument("--malformed-tool", action="store_true")
    parser.add_argument("--mismatched-tool", action="store_true")
    parser.add_argument("--oversized-tool", action="store_true")
    parser.add_argument("--large-result", action="store_true")
    parser.add_argument("--stop-reading-after-list", action="store_true")
    parser.add_argument("--hybrid-tool", action="store_true")
    parser.add_argument("--boolean-id-tool", action="store_true")
    parser.add_argument("--boolean-init-id", action="store_true")
    parser.add_argument("--exit-tool", action="store_true")
    parser.add_argument("--is-error", action="store_true")
    parser.add_argument("--rpc-error", action="store_true")
    parser.add_argument("--rich-result", action="store_true")
    parser.add_argument("--tool-count", type=int, default=2)
    parser.add_argument("--tool-name")
    parser.add_argument("--long-tool-name", action="store_true")
    parser.add_argument("--schema-mode", choices=("missing", "string"))
    args = parser.parse_args()
    if args.pid_file:
        Path(args.pid_file).write_text(str(os.getpid()), encoding="utf-8")
    counter = 0

    initialize = _receive()
    _record(args.order_file, str(initialize.get("method")))
    if args.initialize_gate:
        with open(args.initialize_gate, encoding="utf-8") as gate:
            gate.read(1)
    if args.notify:
        _send({"jsonrpc": "2.0", "method": "notifications/message", "params": {}})
    if args.ping:
        _send({"jsonrpc": "2.0", "id": "server-ping", "method": "ping"})
        answer = _receive()
        _record(args.order_file, f"ping:{answer.get('id')}:{answer.get('result')}")
    if args.unknown_request:
        _send({"jsonrpc": "2.0", "id": "server-unknown", "method": "roots/list"})
        answer = _receive()
        _record(
            args.order_file,
            f"unknown:{answer.get('error', {}).get('code')}",
        )
    _send(
        {
            "jsonrpc": "2.0",
            "id": True if args.boolean_init_id else initialize.get("id"),
            "result": {
                "protocolVersion": args.protocol_version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "fixture", "version": "1"},
            },
        }
    )
    initialized = _receive()
    _record(args.order_file, str(initialized.get("method")))

    tools = _tools(args.tool_count)
    if args.tool_name and tools:
        tools[0]["name"] = args.tool_name
    if args.long_tool_name and tools:
        tools[0]["name"] = "original_" + "z" * 20_000
    if args.schema_mode == "missing" and tools:
        del tools[0]["inputSchema"]
    elif args.schema_mode == "string" and tools:
        tools[0]["inputSchema"] = "not-an-object"
    result: dict[str, Any]
    while True:
        try:
            request = _receive()
        except EOFError:
            return 0
        method = request.get("method")
        request_id = request.get("id")
        if args.notify:
            _send({"jsonrpc": "2.0", "method": "notifications/progress"})
        if method == "tools/list":
            cursor = (request.get("params") or {}).get("cursor")
            if args.paginate and cursor is None:
                result = {"tools": tools[:1], "nextCursor": "page-2"}
            elif args.repeat_cursor:
                result = {"tools": tools[1:], "nextCursor": "page-2"}
            else:
                result = {"tools": tools[1:] if args.paginate else tools}
            _send({"jsonrpc": "2.0", "id": request_id, "result": result})
            if args.stop_reading_after_list:
                fcntl.fcntl(sys.stdin.fileno(), fcntl.F_SETPIPE_SZ, 4096)
                os.close(sys.stdout.fileno())
                while True:
                    time.sleep(1)
            continue
        if method != "tools/call":
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": "Method not found"},
                }
            )
            continue
        params = request.get("params") or {}
        name = params.get("name")
        _record(args.call_file, str(name))
        if args.hang_tool:
            while sys.stdin.read(1):
                pass
            return 0
        if args.exit_tool:
            return 3
        if args.malformed_tool:
            sys.stdout.write("{not-json\n")
            sys.stdout.flush()
            continue
        if args.mismatched_tool:
            _send({"jsonrpc": "2.0", "id": "wrong", "result": {}})
            continue
        if args.hybrid_tool:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "notifications/message",
                    "result": {},
                }
            )
            continue
        if args.boolean_id_tool:
            _send({"jsonrpc": "2.0", "id": True, "result": {}})
            continue
        if args.oversized_tool:
            sys.stdout.write("{" + "x" * (8 * 1024 * 1024) + "\n")
            sys.stdout.flush()
            continue
        if args.flood_stderr:
            sys.stderr.write("fixture stderr\n" * 100_000)
            sys.stderr.flush()
        if args.rpc_error:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32603, "message": "fixture RPC error"},
                }
            )
            continue
        if args.large_result:
            result = {"content": [{"type": "text", "text": "x" * 100_000}]}
        elif args.rich_result:
            result = {
                "content": [
                    {"type": "image", "data": "aGVsbG8=", "mimeType": "image/png"},
                    {"type": "resource", "resource": {"uri": "fixture://one"}},
                ],
                "structuredContent": {"counter": counter},
                "isError": False,
            }
        elif args.is_error:
            result = {
                "content": [{"type": "text", "text": "ordinary tool error"}],
                "isError": True,
            }
        elif name == "increment":
            counter += int((params.get("arguments") or {}).get("amount", 1))
            result = {"content": [{"type": "text", "text": str(counter)}]}
        else:
            result = {"content": [{"type": "text", "text": str(counter)}]}
        _send({"jsonrpc": "2.0", "id": request_id, "result": result})


if __name__ == "__main__":
    raise SystemExit(main())
