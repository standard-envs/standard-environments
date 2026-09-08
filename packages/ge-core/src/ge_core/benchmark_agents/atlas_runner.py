"""Launch the unmodified Atlas HTTP process for one Harbor trial."""

import asyncio
import importlib
import json
import os
import socket
import sys
from contextlib import suppress
from pathlib import Path

main = importlib.import_module(
    f"{__package__}.process_runtime" if __package__ else "process_runtime"
).main


async def request(port, path, payload=None):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        data = json.dumps(payload).encode() if payload is not None else b""
        method = "POST" if payload is not None else "GET"
        writer.write(
            (
                f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n"
            ).encode()
            + data
        )
        await writer.drain()
        headers = (await reader.readuntil(b"\r\n\r\n")).decode("latin1")
        status = int(headers.split(" ", 2)[1])
        fields = {
            line.split(":", 1)[0].lower(): line.split(":", 1)[1].strip()
            for line in headers.split("\r\n")[1:]
            if ":" in line
        }
        if "content-length" in fields:
            body = await reader.readexactly(int(fields["content-length"]))
        else:
            # Express res.json always supplies a content length; don't silently
            # parse chunk framing as JSON if its server contract changes.
            raise ValueError("Atlas HTTP response omitted Content-Length")
        value = json.loads(body)
        if status != 200:
            raise RuntimeError(f"Atlas HTTP status {status}: {value}")
        return value
    finally:
        writer.close()
        await writer.wait_closed()


def normalize(events, initial_messages):
    # Deliberately standalone: this runtime cannot import GE or worker Harbor.
    if not isinstance(events, list) or any(
        not isinstance(event, dict) for event in events
    ):
        raise ValueError("Atlas must return an array of native events")
    messages = [
        *initial_messages,
        *[event["data"] for event in events if event.get("type") == "message"],
    ]
    errors = [event["data"] for event in events if event.get("type") == "error"]
    final = messages[-1] if messages else {}
    complete = final.get("role") == "assistant" and not final.get("tool_calls")
    return {
        "events": events,
        "messages": messages,
        "errors": errors,
        "status": "error" if errors else "completed" if complete else "incomplete",
        "final_answer": final.get("content") if complete and not errors else None,
    }


async def execute(payload, runtime):
    source = Path(os.environ["GE_ATLAS_SOURCE"])
    # Upstream searches ancestors for .env. An image with an ambient dotenv
    # file is unsupported: credentials must come solely from the trial route.
    if any((directory / ".env").exists() for directory in (source, *source.parents)):
        raise ValueError("Atlas runtime source ancestors must not contain .env files")
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    env = dict(os.environ, PORT=str(port))
    child = await asyncio.create_subprocess_exec(
        "node",
        str(source / "dist/index.js"),
        cwd=runtime.directory,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )

    async def capture():
        assert child.stdout is not None
        pending = b""
        while chunk := await child.stdout.read(8192):
            pending += chunk
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                runtime.log(line.decode(errors="replace") + "\n")
        if pending:
            runtime.log(pending.decode(errors="replace"))

    output = asyncio.create_task(capture())
    runtime.write(
        "native.json",
        {"status": "running", "messages": payload["request"]["messages"], "events": []},
    )
    try:
        async with asyncio.timeout(30):
            while True:
                if child.returncode is not None:
                    raise RuntimeError(
                        f"Atlas server exited during startup: {child.returncode}"
                    )
                try:
                    await request(port, "/health")
                    break
                except (ConnectionError, OSError):
                    await asyncio.sleep(0.1)
        events = await request(port, "/v2/mcp_eval/run_agent", payload["request"])
        return normalize(events, payload["request"]["messages"])
    finally:
        if child.returncode is None:
            # Group cancellation may already have stopped Node.
            with suppress(ProcessLookupError):
                child.terminate()
            try:
                await asyncio.wait_for(child.wait(), timeout=3)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    child.kill()
                await child.wait()
        await output
        # Retain redacted partial-work logs when the buffered response is lost;
        # remove only this trial's raw server logs after collection.
        logs = runtime.directory / "logs"
        if logs.exists():
            with (runtime.directory / "native-server.log").open("w") as destination:
                for path in sorted(logs.glob("server_*.log")):
                    destination.write(runtime.redact(path.read_text()))
                    path.unlink()


if __name__ == "__main__":
    sys.exit(
        main(
            execute,
            [
                "LLM_BASE_URL",
                "LLM_API_KEY",
                "MCP_SANDBOX_URL",
                "GE_ATLAS_SOURCE",
                "LOG_LEVEL",
                "TOOL_CALL_TIMEOUT_MS",
                "LIST_TOOLS_TIMEOUT_MS",
                "LLM_TIMEOUT_MS",
            ],
        )
    )
