"""The line spans the repository guards visit."""

from __future__ import annotations

import ast

from source_scan_support import marked_lines, spans

SOURCE = """import x

@wraps(lock)
def decorated():
    pass

def plain():
    a = 1
    return lock
"""


def test_marked_lines_are_numbered_as_ast_numbers_them() -> None:
    """Each line holding the token carries the number `ast` gives the name on it."""
    tree = ast.parse(SOURCE)
    named = [
        n.lineno for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == "lock"
    ]
    assert marked_lines(SOURCE, "lock") == sorted(named) == [3, 9]


def test_a_node_spans_a_mark_on_its_decorator_or_last_line() -> None:
    """A def is visited for a mark on its decorator or its last line and not for one
    outside it; the module, which has no position, always is."""
    tree = ast.parse(SOURCE)
    imported, decorated, plain = tree.body
    assert isinstance(plain, ast.FunctionDef)
    marked = marked_lines(SOURCE, "lock")
    assert spans(tree, marked)
    assert spans(decorated, marked)
    assert spans(plain, marked)
    assert not spans(imported, marked)
    assert not spans(plain.body[0], marked)
