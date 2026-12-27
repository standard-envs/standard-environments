"""Print the release VM's matching report or exit 1 on timeout or a broken stream."""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
import threading
from collections.abc import Callable
from time import monotonic
from typing import Any

#: The subscription and callback return a StreamingPullFuture.
Subscribe = Callable[[str, Callable[[Any], None]], Any]


class StreamEnded(Exception):
    """The report stream ended by itself, as on a refused token or grant."""


def wait_for_report(
    subscribe: Subscribe,
    subscription: str,
    answers: Callable[[str, dict[str, str]], bool],
    timeout: float,
) -> tuple[str | None, str]:
    """The report *answers* accepts, or None at *timeout*, and the last text seen;
    StreamEnded if the stream ends first. Each message is acked as it arrives."""
    deadline = monotonic() + timeout
    lock = threading.Lock()
    found = threading.Event()
    seen: dict[str, str | None] = {"match": None, "last": ""}

    def receive(message: Any) -> None:
        """Ack one report and keep it when it answers this release."""
        text = bytes(message.data).decode()
        message.ack()
        matches = answers(text, dict(message.attributes))
        with lock:
            if found.is_set() or monotonic() >= deadline:
                return
            seen["last"] = text
            if matches:
                seen["match"] = text
                found.set()

    future = subscribe(subscription, receive)
    future.add_done_callback(lambda _: found.set())
    found.wait(max(0, deadline - monotonic()))
    with lock:
        found.set()
        if seen["match"] is None and future.done():
            raise StreamEnded(str(future.exception() or "the stream ended"))
    # Drain queued acks within the same budget. Process exit frees the client.
    # Explicit close waited 7 s on a refused endpoint (PR 4210).
    future.cancel()
    with contextlib.suppress(Exception):
        future.result(timeout=max(0, deadline - monotonic()))
    return seen["match"], seen["last"] or ""


def _subscribe(token: str) -> Subscribe:
    """A StreamingPull subscriber acting with *token*, the caller's gcloud token."""
    from google.cloud.pubsub_v1 import SubscriberClient
    from google.oauth2.credentials import Credentials

    client = SubscriberClient(credentials=Credentials(token))
    # Let in-flight callbacks finish before signalling a broken stream (pubsub 2.42.0).
    return lambda subscription, callback: client.subscribe(
        subscription, callback, await_callbacks_on_shutdown=True
    )


def main(argv: list[str] | None = None) -> int:
    """Wait for the report naming --text, or the one for --generation."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("subscription")
    parser.add_argument("--timeout", type=float, required=True)
    match = parser.add_mutually_exclusive_group(required=True)
    match.add_argument("--text", help="the exact report this release asks for")
    match.add_argument(
        "--generation", help="the release.json generation a report answers"
    )
    args = parser.parse_args(argv)

    def answers(text: str, attributes: dict[str, str]) -> bool:
        """True for the report this release waits on."""
        if args.text is not None:
            return text == args.text
        return attributes.get("generation") == args.generation

    try:
        report, last = wait_for_report(
            _subscribe(os.environ["GE_RELEASE_WAIT_TOKEN"]),
            args.subscription,
            answers,
            args.timeout,
        )
    except StreamEnded as ended:
        print(f"the report stream ended before a report: {ended}", file=sys.stderr)
        return 1
    if report is None:
        print(
            f"no report within {args.timeout:g}s; the last said: {last or 'nothing'}",
            file=sys.stderr,
        )
        return 1
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
