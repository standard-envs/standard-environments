"""Enough GraphQL for the `gh` command: a query's operation name, and an answer cut to the fields it selects."""

from __future__ import annotations

import re
from typing import Any

WORD = re.compile(r"\.\.\.|[A-Za-z_]\w*|[{}()]")
#: The object types a fragment may name here; one on any other type is not something this cut can judge.
OBJECTS = ("Repository", "PullRequest", "User", "Bot", "Organization", "Mannequin", "EnterpriseUserAccount")
#: One selected field or fragment: ("field", name, selection), ("on", type, selection) or ("spread", name, None).
Pick = tuple[str, str, Any]


class NoSuchField(KeyError):
    """The query selects a field the fake's data does not hold."""


def read(query: str) -> tuple[str, list[Pick], dict[str, tuple[str, list[Pick]]]]:
    """A document's operation name, its selection, and its named fragments as (type, selection)."""
    words = WORD.findall(query)
    at, name, top, fragments = 0, "", [], {}

    def skip_arguments() -> None:
        """Step over a balanced `( ... )`."""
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
        elif words[at] in ("query", "mutation"):
            name = words[at + 1]
            at += 2
            skip_arguments()
            top = selection()
        else:
            at += 1
    return name, top, fragments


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
                out.update(cut(data, inner, fragments))
        elif name not in data:
            raise NoSuchField(name)
        else:
            value = data[name]
            found = cut(value() if callable(value) else value, inner, fragments)
            both = isinstance(found, dict) and isinstance(out.get(name), dict)
            out[name] = out[name] | found if both else found
    return out
