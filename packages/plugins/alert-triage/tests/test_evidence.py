import json
import sys
import threading

import pytest
from alert_triage.evidence import Printer, emit, emit_events, emit_messages, run_streamed
from langchain_core.messages import AIMessage


def test_a_credential_object_under_a_sensitive_key_is_masked_in_a_message(capsys):
    """A credential object under a sensitive key is masked in a message."""
    call = {"name": "x", "args": {"api_key": {"value": "opaque-credential-7c1"}}, "id": "1"}
    emit_messages("fixer", [AIMessage(content="", tool_calls=[call])])
    out = capsys.readouterr().out
    assert "opaque-credential-7c1" not in out
    assert out.startswith("fixer | {") and "[redacted:keyed]" in out


def test_a_credential_object_under_a_sensitive_key_is_masked_in_an_event(capsys):
    """A credential object under a sensitive key is masked in an event."""
    emit_events("executor", json.dumps({"api_key": {"value": "opaque-credential-7c1"}}) + "\nnot json\n")
    out = capsys.readouterr().out
    assert "opaque-credential-7c1" not in out
    assert 'executor | {"api_key": "[redacted:keyed]"}' in out
    assert "executor | not json" in out


def test_a_long_line_is_split_below_cloud_loggings_entry_limit(capsys):
    """A long line is split below cloud loggings entry limit."""
    line = "".join(chr(ord("a") + i % 26) for i in range(500_000))
    emit("fixer", line)
    printed = capsys.readouterr().out.splitlines()
    assert len(printed) > 1
    assert all(len(p.encode()) < 256 * 1024 for p in printed)
    assert "".join(p.split("] ", 1)[1] for p in printed) == line


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_reader_that_fails_still_drains_the_child(run_dir):
    # More output than a pipe holds: with nobody reading, the child would block forever.
    """A reader that fails still drains the child."""

    class Broken(Printer):
        """A printer whose feed fails, as when stdout is gone."""

        def feed(self, line):
            """Raise as if stdout were closed."""
            raise OSError("stdout is gone")

    loud = [sys.executable, "-c", "print(('y' * 99 + chr(10)) * 4000, end='')"]
    call = threading.Thread(
        target=run_streamed,
        args=(loud,),
        kwargs={"out_log": run_dir / "out.log", "out": Broken("x")},
        daemon=True,
    )
    call.start()
    call.join(10)
    assert not call.is_alive()


def test_a_stream_that_ends_inside_a_private_key_prints_no_key(capsys):
    """A stream that ends inside a private key prints no key."""
    body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7"
    printer = Printer("gate")
    for line in ("collected 4 tests\n", "-----BEGIN PRIVATE KEY-----\n", f"{body}\n"):
        printer.feed(line)
    printer.close()
    out = capsys.readouterr().out
    assert "gate | collected 4 tests" in out
    assert body not in out


def test_a_long_hold_is_linear(capsys):
    """A long hold is linear."""
    import time

    printer = Printer("gate")
    printer.feed("-----BEGIN PRIVATE KEY-----\n")
    started = time.perf_counter()
    for _ in range(40_000):
        printer.feed("A" * 99 + "\n")
    assert time.perf_counter() - started < 1


def test_json_events_are_never_held(capsys):
    # One event is one line, so a key header in a grep result must not hold later events back.
    """Json events are never held."""
    printer = Printer("executor", emit_events, whole_blocks=False)
    printer.feed('{"type": "user", "text": "-----BEGIN PRIVATE KEY-----"}\n')
    printer.feed('{"type": "result", "session_id": "s-9"}\n')
    assert "s-9" in capsys.readouterr().out


def test_a_private_key_block_is_never_held_in_memory(capsys):
    """A private key block is never held in memory."""
    import tracemalloc

    printer = Printer("gate")
    tracemalloc.start()
    printer.feed("-----BEGIN PRIVATE KEY-----\n")
    for _ in range(20_000):
        printer.feed("A" * 999 + "\n")
    printer.feed("-----END PRIVATE KEY----- after the key\n")
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    out = capsys.readouterr().out
    assert peak < 5_000_000
    assert "gate | [redacted:private-key]" in out
    assert "after the key" in out
    assert "A" * 999 not in out


def test_a_line_ending_in_a_second_unclosed_key_drops_its_body(capsys):
    """A line ending in a second unclosed key drops its body."""
    body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7"
    printer = Printer("gate")
    printer.feed("-----BEGIN PRIVATE KEY-----x-----END PRIVATE KEY----- then -----BEGIN PRIVATE KEY-----\n")
    printer.feed(f"{body}\n")
    printer.feed("-----END PRIVATE KEY----- tail\n")
    out = capsys.readouterr().out
    assert body not in out
    assert "gate |  tail" in out


def test_a_reader_that_cannot_write_its_log_fails_the_run(run_dir):
    # A missing report must not read as a finished review.
    """A reader that cannot write its log fails the run."""
    (run_dir / "report.json").mkdir()
    with pytest.raises(OSError):
        run_streamed(
            [sys.executable, "-c", "print('{}')"],
            out_log=run_dir / "report.json",
            out=Printer("review"),
        )
