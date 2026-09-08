"""Standalone boundary runner, executed only by the pinned upstream Python.

No ge-core or worker Harbor imports belong here. In particular Responses is
loaded directly: upstream ships it but omits it from AGENT_REGISTRY.
"""

import argparse
import asyncio
import importlib
import json
import os
import signal
import sys
import time
from pathlib import Path

VARIANTS = (
    "loop_agent",
    "loop_truncated_tools_agent",
    "react_toolbelt_agent",
    "singleshot_agent",
    "responses_agent",
)


def cancel(directory: Path) -> None:
    try:
        pid = int((directory / "runtime.pid").read_text())
        # Runner session/group leader is recorded only after setsid succeeds.
        command = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        if pid > 1 and os.getpgid(pid) == pid and str(directory).encode() in command:
            os.killpg(pid, signal.SIGTERM)
            # Allow the native loop to return its partial trajectory and the
            # boundary finally-block to flush artifacts before downloading.
            deadline = time.monotonic() + 5
            while (directory / "runtime.pid").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            if (directory / "runtime.pid").exists():
                os.killpg(pid, signal.SIGKILL)
    except (FileNotFoundError, ProcessLookupError):
        return


async def execute(args: argparse.Namespace) -> int:
    directory = Path(args.output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    if os.getpgrp() != os.getpid():
        os.setsid()
    (directory / "runtime.pid").write_text(str(os.getpid()))
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    loop.add_signal_handler(signal.SIGINT, task.cancel)
    input_path = Path(args.input)
    payload = json.loads(input_path.read_text())
    # Credentials exist only in environment/in-memory input, never input.json.
    payload["mcp_gateway_auth_token"] = os.getenv("GE_ARCHIPELAGO_MCP_AUTH_TOKEN")
    payload["mcp_gateway_actor_id"] = os.getenv("GE_ARCHIPELAGO_MCP_ACTOR_ID")
    native = None
    final_answer = None
    secrets = [
        value
        for key, value in os.environ.items()
        if value and (key.endswith("KEY") or key.endswith("TOKEN"))
    ]

    def redact(text: str) -> str:
        for value in secrets:
            text = text.replace(value, "[REDACTED]")
        return text

    try:
        from loguru import logger
        from runner.agents.models import AgentRunInput

        def capture(message):
            nonlocal final_answer
            if message.record["extra"].get("message_type") == "final_answer":
                final_answer = message.record["message"]
            with (directory / "native.log").open("a") as log:
                log.write(redact(str(message)))

        logger.remove()
        logger.add(capture, serialize=True)
        # Direct import preserves each implementation and native configuration
        # defaults. Do not invoke Archipelago's sandbox/orchestration runner.
        implementation = importlib.import_module(f"runner.agents.{args.variant}.main")
        async with asyncio.timeout(args.timeout) as deadline:
            output = await implementation.run(AgentRunInput.model_validate(payload))
        native = json.loads(output.model_dump_json())
        if deadline.expired():
            # Some native loops catch CancelledError and return partial output.
            # Keep that output and identify the outer deadline distinctly.
            native["runtime_status"] = "timeout"
        if native.get("final_answer") is None:
            native["final_answer"] = final_answer
        return (
            0 if native.get("status") == "completed" and not deadline.expired() else 1
        )
    except BaseException as error:
        status = "cancelled" if isinstance(error, asyncio.CancelledError) else "error"
        details = {
            "type": type(error).__name__,
            "message": redact(str(error)),
            "status": status,
        }
        (directory / "runtime-error.json").write_text(json.dumps(details, indent=2))
        native = {
            "messages": payload["initial_messages"],
            "status": status,
            "final_answer": final_answer,
            "usage": None,
            "error": details,
            "runtime_status": "timeout" if isinstance(error, TimeoutError) else status,
        }
        return 130 if status == "cancelled" else 1
    finally:
        if native is not None:
            temporary = directory / "native.json.tmp"
            temporary.write_text(redact(json.dumps(native, ensure_ascii=False)))
            temporary.replace(directory / "native.json")
        (directory / "runtime.pid").unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cancel")
    parser.add_argument("--variant", choices=VARIANTS)
    parser.add_argument("--input")
    parser.add_argument("--output-dir")
    parser.add_argument("--timeout", type=int, default=10800)
    args = parser.parse_args()
    if args.cancel:
        cancel(Path(args.cancel))
        return 0
    if not all((args.variant, args.input, args.output_dir)):
        parser.error("--variant, --input and --output-dir are required")
    return asyncio.run(execute(args))


if __name__ == "__main__":
    sys.exit(main())
