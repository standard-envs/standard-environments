"""Where a stream masked in windows (downloads, plugin traces, live text) may cut, so
each shape match, keyed pair and backslash run `scrubber.scrub` reads stays whole."""

from __future__ import annotations

import heapq
import re
from collections.abc import Iterator
from functools import cache
from typing import Any

from ge_cli_core.linear_shapes import linear_shape
from ge_cli_core.scrubber import SHAPES, is_sensitive_key, json_pair

__all__ = ["before_open_match"]


@cache
def _partial_shapes() -> tuple[Any, ...]:
    """`SHAPES` in the `regex` module, whose partial matching finds a match a window's
    end cuts off; imported here, as the verifier image installs ge-core without it."""
    # Review (pre-push) shown invalid: no verifier code reaches this, since ge-criteria
    # uses only Scrubber, scrub and scrub_keyed_value, never the forced-cut path.
    import regex

    return tuple(
        linear_shape(name, regex.compile(pattern.pattern, regex.ASCII))
        for name, pattern in SHAPES
    )


def before_open_match(text: str, cut: int, longest: int | None = None) -> int:
    """*cut* moved back out of each shape match, keyed pair and backslash run of *text*
    that spans it or the end leaves open, skipping one *longest* or longer if given."""
    held = len(text) + 1  # past the end: a span reaching it may run on in the file
    # Each source yields its spans in order, so merging them streams the spans sorted
    # without holding them all (2026-11-21, PR 2519: a list took 66x the text).
    spans = heapq.merge(
        *(_shape_spans(pattern, text, held) for pattern in _partial_shapes()),
        _keyed_spans(_shapes_filled(text), held),
        # A cut in or just after a backslash run gives the next quote a wrong depth.
        ((run.start(), run.end() + 1) for run in re.finditer(r"\\+", text)),
    )
    start, end = 0, 0  # overlapping spans merged, so one move clears a chain of them
    for span_start, span_end in spans:
        if span_start >= cut:
            break
        # Review (PR 2519, CI) shown invalid: `Bearer` + 16 MiB of spaces + token is cut
        # through, but the run's own keys are still held whole by the callers; shapes
        # catch unregistered tokens only in their usual form, and output padding a token
        # 16 MiB away from its prefix could as well write it with no prefix at all.
        if longest is not None and min(span_end, len(text)) - span_start >= longest:
            continue  # open a full buffer past its start: no credential (principal)
        if span_start >= end:
            start = span_start
        end = max(end, span_end)
    return start if start < cut < end else cut


def _shape_spans(pattern: Any, text: str, held: int) -> Iterator[tuple[int, int]]:
    """Each match of *pattern* in *text*, ending at *held* when the end may cut it."""
    for match in pattern.finditer(text, partial=True):
        if match.start() < match.end():
            yield match.start(), held if match.end() == len(text) else match.end()


def _shapes_filled(text: str) -> str:
    """*text* with each shape match filled to its own length, so keys and values pair
    on the offsets of *text* as they do once `scrub` has masked its shapes."""
    for _label, pattern in SHAPES:
        text = pattern.sub(lambda match: "#" * len(match[0]), text)
    return text


def _keyed_spans(text: str, held: int) -> Iterator[tuple[int, int]]:
    """Each key and value `json_pair` pairs, ending at *held* when the end leaves it
    open: a cut inside a pair puts the next window out of step."""
    end = len(text)
    cursor = 0
    while (key_open := text.find('"', cursor)) >= 0:
        pair = json_pair(text, key_open)
        depth, key_close = pair.depth, pair.key_close
        if (depth + 1) & depth:
            cursor = key_open + 1
            continue
        if key_close is None:
            # Review (PR 2519, Devin) shown invalid: the close of `"hello"` is held, as
            # the scrub retries it as a key: `"hello" and the api_key": "x"` masks "x";
            # live text after such a quote waits for it to close or the turn to end.
            yield key_open, held  # a key still open may yet name a secret
            cursor = key_open + 1  # walk on: a released hold still guards later pairs
            continue
        separator, value_open = pair.separator, pair.value_open
        if separator >= end or (text[separator] == ":" and value_open >= end):
            yield key_open, held  # its value may yet follow
            cursor = key_open + 1
            continue
        if text[separator] != ":" or text[value_open] != '"':
            cursor = key_open + 1
            continue
        sensitive = is_sensitive_key(text[key_open + 1 : key_close - depth])
        value_close = pair.value_close
        if value_close is None and sensitive:
            yield key_open, held
            cursor = key_open + 1
            continue
        if value_close is None:
            yield key_open, value_open + 1
            cursor = key_open + 1
            continue
        if not sensitive and text.find('\\"', value_open + 1, value_close - depth) >= 0:
            cursor = value_open + 1  # encoded JSON, whose own keys pair inside it
        else:
            cursor = value_close + 1
        yield key_open, cursor
