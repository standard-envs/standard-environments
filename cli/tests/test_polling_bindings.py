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
        (
            "try:\n    pass\nexcept Exception:\n    pass\n"
            "else:\n    from time import sleep as pause",
            {"pause": "time.sleep"},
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


@pytest.mark.parametrize(
    "statement",
    [
        "holder = wrap(pause := clock.sleep)",
        "holder: object = wrap(pause := clock.sleep)",
        "while (pause := clock.sleep):\n    break",
        "for item in (pause := clock.sleep,):\n    pass",
        "with manager(pause := clock.sleep):\n    pass",
        "match (pause := clock.sleep):\n    case _:\n        pass",
        "def f(value=(pause := clock.sleep)):\n    pass",
        "class C((pause := clock.sleep)):\n    pass",
        "holder = lambda value=(pause := clock.sleep): value",
    ],
)
def test_evaluated_expressions_bind_timing_alias(statement: str) -> None:
    """Evaluate named expressions in enclosing scope before branch summaries."""
    assert aliases("import time as clock\n" + statement)["pause"] == "time.sleep"


def test_handler_target_masks_alias_and_is_cleared() -> None:
    """Handler paths must not derive aliases from an exception target."""
    assert aliases(
        """
        import time as clock
        try:
            run()
        except Exception as clock:
            pause = clock.sleep
            import time as clock
        """
    ) == {"clock": "time"}


@pytest.mark.parametrize("statement", ["del clock", "clock += value"])
def test_unconditional_rebinding_discards_alias(statement: str) -> None:
    """An unconditional deletion or augmented assignment replaces the alias."""
    assert aliases("import time as clock\n" + statement) == {}


def test_relative_import_is_not_absolute_timing_alias() -> None:
    """Keep package-relative names distinct from standard-library imports."""
    assert aliases("from .time import sleep as pause") == {"pause": ".time.sleep"}


def test_lambda_defaults_and_annotations_bind_enclosing_locals() -> None:
    """Defaults and evaluated annotations bind outside their nested body."""
    node = function(
        """
        def outer():
            f = lambda x=(first := 1): (hidden := x)
            def inner(x: (second := int)) -> (third := int):
                pass
        """
    )
    assert function_bindings(node) == (
        {"f", "first", "inner", "second", "third"},
        set(),
    )


def test_deferred_lambda_body_does_not_rebind_outer_scope() -> None:
    """A lambda body has not run when its expression is evaluated."""
    assert aliases("import time as clock\nregister(lambda: (clock := object()))") == {
        "clock": "time"
    }


def test_nested_loop_else_break_belongs_to_outer_loop() -> None:
    """A nested loop's else executes outside that loop's body."""
    loop = ast.parse("for x in values:\n    pass\nelse:\n    break").body
    assert direct_break(loop)


def test_irrefutable_match_and_failed_guard_capture() -> None:
    """Unconditional captures replace aliases, including before a failed guard."""
    assert (
        aliases("import time as clock\nmatch x:\n    case _ as clock:\n        pass")
        == {}
    )
    assert (
        aliases(
            "import time as clock\nmatch x:\n    case clock if False:\n"
            "        pass\n    case _:\n        pass"
        )
        == {}
    )


def test_break_preserves_binding_before_later_statement() -> None:
    """A break can exit before a later assignment and skip loop else."""
    assert aliases(
        """
        for item in items:
            import time as clock
            if item:
                break
            clock = object()
        else:
            clock = object()
        """
    ) == {"clock": "time"}


def test_loop_target_masks_alias_in_entered_body() -> None:
    """A loop target does not resolve to the prior import inside the body."""
    assert aliases(
        """
        import time as clock
        for clock in items:
            pause = clock.sleep
        """
    ) == {"clock": "time"}


def test_annotation_expression_binds_timing_alias() -> None:
    """An evaluated nested annotation can bind in the enclosing scope."""
    assert aliases(
        "import time as clock\ndef f(x: (pause := clock.sleep)):\n    pass"
    ) == {"clock": "time", "pause": "time.sleep"}


@pytest.mark.parametrize(
    "expression",
    ["enabled and (clock := object())", "(clock := object()) if enabled else 0"],
)
def test_conditional_expression_preserves_possible_alias(expression: str) -> None:
    """An expression branch can leave an earlier alias untouched."""
    assert aliases("import time as clock\nresult = " + expression) == {"clock": "time"}


def test_generator_body_is_deferred() -> None:
    """Only the outer iterable is evaluated when constructing a generator."""
    assert aliases(
        "import time as clock\ngen = ((clock := object()) for item in items)"
    ) == {"clock": "time"}


def test_comprehension_masks_target_and_preserves_outer_alias() -> None:
    """Comprehension targets cannot resolve as imports from the outer scope."""
    assert aliases(
        "import time as clock\nfuncs = [(pause := clock.sleep) for clock in clocks]"
    ) == {"clock": "time"}


@pytest.mark.parametrize(
    "expression",
    [
        "[(pause := object()) for item in items if (pause := clock.sleep) and enabled]",
        "[(pause := object()) for item in items "
        "if (pause := clock.sleep) for inner in inner_items]",
    ],
)
def test_comprehension_preserves_bindings_before_skipped_element(
    expression: str,
) -> None:
    """A failed filter or empty inner iterable can skip the element."""
    assert aliases("import time as clock\nvalues = " + expression) == {
        "clock": "time",
        "pause": "time.sleep",
    }


def test_chained_comparison_retains_short_circuited_alias() -> None:
    """A later comparator can be skipped before rebinding an alias."""
    assert aliases("import time as clock\nresult = 2 < 1 < (clock := object())") == {
        "clock": "time"
    }


def test_dictionary_entries_follow_evaluation_order() -> None:
    """Each dictionary value runs before the next key."""
    assert aliases(
        "import time as clock\n"
        "items = {(first := clock.sleep): (clock := other), "
        "(second := clock.sleep): 2}"
    ) == {"first": "time.sleep"}


def test_variadic_annotation_precedes_keyword_only_annotation() -> None:
    """Variadic positional annotations execute before keyword-only ones."""
    assert aliases(
        "import time as clock\n"
        "def f(*args: (pause := clock.sleep), kw: (clock := other)):\n    pass"
    ) == {"pause": "time.sleep"}


@pytest.mark.parametrize("first", ["other", "time"])
def test_branch_merge_prefers_recognized_timing_target(first: str) -> None:
    """A recognized sleep alias wins over another module's same-named import."""
    second = "time" if first == "other" else "other"
    assert aliases(
        f"if condition:\n    from {first} import sleep as pause\n"
        f"else:\n    from {second} import sleep as pause\n"
        "later = pause"
    ) == {"pause": "time.sleep", "later": "time.sleep"}


@pytest.mark.parametrize(
    ("expression", "imports", "expected"),
    [
        ("clock.sleep", {"clock": "time"}, "time.sleep"),
        ("aio.sleep", {"aio": "asyncio"}, "asyncio.sleep"),
        ("aio.wait", {"aio": "asyncio"}, "asyncio.wait"),
        ("pause", {"pause": "asyncio.wait_for"}, "asyncio.wait_for"),
        ("aio.timeout", {"aio": "asyncio"}, "asyncio.timeout"),
        ("aio.timeout_at", {"aio": "asyncio"}, "asyncio.timeout_at"),
        ("futures.wait", {"futures": "concurrent.futures"}, "concurrent.futures.wait"),
        ("workflow.wait_condition", {}, "workflow.wait_condition"),
        (
            "wf.wait_condition",
            {"wf": "temporalio.workflow"},
            "temporalio.workflow.wait_condition",
        ),
        ("sig.setitimer", {"sig": "signal"}, "signal.setitimer"),
        ("loop.call_later", {}, "loop.call_later"),
        ("loop.call_at", {}, "loop.call_at"),
        ("timer", {"timer": "threading.Timer"}, "threading.Timer"),
        ("handle", {"handle": "asyncio.TimerHandle"}, "asyncio.TimerHandle"),
        ("clock.sleepy", {"clock": "time"}, None),
        ("aio.wait_until", {"aio": "asyncio"}, None),
        ("other.wait_for", {}, None),
        ("sig.set_timer", {"sig": "signal"}, None),
    ],
)
def test_timing_alias_targets(
    expression: str, imports: dict[str, str], expected: str | None
) -> None:
    """Recognize the supported timing aliases and reject nearby names."""
    assert timing_alias(ast.parse(expression, mode="eval").body, imports) == expected


def test_branch_ranking_keeps_broad_hints_and_recognized_timers() -> None:
    """Keep broad wait-name preference separate from recognized timer targets."""
    assert aliases(
        "if condition:\n    import unrelated as candidate\n"
        "else:\n    from custom import wait as candidate"
    ) == {"candidate": "custom.wait"}
    assert aliases(
        "if condition:\n    import unrelated as candidate\n"
        "else:\n    from loop import call_later as candidate"
    ) == {"candidate": "loop.call_later"}


@pytest.mark.parametrize("declaration", ["def", "async def"])
def test_regular_annotation_precedes_positional_only(declaration: str) -> None:
    """Regular annotations bind before positional-only annotations on Python 3.13."""
    assert aliases(
        "import time as clock\n"
        f"{declaration} f(a: (clock := other), /, "
        "b: (pause := clock.sleep)):\n    pass"
    ) == {"pause": "time.sleep"}


@pytest.mark.parametrize("declaration", ["def", "async def"])
def test_definition_expressions_preserve_enclosing_bindings(declaration: str) -> None:
    """Both function forms visit defaults, annotations, returns and decorators."""
    source = (
        "@decorate(decorated := clock.sleep)\n"
        f"{declaration} f(a: (posonly := clock.sleep), /, "
        "b: (regular := clock.sleep) = (default := clock.sleep), "
        "*args: (vararg := clock.sleep), "
        "kw: (kwonly := clock.sleep) = (kwdefault := clock.sleep), "
        "**kwargs: (kwarg := clock.sleep)) -> (returned := clock.sleep):\n"
        "    hidden = object()\n"
    )
    expected = {
        "decorated",
        "posonly",
        "regular",
        "default",
        "vararg",
        "kwonly",
        "kwdefault",
        "kwarg",
        "returned",
    }
    assert aliases("import time as clock\n" + source) == {
        "clock": "time",
        **dict.fromkeys(expected, "time.sleep"),
    }
    outer = function("def outer():\n" + textwrap.indent(source, "    "))
    assert function_bindings(outer) == (expected | {"f"}, set())


def test_definition_decorator_precedes_default() -> None:
    """A decorator expression observes bindings before defaults replace them."""
    assert aliases(
        "import time as clock\n"
        "@decorate(saved := clock.sleep)\n"
        "def f(arg=(clock := other)):\n    pass"
    ) == {"saved": "time.sleep"}


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ("asyncio.wait", "time.sleep", "time.sleep"),
        ("time.sleep", "asyncio.wait", "time.sleep"),
        ("asyncio.wait", "asyncio.sleep", "asyncio.sleep"),
        ("asyncio.sleep", "asyncio.wait", "asyncio.sleep"),
        ("custom.sleep", "asyncio.wait", "asyncio.wait"),
        ("asyncio.wait", "custom.sleep", "asyncio.wait"),
        ("custom.sleep", "time.sleep", "time.sleep"),
        ("time.sleep", "custom.sleep", "time.sleep"),
    ],
)
def test_branch_merge_prefers_recognized_sleep(
    first: str, second: str, expected: str
) -> None:
    """Preserve recognized sleeps without promoting unknown sleep methods."""
    first_module, first_name = first.rsplit(".", 1)
    second_module, second_name = second.rsplit(".", 1)
    assert aliases(
        f"if condition:\n    from {first_module} import {first_name} as pause\n"
        f"else:\n    from {second_module} import {second_name} as pause\n"
        "later = pause"
    ) == {"pause": expected, "later": expected}
