"""Stdio MCP relay through files visible on both sides of the sandbox mount."""

import json
import os
import sys
import time
from pathlib import Path
from uuid import uuid4

MAX_MESSAGE = 4 * 1024 * 1024


def tool_decision(message: object, tools: list[str]) -> dict[str, str]:
    """Deny every native tool except calls to the declared GE MCP tools."""
    call = message.get("toolCall") if isinstance(message, dict) else None
    call = call if isinstance(call, dict) else {}
    arguments = call.get("args")
    arguments = arguments if isinstance(arguments, dict) else {}
    allowed = (
        call.get("name") == "call_mcp_tool"
        and arguments.get("ServerName") == "ge"
        and arguments.get("ToolName") in tools
    )
    return {
        "decision": "auto_approve" if allowed else "deny",
        "reason": "Only GE tools are enabled",
    }


def main() -> None:
    """Relay bounded messages without giving the native child the broker capability."""
    if sys.argv[1] == "--guard":
        try:
            decision = tool_decision(json.load(sys.stdin), json.loads(sys.argv[2]))
        except Exception:
            decision = {"decision": "deny", "reason": "Invalid GE tool request"}
        print(json.dumps(decision))
        return
    root = Path(sys.argv[1])
    while line := sys.stdin.readline(MAX_MESSAGE + 1):
        if len(line.encode()) > MAX_MESSAGE:
            raise ValueError("MCP message exceeds its limit")
        message = json.loads(line)
        if not isinstance(message, dict):
            raise ValueError("Invalid MCP message")
        message["_ge_epoch"] = (root / "epoch").read_text()
        request_id = uuid4().hex
        request = root / f"{request_id}.request"
        response = root / f"{request_id}.response"
        temporary = root / f"{request_id}.partial"
        temporary.write_text(json.dumps(message))
        temporary.replace(request)
        deadline = time.monotonic() + 125
        while not response.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError("GE MCP broker did not respond")
            time.sleep(0.02)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(response, flags)) as stream:
            value = stream.read(MAX_MESSAGE + 1)
        response.unlink()
        if len(value.encode()) > MAX_MESSAGE:
            raise ValueError("MCP response exceeds its limit")
        if "id" in message:
            print(value, flush=True)


if __name__ == "__main__":
    main()
