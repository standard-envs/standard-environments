"""Run evidence printed, masked, to the job's output: a Cloud Run job's disk goes with it."""

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import IO

from langchain_core.messages import BaseMessage, message_to_dict

from .redact import redact, redact_json

# Cloud Logging caps one LogEntry at 256 KiB; 50,000 characters is at most 200 KB of UTF-8.
CHUNK_CHARACTERS = 50_000
# The policy's private-key shape is its one shape that spans lines; a streamed key prints its mask
# at the opening marker and its lines are dropped up to the closing one, never held.
KEY_OPEN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
KEY_CLOSE = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
KEY_MASK = "[redacted:private-key]"
# After the child exits at most one pipe buffer (64 KiB) is left to read, and masking runs at
# about 0.07 s per 32,000 characters, so this drains it with room to spare.
DRAIN_SECONDS = 10


def emit(stage: str, text: str) -> None:
    """Print each line of `text`, masked, after its stage's name; a long line goes in parts."""
    # Review note (#27): text is masked as text. Recorded Claude output holds no credential-named
    # key with an object value, and redact_json changes 0 of its 123 rows, so a JSON pass here
    # would add work and catch nothing that occurs.
    for line in redact(text).splitlines():
        parts = [line[i : i + CHUNK_CHARACTERS] for i in range(0, len(line), CHUNK_CHARACTERS)]
        if len(parts) <= 1:
            _write(f"{stage} | {line}")
            continue
        for number, part in enumerate(parts, start=1):
            _write(f"{stage} | [{number}/{len(parts)}] {part}")


def _write(line: str) -> None:
    """Write one line in a single call, so lines from two reader threads never interleave."""
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def emit_messages(stage: str, messages: Iterable[BaseMessage]) -> None:
    """Print a deep agent's messages, one masked JSON object per line."""
    for message in messages:
        emit(stage, json.dumps(redact_json(message_to_dict(message)), default=str))


def emit_events(stage: str, text: str) -> None:
    """Print a JSON-lines stream with each event masked as a structure; other lines as text."""
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            # Review note (#27): a cut-off line goes through text masking only. Claude Code's
            # events carry strings, not credential objects: none of the 122 recorded lines do.
            emit(stage, line)
            continue
        emit(stage, json.dumps(redact_json(event), default=str))


class Printer:
    """Print a stream line by line as it arrives; a private key's lines are dropped, not held."""

    def __init__(self, stage: str, emit_text: Callable[[str, str], None] = emit, whole_blocks: bool = True) -> None:
        """Print under `stage` through `emit_text`; a JSON event is one line, so `whole_blocks=False`
        masks its keys within that line."""
        self.stage, self.emit_text, self.whole_blocks = stage, emit_text, whole_blocks
        self.in_key = False

    def feed(self, line: str) -> None:
        """Print one line masked, or drop it while a private key is open."""
        if self.whole_blocks and self.in_key:
            closing = KEY_CLOSE.search(line)
            if closing is None:
                return
            self.in_key, line = False, line[closing.end() :]
            if not line.strip():
                return
        # Only the last opener can be left open; earlier blocks on the line are masked whole.
        openers = list(KEY_OPEN.finditer(line)) if self.whole_blocks else []
        if openers and KEY_CLOSE.search(line, openers[-1].end()) is None:
            self.in_key = True
            line = line[: openers[-1].start()] + KEY_MASK
        self.emit_text(self.stage, line)

    def close(self) -> None:
        """End the stream; a key still open has already printed its mask."""
        self.in_key = False


def run_streamed(
    argv: Sequence[str],
    *,
    out_log: Path,
    out: Printer,
    err_log: Path | None = None,
    err: Printer | None = None,
    input: str | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Run `argv`, copying each output line to its log and printer; return its code.
    A leftover descendant cannot hold it past `DRAIN_SECONDS`; a reader that failed to write raises."""
    call = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL if input is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if err_log is None else subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    failures: list[Exception] = []
    readers = [_copy(call.stdout, out_log, out, failures)]
    if err_log is not None:
        readers.append(_copy(call.stderr, err_log, err or Printer("stderr"), failures))
    if input is not None and call.stdin is not None:
        with contextlib.suppress(BrokenPipeError), call.stdin:
            call.stdin.write(input)
    code = call.wait()
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(call.pid, signal.SIGKILL)
    # A descendant in a session of its own (pg_ctl starts one) can keep the output open past exit.
    # Review note (#27): a reader still masking at the deadline needs a line of about 4.7 MB at
    # 2.1 us a character; recorded executor lines top out at 3,968 characters.
    deadline = time.monotonic() + DRAIN_SECONDS
    for reader in readers:
        reader.join(max(0.0, deadline - time.monotonic()))
    if failures:
        raise failures[0]
    return code


def _copy(stream: IO[str] | None, log: Path, printer: Printer, failures: list[Exception]) -> threading.Thread:
    """Start a thread that writes `stream` to `log` and `printer`, recording what goes wrong."""

    def copy() -> None:
        """Copy to the end; on failure, record it and keep reading so the child never blocks."""
        assert stream is not None
        try:
            with log.open("w") as out:
                for line in stream:
                    out.write(line)
                    out.flush()
                    printer.feed(line)
            printer.close()
        except Exception as failed:
            failures.append(failed)
        finally:
            for _ in stream:
                pass

    reader = threading.Thread(target=copy, daemon=True)
    reader.start()
    return reader
