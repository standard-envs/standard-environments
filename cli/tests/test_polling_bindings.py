"""Exercise the AST-only binding contract used by staged polling analysis."""

import ast
import textwrap

import pytest

from scripts.polling_guard.bindings import (
    ScopeImports,
    direct_break,
    dotted,
    exhaustive_match,
    function_bindings,
    timing_alias,
)


def aliases(source: str) -> dict[str, str]:
    """Collect the possible bindings at the end of a source block."""
    result: dict[str, str] = {}
    ScopeImports(result).visit(ast.parse(textwrap.dedent(source)))
    return result


def function(source: str) -> ast.FunctionDef:
    """Parse one function for its local-binding contract."""
    node = ast.parse(textwrap.dedent(source)).body[0]
    assert isinstance(node, ast.FunctionDef)
    return node


def test_dotted_and_timing_assignments() -> None:
    """Resolve supported timing aliases through imported module aliases."""
    expression = ast.parse("clock.sleep", mode="eval").body
    assert dotted(expression) == "clock.sleep"
    assert dotted(ast.parse("factory().sleep", mode="eval").body) == ".sleep"
    assert timing_alias(expression, {"clock": "time"}) == "time.sleep"
    assert (
        timing_alias(ast.parse("clock.read", mode="eval").body, {"clock": "time"})
        is None
    )
    assert aliases("import time as clock\npause = clock.sleep\nother = pause") == {
        "clock": "time",
        "pause": "time.sleep",
        "other": "time.sleep",
    }
    assert aliases("from threading import Timer as T\nmake_timer = T") == {
        "T": "threading.Timer",
        "make_timer": "threading.Timer",
    }


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import time as clock\nclock = object()", {}),
        ("import time as clock\nclock: object", {"clock": "time"}),
        ("import time as clock\nclock: object = object()", {}),
        ("import time as clock\nwith context() as clock:\n    pass", {}),
        ("import time as clock\ndef clock():\n    import asyncio", {}),
        ("import time as clock\nclass clock:\n    import asyncio", {}),
        (
            "import time as clock\nif condition:\n    clock = object()",
            {"clock": "time"},
        ),
        (
            "if condition:\n    import time as clock\nelse:\n    import other as clock",
            {"clock": "time"},
        ),
        (
            "try:\n    import time as clock\n"
            "except Exception:\n    import other as clock",
            {"clock": "time"},
        ),
        ("try:\n    import time as clock\nfinally:\n    clock = object()", {}),
        (
            "import time as clock\nfor item in items:\n    clock = object()",
            {"clock": "time"},
        ),
        (
            "import time as clock\nwhile condition:\n"
            "    clock = object()\n    continue",
            {"clock": "time"},
        ),
        (
            "import time as clock\nmatch item:\n    case 1:\n        clock = object()",
            {"clock": "time"},
        ),
        ("import time as clock\nmatch item:\n    case clock:\n        pass", {}),
    ],
)
def test_scope_imports_control_flow(source: str, expected: dict[str, str]) -> None:
    """Preserve possible aliases through supported source-order paths."""
    assert aliases(source) == expected


def test_break_retains_loop_path_before_else() -> None:
    """A direct break can preserve an alias even when loop else overwrites it."""
    assert aliases(
        """
        for item in items:
            import time as clock
            if item:
                break
        else:
            clock = object()
        """
    ) == {"clock": "time"}


def test_function_bindings_include_exception_and_pattern_targets() -> None:
    """Exception and pattern captures make names local throughout a function."""
    node = function(
        """
        def run(arg, *args, named=None, **kwargs):
            global outside
            nonlocal enclosing
            try:
                consume(arg)
            except Exception as clock:
                pass
            match arg:
                case {"a": first, **rest}:
                    pass
                case [*items]:
                    pass
            local = (assigned := 1)
            del removed
            def nested():
                invisible = 1
            class Inner:
                also_invisible = 2
            values = [entry for entry in args if (seen := entry)]
        """
    )
    local, global_names = function_bindings(node)
    assert local == {
        "arg",
        "args",
        "named",
        "kwargs",
        "clock",
        "first",
        "rest",
        "items",
        "local",
        "assigned",
        "removed",
        "nested",
        "Inner",
        "values",
        "seen",
    }
    assert global_names == {"outside"}


def test_function_bindings_preserve_closure_boundaries() -> None:
    """Nested scope bodies do not add locals to the enclosing function."""
    node = function(
        """
        def outer():
            import time as clock
            from asyncio import sleep as pause
            def inner():
                nonlocal clock
                shadow = 1
            return lambda arg: arg
        """
    )
    assert function_bindings(node) == ({"clock", "pause", "inner"}, set())


def test_match_and_break_helpers_respect_boundaries() -> None:
    """Only an unguarded final catch-all and same-loop breaks count."""
    guarded = ast.parse("match x:\n case _ if ready:\n  pass").body[0]
    exhaustive = ast.parse("match x:\n case 1:\n  pass\n case _:\n  pass").body[0]
    assert isinstance(guarded, ast.Match)
    assert isinstance(exhaustive, ast.Match)
    assert not exhaustive_match(guarded)
    assert exhaustive_match(exhaustive)
    assert direct_break(ast.parse("if x:\n break").body)
    assert not direct_break(ast.parse("while x:\n break\ndef f():\n break").body)


def test_assignment_expression_in_if_test_binds_alias() -> None:
    """A condition binds its named expression before either branch."""
    assert aliases(
        """
        import time as clock
        if (pause := clock.sleep):
            pass
        """
    ) == {"clock": "time", "pause": "time.sleep"}


def test_nested_definition_defaults_bind_outer_locals() -> None:
    """Defaults and decorators run in the containing function's scope."""
    node = function(
        """
        def outer():
            @decorate(marker := object())
            def inner(arg=(pause := object())):
                hidden = 1
            async def async_inner(arg=(ready := object())):
                hidden_async = 1
            class Nested((base := object)):
                hidden_class = 1
            return inner
        """
    )
    assert function_bindings(node) == (
        {"marker", "pause", "inner", "ready", "async_inner", "base", "Nested"},
        set(),
    )
