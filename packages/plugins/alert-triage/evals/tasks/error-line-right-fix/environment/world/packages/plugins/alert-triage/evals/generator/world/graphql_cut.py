"""Enough GraphQL for the `gh` command: a query's operation name, and an answer cut to the fields it selects."""

from __future__ import annotations

import re
from typing import Any

# Review (headless, 2026-11-14 and 2026-12-02), not changed: an alias or a directive, on a field, a fragment
# or an operation, is read as a field and refused as one the fake does not hold, naming the misread word
# (`...include`, `{`). No recorded operation uses either, and a create or resolve refused this way is undone.
TOKEN = re.compile(r'#[^\n]*|"""(?:\\"""|(?!""")[\s\S])*"""|"(?:\\.|[^"\\])*"|\.\.\.|[A-Za-z_]\w*|[{}()]')
#: The object types a fragment may name here; one on any other type is not something this cut can judge.
OBJECTS = ("Repository", "PullRequest", "User", "Bot", "Organization", "Mannequin", "EnterpriseUserAccount")
#: Fields of an object type, or a list of one, that the fake serves; GraphQL refuses one picked with no selection
#: by its type, so it is refused here whatever it holds, a null `parent` or an empty `nodes` included.
OBJECT_FIELDS = frozenset(
    {"author", "authors", "comments", "commit", "commits", "contexts", "createPullRequest", "defaultBranchRef"}
    | {"headRepositoryOwner", "nodes", "owner", "pageInfo", "parent", "pullRequest", "pullRequests"}
    | {"reactionGroups", "repository", "resolveReviewThread", "reviewThreads", "reviews", "statusCheckRollup"}
    | {"thread", "user", "users", "viewer"}
)
#: One selected field or fragment: ("field", name, selection), ("on", type, selection) or ("spread", name, None).
Pick = tuple[str, str, Any]


class NoSuchField(KeyError):
    """The query selects a field the fake's data does not hold."""


class NoSelection(ValueError):
    """The query picks a field of an object type with no fields under it, which GraphQL validation refuses."""


class Unreadable(IndexError):
    """The query breaks GraphQL's grammar where the parser can tell, as `{}` does; read as running off its end."""


def _location(query: str, offset: int) -> dict[str, int]:
    """One-based line and column of `offset` in `query`."""
    return {"line": query.count("\n", 0, offset) + 1, "column": offset - query.rfind("\n", 0, offset)}


def _parse(
    query: str,
) -> tuple[str, str, list[Pick], dict[str, tuple[str, list[Pick]]], dict[tuple[str, str], int]]:
    """Parse operation type, name, top selection, fragments, and scoped root field offsets."""
    pairs = [(m.group(), m.start()) for m in TOKEN.finditer(query) if not m.group().startswith("#")]
    words = [word for word, _ in pairs]
    offsets = [offset for _, offset in pairs]
    at, op_type, name, top, fragments = 0, "", "", [], {}
    root_offsets: dict[tuple[str, str], int] = {}

    def skip_arguments() -> None:
        """Step over a balanced `( ... )`."""
        # Review (PR 1862), not changed: `first: 30` and `first: 100` are not applied. A world holds a
        # handful of pull requests, commits and comments, so every row fits and `hasNextPage` is false.
        nonlocal at
        depth = 0
        while at < len(words) and (words[at] == "(" or depth):
            depth += {"(": 1, ")": -1}.get(words[at], 0)
            at += 1

    def selection(scope: str | None = None) -> list[Pick]:
        """Read one `{ ... }`, which holds at least one field or fragment."""
        nonlocal at
        at += 1
        if words[at] == "}":
            raise Unreadable("a selection set must hold at least one field")
        picks: list[Pick] = []
        while words[at] != "}":
            if words[at] == "..." and words[at + 1] == "on":
                kind = words[at + 2]
                at += 3
                inner_scope = kind if scope is not None and kind in ("Query", "Mutation") else None
                picks.append(("on", kind, selection(inner_scope)))
            elif words[at] == "...":
                picks.append(("spread", words[at + 1], None))
                at += 2
            else:
                field = words[at]
                if scope is not None and (scope, field) not in root_offsets:
                    root_offsets[(scope, field)] = offsets[at]
                at += 1
                skip_arguments()
                picks.append(("field", field, selection() if words[at] == "{" else None))
        at += 1
        return picks

    while at < len(words):
        if words[at] == "fragment":
            fragment, kind = words[at + 1], words[at + 3]
            at += 4
            fragments[fragment] = (kind, selection(kind if kind in ("Query", "Mutation") else None))
        elif words[at] in ("query", "mutation", "subscription"):
            was_set = bool(op_type)
            op_type = "multiple" if was_set else words[at]
            if words[at + 1] in ("(", "{"):
                if not was_set:
                    name = ""
                at += 1
            else:
                if not was_set:
                    name = words[at + 1]
                at += 2
            skip_arguments()
            parsed = selection(None if was_set else "top")
            if not was_set:
                top = parsed
        elif words[at] == "{" and op_type:
            op_type = "multiple"  # a shorthand selection after an operation is a second operation
            selection()
        elif words[at] == "{":
            op_type, name = "query", ""
            top = selection("top")
        else:
            at += 1
    return op_type, name, top, fragments, root_offsets


def read(query: str) -> tuple[str, str, list[Pick], dict[str, tuple[str, list[Pick]]]]:
    """A document's operation type and name, its selection, and its named fragments as (type, selection)."""
    return _parse(query)[:4]


def read_located(
    query: str,
) -> tuple[str, str, list[Pick], dict[str, tuple[str, list[Pick]]], dict[str, dict[str, int]]]:
    """`read(query)` with each root field's 1-based line and column location."""
    op_type, name, top, fragments, offsets = _parse(query)
    root_type = {"query": "Query", "mutation": "Mutation"}.get(op_type, "")
    scoped = {field: off for (scope, field), off in offsets.items() if scope == root_type}
    scoped |= {field: off for (scope, field), off in offsets.items() if scope == "top"}
    return op_type, name, top, fragments, {field: _location(query, offset) for field, offset in scoped.items()}


def _merged(old: Any, new: Any) -> Any:
    """Two answers to one field as one: objects key by key, lists item by item."""
    if isinstance(old, dict) and isinstance(new, dict):
        both = old | new
        return {key: _merged(old[key], new[key]) if key in old and key in new else both[key] for key in both}
    if isinstance(old, list) and isinstance(new, list):
        return [_merged(first, second) for first, second in zip(old, new, strict=True)]
    return new


def selects(picks: list[Pick] | None, *path: str) -> bool:
    """Whether an answer cut to `picks` holds the field at `path`: each name picked as a field, or a level whole."""
    if picks is None or not path:
        return True
    return any(kind == "field" and name == path[0] and selects(inner, *path[1:]) for kind, name, inner in picks)


def cut(data: Any, picks: list[Pick] | None, fragments: dict[str, tuple[str, list[Pick]]]) -> Any:
    """`data` with only the selected fields; a fragment applies where `__typename` is its type. A callable value
    is called with the picks under its field, only when the answer holds it; an object field picked bare is refused."""
    if isinstance(data, list):
        return [cut(item, picks, fragments) for item in data]
    if not isinstance(data, dict):
        return data
    if picks is None:
        raise NoSelection("a field of an object type must have selections")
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
        elif inner is None and name in OBJECT_FIELDS:
            raise NoSelection(f"Field {name!r} of an object type must have selections")
        else:
            value = data[name]
            found = cut(value(inner) if callable(value) else value, inner, fragments)
            out[name] = _merged(out[name], found) if name in out else found
    return out
