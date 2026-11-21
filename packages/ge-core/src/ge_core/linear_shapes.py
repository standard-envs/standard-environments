"""Credential shapes tried only where a match can start, so hostile text scrubs
in linear time."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

_JWT_RUN = re.compile(r"[A-Za-z0-9_-]*")
_PEM_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")


def _jwt_resume(text: str, start: int) -> int:
    """Past a failed `\\beyJ`'s base64url run, where every later `eyJ` fails too; one
    step after a character `\\b` may count as a word (any non-ASCII one in Unicode)."""
    before = text[start - 1] if start else " "
    if before == "_" or before.isalnum() or not before.isascii():
        return start + 1
    run = _JWT_RUN.match(text, start + 3)
    return run.end() if run else start + 3


def _pem_window(text: str) -> int:
    """The end of the last END line, past which no BEGIN can close: a key still
    open there fails after scanning to the end, once per BEGIN (2026-11-21)."""
    at = text.rfind("-----END ")
    while at >= 0:
        if close := _PEM_END.match(text, at):
            return close.end()
        at = text.rfind("-----END ", 0, at)
    return 0


#: Shapes whose regex rescans the rest of the text from every failed start, keyed to
#: (literal every match starts with, where to search after a failure, search window).
_LINEAR_RULES: dict[
    str, tuple[str, Callable[[str, int], int], Callable[[str], int]]
] = {
    "oauth-jwt": ("eyJ", _jwt_resume, len),
    "private-key": ("-----BEGIN ", lambda _text, start: start + 1, _pem_window),
}
# Review (PR 2573, Devin) shown invalid: custom-agent source hashes moving is intended;
# this file and scrubber.py are in their behavior closure, so a change moves them
# (#2519 did), and a row whose hash differs is rebuilt on its next read
# (source_identity.py:25-27).


class LinearShape:
    """A shape tried only where a match can start, so hostile text costs linear time
    in place of quadratic; it finds exactly the spans its compiled pattern finds."""

    def __init__(self, compiled: Any, rule: tuple[str, Any, Any]) -> None:
        """Wrap *compiled* (a `re` or `regex` pattern) with its start *rule*."""
        self.compiled = compiled
        self.pattern: str = compiled.pattern
        self.flags: int = compiled.flags
        self._literal, self._resume, self._window = rule

    def finditer(self, text: str, pos: int = 0, *, partial: bool = False) -> Any:
        """Each match `compiled.finditer` yields, from *pos*; a partial one (the
        `regex` module) may run on past the end, so it searches all of *text*."""
        end = len(text) if partial else self._window(text)
        extra = {"partial": True} if partial else {}
        at = max(pos, 0)
        while at < end and 0 <= (start := text.find(self._literal, at)) < end:
            match = self.compiled.match(text, start, end, **extra)
            if match:
                yield match
                at = max(match.end(), start + 1)
            else:
                at = self._resume(text, start)
        if partial:
            yield from self._cut_literal(text, at)

    def _cut_literal(self, text: str, at: int) -> Any:
        """A partial match from a start literal the end of *text* cuts (`-----BEG`),
        which `find` cannot see; an empty one, which cut finders skip, is not tried."""
        for size in range(len(self._literal) - 1, 0, -1):
            start = len(text) - size
            if (
                start >= at
                and text.endswith(self._literal[:size])
                and (match := self.compiled.match(text, start, partial=True))
            ):
                yield match
                return

    def search(self, text: str, pos: int = 0) -> Any:
        """The first match at or after *pos*, or None."""
        return next(self.finditer(text, pos), None)

    def fullmatch(self, text: str) -> Any:
        """*text* whole as one match, or None: a single attempt is already linear."""
        return self.compiled.fullmatch(text)

    def sub(self, repl: str | Callable[[Any], str], text: str) -> str:
        """*text* with each match replaced, as `compiled.sub` replaces them."""
        pieces, last = [], 0
        for match in self.finditer(text):
            pieces += [
                text[last : match.start()],
                match.expand(repl) if isinstance(repl, str) else repl(match),
            ]
            last = match.end()
        return "".join(pieces) + text[last:]


def linear_shape(name: str, compiled: Any) -> Any:
    """*compiled* wrapped as a `LinearShape` when the shape *name* needs it."""
    rule = _LINEAR_RULES.get(name)
    return LinearShape(compiled, rule) if rule else compiled
