"""The calls that a team's hub logged, read one at a time."""

from __future__ import annotations

import codecs
import json
import re
from collections.abc import Iterator
from typing import Any

#: Text held while one call is read. A live call takes 293 bytes, and a list decoded
#: whole kept 420 MB for 64 MiB of them (2026-12-29). Review finding (a longer row
#: voids the log) shown invalid: a row holds names, times and counts, none near this.
ROW_CHARS = 1024 * 1024
_SPACE = re.compile(r"[ \t\r\n]*")
#: What may follow each mark of a list of objects.
_AFTER = {"": "[", "[": "{]", "{": ",]", ",": "{", "]": ""}


def logged_calls(body: bytes) -> Iterator[dict[str, Any]]:
    """Each call of a hub's `model_calls.json`, holding one at a time; a ValueError for
    anything but a whole list of objects."""
    text, at, read, last = "", 0, 0, ""
    decode = codecs.getincrementaldecoder("utf-8")().decode
    scan = json.JSONDecoder().raw_decode
    while True:
        at = _SPACE.match(text, at).end()  # type: ignore[union-attr]
        if len(text) - at < ROW_CHARS and read < len(body):
            read, start = read + ROW_CHARS, read
            text, at = text[at:] + decode(body[start:read], read >= len(body)), 0
            continue
        mark = text[at : at + 1]
        if not mark and last == "]":
            return
        if not mark or mark not in _AFTER[last]:
            raise ValueError("model_calls.json is not a list of calls")
        last = mark
        if mark == "{":
            row, at = scan(text, at)
            yield row
        else:
            at += 1
