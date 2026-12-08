"""Line spans for the repository guards that visit only code spelling what they read."""

from __future__ import annotations

import ast
from bisect import bisect_left


def marked_lines(source: str, token: str) -> list[int]:
    """The lines of *source* holding *token*, numbered from 1 as `ast` numbers them."""
    return [n for n, line in enumerate(source.split("\n"), 1) if token in line]


def spans(node: ast.AST, marked: list[int]) -> bool:
    """Whether *node*'s lines, its decorators' included, hold a *marked* line; a node
    with no position, such as the module, always does."""
    start = getattr(node, "lineno", None)
    if start is None:
        return True
    start = min([start, *(item.lineno for item in getattr(node, "decorator_list", ()))])
    index = bisect_left(marked, start)
    end = getattr(node, "end_lineno", None) or start
    return index < len(marked) and marked[index] <= end
