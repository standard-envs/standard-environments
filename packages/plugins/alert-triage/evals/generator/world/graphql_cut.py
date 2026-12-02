"""Enough GraphQL for the `gh` command: a query's operation name, and an answer cut to the fields it selects."""

from __future__ import annotations

import re
from typing import Any

# Review (headless, 2026-11-14), not changed: an alias or a directive is read as a field and refused
# as one the fake does not hold. No recorded operation uses either, and the refusal names the word.
WORD = re.compile(r"\.\.\.|[A-Za-z_]\w*|[{}()]")
#: The object types a fragment may name here; one on any other type is not something this cut can judge.
OBJECTS = ("Repository", "PullRequest", "User", "Bot", "Organization", "Mannequin", "EnterpriseUserAccount")
#: One selected field or fragment: ("field", name, selection), ("on", type, selection) or ("spread", name, None).
Pick = tuple[str, str, Any]


class NoSuchField(KeyError):
    """The query selects a field the fake's data does not hold."""


def read(query: str) -> tuple[str, str, list[Pick], dict[str, tuple[str, list[Pick]]]]:
    """A document's operation type and name, its selection, and its named fragments as (type, selection)."""
    words = WORD.findall(query)
    at, op_type, name, top, fragments = 0, "", "", [], {}

    def skip_arguments() -> None:
        """Step over a balanced `( ... )`."""
        # Review (PR 1862), not changed: `first: 30` and `first: 100` are not applied. A world holds a
        # handful of pull requests, commits and comments, so every row fits and `hasNextPage` is false.
        nonlocal at
        depth = 0
        while at < len(words) and (words[at] == "(" or depth):
            depth += {"(": 1, ")": -1}.get(words[at], 0)
            at += 1

    def selection() -> list[Pick]:
        """Read one `{ ... }`."""
        nonlocal at
        at += 1
        picks: list[Pick] = []
        while words[at] != "}":
            if words[at] == "..." and words[at + 1] == "on":
                kind = words[at + 2]
                at += 3
                picks.append(("on", kind, selection()))
            elif words[at] == "...":
                picks.append(("spread", words[at + 1], None))
                at += 2
            else:
                field = words[at]
                at += 1
                skip_arguments()
                picks.append(("field", field, selection() if words[at] == "{" else None))
        at += 1
        return picks

    while at < len(words):
        if words[at] == "fragment":
            fragment, kind = words[at + 1], words[at + 3]
            at += 4
            fragments[fragment] = (kind, selection())
        elif words[at] in ("query", "mutation", "subscription"):
            op_type = words[at]
            if words[at + 1] in ("(", "{"):
                name = ""
                at += 1
            else:
                name = words[at + 1]
                at += 2
            skip_arguments()
            top = selection()
        elif words[at] == "{" and not op_type:
            op_type, name = "query", ""
            top = selection()
        else:
            at += 1
    return op_type, name, top, fragments


def _merged(old: Any, new: Any) -> Any:
    """Two answers to one field as one: objects key by key, lists item by item."""
    if isinstance(old, dict) and isinstance(new, dict):
        both = old | new
        return {key: _merged(old[key], new[key]) if key in old and key in new else both[key] for key in both}
    if isinstance(old, list) and isinstance(new, list):
        return [_merged(first, second) for first, second in zip(old, new, strict=True)]
    return new


def cut(data: Any, picks: list[Pick] | None, fragments: dict[str, tuple[str, list[Pick]]]) -> Any:
    """`data` with only the selected fields; a fragment applies where `__typename` is its type."""
    if isinstance(data, list):
        return [cut(item, picks, fragments) for item in data]
    if not isinstance(data, dict) or picks is None:
        return data
    out: dict[str, Any] = {}
    for kind, name, inner in picks:
        if kind == "spread":
            if name not in fragments:
                raise NoSuchField(f"...{name}")
            kind, name, inner = "on", *fragments[name]
        if kind == "on":
            if name not in OBJECTS:
                raise NoSuchField(f"... on {name}")
            if data.get("__typename") == name:
                out = _merged(out, cut(data, inner, fragments))
        elif name not in data:
            raise NoSuchField(name)
        else:
            found = cut(data[name], inner, fragments)
            out[name] = _merged(out[name], found) if name in out else found
    return out
