"""Standard-library-only lifecycle shared by uploaded native runtime runners."""

import argparse
import asyncio
import json
import logging
import os
import signal
import time
from pathlib import Path


def cancel(directory):
    directory = Path(directory)
    try:
        pid = int((directory / "runtime.pid").read_text())
        command = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        if pid > 1 and os.getpgid(pid) == pid and str(directory).encode() in command:
            os.killpg(pid, signal.SIGTERM)
            deadline = time.monotonic() + 5
            while (directory / "runtime.pid").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            if (directory / "runtime.pid").exists():
                os.killpg(pid, signal.SIGKILL)
    except (FileNotFoundError, ProcessLookupError):
        pass


class Runtime:
    def __init__(self, directory, allowed_env):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        # Drop ambient provider, proxy, tracing, dotenv, and cloud credentials.
        keep = {key: os.environ[key] for key in allowed_env if key in os.environ}
        for key in ("PATH", "LANG", "LC_ALL", "PYTHONPATH"):
            if key in os.environ:
                keep[key] = os.environ[key]
        os.environ.clear()
        os.environ.update(keep)
        self.secrets = [
            value
            for key, value in keep.items()
            if value and ("KEY" in key or "TOKEN" in key)
        ]

    def redact(self, text):
        for value in self.secrets:
            text = text.replace(value, "[REDACTED]")
        return text

    def write(self, name, value):
        path = self.directory / name
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(
            self.redact(json.dumps(value, ensure_ascii=False, default=self.serialize))
        )
        temporary.replace(path)

    @staticmethod
    def serialize(value):
        if hasattr(value, "model_dump"):
            return value.model_dump(mode="json")
        raise TypeError(f"Unsupported native value: {type(value).__name__}")

    def log(self, message):
        with (self.directory / "native.log").open("a") as output:
            output.write(self.redact(message))


async def run(args, execute, allowed_env):
    runtime = Runtime(args.output_dir, allowed_env)
    if os.getpgrp() != os.getpid():
        os.setsid()
    pidfile = runtime.directory / "runtime.pid"
    pidfile.write_text(str(os.getpid()))
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    assert task is not None
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    loop.add_signal_handler(signal.SIGINT, task.cancel)

    class Capture(logging.Handler):
        def emit(self, record):
            runtime.log(self.format(record) + "\n")

    logging.basicConfig(level=logging.INFO, handlers=[Capture()], force=True)
    native = None
    try:
        payload = json.loads(Path(args.input).read_text())
        async with asyncio.timeout(args.timeout) as deadline:
            native = await execute(payload, runtime)
        if deadline.expired():
            native["status"] = "timeout"
        return 0 if native.get("status") == "completed" else 1
    except BaseException as error:
        status = (
            "timeout"
            if isinstance(error, TimeoutError)
            else "cancelled"
            if isinstance(error, asyncio.CancelledError)
            else "error"
        )
        details = {
            "status": status,
            "type": type(error).__name__,
            "message": str(error),
        }
        runtime.write("runtime-error.json", details)
        # Specialized runner can persist incremental native output to this file.
        path = runtime.directory / "native.json"
        native = json.loads(path.read_text()) if path.exists() else {}
        native.update(status=status, error=details)
        return 130 if status == "cancelled" else 1
    finally:
        if native is not None:
            runtime.write("native.json", native)
        pidfile.unlink(missing_ok=True)


def main(execute, allowed_env):
    parser = argparse.ArgumentParser()
    parser.add_argument("--cancel")
    parser.add_argument("--input")
    parser.add_argument("--output-dir")
    parser.add_argument("--timeout", type=int, default=10800)
    args = parser.parse_args()
    if args.cancel:
        cancel(args.cancel)
        return 0
    if not args.input or not args.output_dir:
        parser.error("--input and --output-dir are required")
    return asyncio.run(run(args, execute, allowed_env))
