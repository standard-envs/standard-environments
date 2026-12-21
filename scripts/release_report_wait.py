"""Wait on a release VM's report subscription (control-plane/dev/release_events.tf).

Prints the answering report, or exits 1 at the deadline or when the stream breaks."""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
import threading
from collections.abc import Callable
from typing import Any

#: Called with the subscription and a message callback; returns a future that has
#: `cancel`, `result`, `add_done_callback`, `done` and `exception`.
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
    StreamEnded if the stream ends first. Each message is acked, never sent again."""
    found = threading.Event()
    seen: dict[str, str | None] = {"match": None, "last": ""}

    def receive(message: Any) -> None:
        """Ack one report and keep it when it answers this release."""
        text = bytes(message.data).decode()
        message.ack()
        seen["last"] = text
        if not found.is_set() and answers(text, dict(message.attributes)):
            seen["match"] = text
            found.set()

    future = subscribe(subscription, receive)
    # A stream that ends by itself, as on a refused grant, ends the wait at once.
    future.add_done_callback(lambda _: found.set())
    found.wait(timeout)
    if seen["match"] is None and future.done():
        raise StreamEnded(str(future.exception() or "the stream ended"))
    # Review note (local review, 2026-12-19), shown invalid: result() waits for the
    # stream to stop and pubsub 2.42.0 sends queued acks first (helper_threads.py);
    # the process then exits, freeing the client, whose close() waited 7 s more on
    # api_core's reopen lock when the endpoint refused the connection.
    future.cancel()
    # A cancelled stream ends with an error; the report already decided the outcome.
    with contextlib.suppress(Exception):
        future.result()
    return seen["match"], seen["last"] or ""


def _subscribe(token: str) -> Subscribe:
    """A StreamingPull subscriber acting with *token*, the caller's gcloud token."""
    from google.cloud.pubsub_v1 import SubscriberClient
    from google.oauth2.credentials import Credentials

    client = SubscriberClient(credentials=Credentials(token))
    # Without this the stream reports its end while a report's callback still runs,
    # which the wait would read as a broken stream (pubsub's _shutdown, 2.42.0).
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
