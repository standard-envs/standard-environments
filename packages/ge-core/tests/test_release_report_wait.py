"""scripts/release_report_wait.py: Deploy's and the operator's wait on a VM's report."""

from __future__ import annotations

import importlib.util
import threading
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "release_report_wait.py"


def _module():
    """Load the waiter module from its script path."""
    spec = importlib.util.spec_from_file_location("release_report_wait", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@dataclass
class _Message:
    """One received report, shaped as the Pub/Sub client hands it over."""

    data: bytes
    attributes: dict[str, str]
    acked: bool = False

    def ack(self) -> None:
        """Record the ack."""
        self.acked = True


@dataclass
class _Stream:
    """A StreamingPull that delivers its messages at once and records the cancel."""

    messages: list[_Message]
    subscriptions: list[str] = field(default_factory=list)
    cancelled: bool = False

    def __call__(self, subscription: str, callback: Any) -> _Stream:
        """Subscribe: deliver every message to *callback*, then act as the future."""
        self.subscriptions.append(subscription)
        for message in self.messages:
            callback(message)
        return self

    def cancel(self) -> None:
        """Record that the waiter ended the stream."""
        self.cancelled = True

    def result(self) -> None:
        """A cancelled stream ends with nothing to report."""

    def add_done_callback(self, callback: Any) -> None:
        """Keep nothing: this stream never ends by itself."""

    def done(self) -> bool:
        """It has not ended by itself."""
        return False


class _RefusedStream(_Stream):
    """A StreamingPull the server refused, as for a token without subscriber rights."""

    def __init__(self) -> None:
        super().__init__([])

    def add_done_callback(self, callback: Any) -> None:
        """Already ended, so the callback runs at once, as `concurrent.futures` does."""
        callback(self)

    def done(self) -> bool:
        """It ended by itself."""
        return True

    def exception(self) -> Exception:
        """The error the stream ended with."""
        return PermissionError("403 permission denied on the subscription")


class _NoBlockEvent(threading.Event):
    """An Event whose wait fails instead of blocking until its deadline."""

    def wait(self, timeout: float | None = None) -> bool:
        """Return at once if set; fail where the real wait would block."""
        assert self.is_set(), f"the wait would block for its {timeout}s deadline"
        return True


@dataclass
class _Client:
    """A SubscriberClient over one stream that records whether it was closed."""

    stream: _Stream
    closed: bool = False

    def subscribe(self, subscription: str, callback: Any) -> _Stream:
        """Open the stream, as SubscriberClient.subscribe does."""
        return self.stream(subscription, callback)

    def close(self) -> None:
        """Record the close."""
        self.closed = True

    def __enter__(self) -> _Client:
        """Hand back the client, as SubscriberClient does."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Close on leaving the block, as SubscriberClient does."""
        self.close()


SUB = "projects/p/subscriptions/ge-dev-zero-release-reports"


def test_an_earlier_attempts_report_is_acked_and_passed_over() -> None:
    """Only the text this release asks for ends the wait; every message is acked."""
    module = _module()
    old = _Message(b"running img attempt one", {"vm": "zero"})
    new = _Message(b"running img attempt two", {"vm": "zero"})
    stream = _Stream([old, new])
    report, last = module.wait_for_report(
        stream, SUB, lambda text, _: text == "running img attempt two", 5
    )
    assert report == "running img attempt two"
    assert last == "running img attempt two"
    assert old.acked and new.acked
    assert stream.subscriptions == [SUB] and stream.cancelled


def test_the_main_vm_report_is_matched_by_the_generation_it_answers() -> None:
    """A report with the same text for another generation does not answer this write."""
    module = _module()
    stream = _Stream(
        [
            _Message(b"abc1234 healthy", {"vm": "main", "generation": "7"}),
            _Message(b"abc1234 failed:api", {"vm": "main", "generation": "8"}),
        ]
    )
    assert module.wait_for_report(
        stream, SUB, lambda _, attributes: attributes.get("generation") == "8", 5
    ) == (
        "abc1234 failed:api",
        "abc1234 failed:api",
    )


def test_no_answer_by_the_deadline_returns_none_with_the_last_report() -> None:
    """No answer by the deadline returns None; the last text seen goes in the error."""
    module = _module()
    stream = _Stream([_Message(b"could not start img; keeping old", {"vm": "zero"})])
    assert module.wait_for_report(
        stream, SUB, lambda text, _: text == "running img", 0.01
    ) == (
        None,
        "could not start img; keeping old",
    )
    assert stream.cancelled


def test_main_prints_the_report_or_fails_naming_the_last(monkeypatch, capsys) -> None:
    """The exit status and output set-release.sh and set-zero-release.sh read."""
    module = _module()
    monkeypatch.setenv("GE_RELEASE_WAIT_TOKEN", "ya29.fake")
    tokens: list[str] = []

    def client(token: str) -> _Client:
        """Record the token the waiter was given and hand back a client."""
        tokens.append(token)
        return _Client(_Stream([_Message(b"running img attempt a1", {"vm": "zero"})]))

    monkeypatch.setattr(module, "_client", client)
    assert module.main([SUB, "--timeout", "5", "--text", "running img attempt a1"]) == 0
    assert capsys.readouterr().out == "running img attempt a1\n"
    assert (
        module.main([SUB, "--timeout", "0.01", "--text", "running img attempt a2"]) == 1
    )
    assert "the last said: running img attempt a1" in capsys.readouterr().err
    assert tokens == ["ya29.fake", "ya29.fake"]


def test_a_stream_that_ends_by_itself_fails_at_once_naming_its_error(
    monkeypatch, capsys
) -> None:
    """A refused grant ends the stream before any report: the wait does not run out
    its deadline, and the error names the cause rather than a missing report."""
    module = _module()
    monkeypatch.setenv("GE_RELEASE_WAIT_TOKEN", "ya29.fake")
    monkeypatch.setattr(module, "_client", lambda token: _Client(_RefusedStream()))
    monkeypatch.setattr(module, "threading", SimpleNamespace(Event=_NoBlockEvent))

    status = module.main([SUB, "--timeout", "30", "--generation", "8"])

    assert status == 1
    assert "403 permission denied on the subscription" in capsys.readouterr().err


def test_one_match_rule_is_required() -> None:
    """A wait names the text or the generation it waits for, never neither."""
    with pytest.raises(SystemExit):
        _module().main([SUB, "--timeout", "5"])


@pytest.mark.parametrize(
    ("messages", "argv"),
    [
        (
            [_Message(b"running img attempt a1", {"vm": "zero"})],
            ["--text", "running img attempt a1"],
        ),
        ([], ["--text", "running img attempt a1"]),
        (None, ["--generation", "8"]),
    ],
    ids=["answered", "deadline", "stream ended"],
)
def test_the_client_is_closed_however_the_wait_ends(
    monkeypatch, messages: list[_Message] | None, argv: list[str]
) -> None:
    """The client keeps its channel open until it is closed, so the wait closes it on
    every outcome."""
    from google.cloud import pubsub_v1

    module = _module()
    monkeypatch.setenv("GE_RELEASE_WAIT_TOKEN", "ya29.fake")
    client = _Client(_RefusedStream() if messages is None else _Stream(messages))
    monkeypatch.setattr(pubsub_v1, "SubscriberClient", lambda credentials: client)

    module.main([SUB, "--timeout", "0.01", *argv])

    assert client.closed
