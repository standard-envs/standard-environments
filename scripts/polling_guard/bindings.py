"""Provide bounded lexical polling hints with possible false positives and misses.
Candidates require manual review and do not prove the absence of polling."""

from __future__ import annotations

import ast
from collections.abc import Iterable

TEMPORAL_WAIT_TARGETS = frozenset(
    {"workflow.wait_condition", "temporalio.workflow.wait_condition"}
)


def dotted(node: ast.AST) -> str:
    """Return a syntactic callable name without resolving dynamic imports."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{dotted(node.value)}.{node.attr}"
    return ""


def is_timing_target(target: str) -> bool:
    """Recognize the timing targets shared by assignment and branch analysis."""
    if target in TEMPORAL_WAIT_TARGETS:
        return True
    return target.rsplit(".", 1)[-1] in {
        "call_later",
        "call_at",
        "Timer",
        "TimerHandle",
    } or target in {
        "time.sleep",
        "asyncio.sleep",
        "asyncio.wait",
        "asyncio.wait_for",
        "asyncio.timeout",
        "asyncio.timeout_at",
        "concurrent.futures.wait",
        "signal.setitimer",
    }


def timing_alias(node: ast.AST, aliases: dict[str, str]) -> str | None:
    """Resolve direct assignments to recognized timing primitives."""
    # Named-expression results require manual review even when evaluated.
    name = dotted(node)
    first, dot, rest = name.partition(".")
    target = aliases.get(first, first) + (dot + rest if dot else "")
    return target if is_timing_target(target) else None


def definition_expressions(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> Iterable[ast.AST]:
    """Yield evaluated definition expressions in Python 3.13 order."""
    expressions = (
        *node.decorator_list,
        *node.args.defaults,
        *node.args.kw_defaults,
        *(arg.annotation for arg in (*node.args.args, *node.args.posonlyargs)),
        node.args.vararg.annotation if node.args.vararg else None,
        *(arg.annotation for arg in node.args.kwonlyargs),
        node.args.kwarg.annotation if node.args.kwarg else None,
        node.returns,
    )
    return (expression for expression in expressions if expression is not None)


def function_bindings(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[set[str], set[str]]:
    """Find function-local names and explicit globals without entering nested scopes."""
    local = {
        arg.arg
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
    }
    local.update(arg.arg for arg in (node.args.vararg, node.args.kwarg) if arg)
    declared: set[str] = set()
    global_names: set[str] = set()

    class Bindings(ast.NodeVisitor):
        """Collect bindings that Python assigns to this function's scope."""

        def visit_Name(self, value: ast.Name) -> None:
            """Record assignment and deletion targets."""
            if isinstance(value.ctx, (ast.Store, ast.Del)):
                local.add(value.id)

        def visit_Import(self, value: ast.Import) -> None:
            """Record local module import names."""
            local.update(
                alias.asname or alias.name.split(".")[0] for alias in value.names
            )

        def visit_ImportFrom(self, value: ast.ImportFrom) -> None:
            """Record local imported names."""
            local.update(alias.asname or alias.name for alias in value.names)

        def visit_Global(self, value: ast.Global) -> None:
            """Keep explicit global names in module scope."""
            global_names.update(value.names)
            declared.update(value.names)

        def visit_Nonlocal(self, value: ast.Nonlocal) -> None:
            """Keep explicit nonlocal names in their enclosing scope."""
            declared.update(value.names)

        def visit_FunctionDef(
            self, node: ast.FunctionDef | ast.AsyncFunctionDef
        ) -> None:
            """Bind the declaration and visit expressions evaluated in this scope."""
            local.add(node.name)
            for value in definition_expressions(node):
                self.visit(value)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            """Apply the same definition-time rules to async functions."""
            self.visit_FunctionDef(node)

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            """Bind a class and visit its enclosing-scope expressions."""
            local.add(node.name)
            for value in (*node.decorator_list, *node.bases):
                self.visit(value)
            for keyword in node.keywords:
                self.visit(keyword.value)

        def visit_Lambda(self, value: ast.Lambda) -> None:
            """Visit defaults, leaving the lambda body in its own scope."""
            for default in (*value.args.defaults, *value.args.kw_defaults):
                if default is not None:
                    self.visit(default)

        def visit_ExceptHandler(self, value: ast.ExceptHandler) -> None:
            """Record an exception target and visit its body."""
            if value.name:
                local.add(value.name)
            self.generic_visit(value)

        def visit_MatchAs(self, value: ast.MatchAs) -> None:
            """Record names captured by as and wildcard patterns."""
            if value.name:
                local.add(value.name)
            self.generic_visit(value)

        def visit_MatchStar(self, value: ast.MatchStar) -> None:
            """Record a starred sequence capture."""
            if value.name:
                local.add(value.name)

        def visit_MatchMapping(self, value: ast.MatchMapping) -> None:
            """Record a mapping rest capture and visit nested patterns."""
            if value.rest:
                local.add(value.rest)
            self.generic_visit(value)

        def visit_comprehension(self, value: ast.comprehension) -> None:
            """Comprehension targets have their own scope."""
            self.visit(value.iter)
            for condition in value.ifs:
                self.visit(condition)

    visitor = Bindings()
    for statement in node.body:
        visitor.visit(statement)
    return local - declared, global_names


def irrefutable_pattern(pattern: ast.pattern) -> bool:
    """Recognize wildcard and capture patterns, including nested as patterns."""
    return isinstance(pattern, ast.MatchAs) and (
        pattern.pattern is None or irrefutable_pattern(pattern.pattern)
    )


def exhaustive_match(node: ast.Match) -> bool:
    """Recognize a terminal unguarded capture or wildcard."""
    case = node.cases[-1]
    return case.guard is None and irrefutable_pattern(case.pattern)


def direct_break(statements: list[ast.stmt]) -> bool:
    """Find breaks belonging to this loop, excluding nested scopes and loops."""

    class Breaks(ast.NodeVisitor):
        """Inspect statements that execute in the surrounding loop."""

        found = False

        def visit_Break(self, value: ast.Break) -> None:
            """Record a break from the surrounding loop."""
            self.found = True

        def visit_For(self, value: ast.For | ast.AsyncFor | ast.While) -> None:
            """Skip nested loop bodies but inspect their else suites."""
            for statement in value.orelse:
                self.visit(statement)

        def visit_AsyncFor(self, value: ast.AsyncFor) -> None:
            """Inspect only a nested async loop's else suite."""
            self.visit_For(value)

        def visit_While(self, value: ast.While) -> None:
            """Inspect only a nested while loop's else suite."""
            self.visit_For(value)

        def visit_FunctionDef(self, value: ast.FunctionDef) -> None:
            """Do not inspect nested functions."""

        def visit_AsyncFunctionDef(self, value: ast.AsyncFunctionDef) -> None:
            """Do not inspect nested async functions."""

        def visit_ClassDef(self, value: ast.ClassDef) -> None:
            """Do not inspect nested classes."""

    visitor = Breaks()
    for statement in statements:
        visitor.visit(statement)
    return visitor.found


class ScopeImports(ast.NodeVisitor):
    """Collect scope bindings through blocks, excluding nested declarations."""

    def __init__(self, aliases: dict[str, str]) -> None:
        """Update the supplied alias map in source order."""
        self.aliases = aliases

    def visit_Import(self, value: ast.Import) -> None:
        """Record imported module names."""
        for alias in value.names:
            top = alias.name.split(".")[0]
            self.aliases[alias.asname or top] = alias.name if alias.asname else top

    def visit_ImportFrom(self, value: ast.ImportFrom) -> None:
        """Record imported values."""
        prefix = "." * value.level + (value.module or "")
        for alias in value.names:
            if alias.name != "*":
                separator = "" if prefix.endswith(".") else "."
                self.aliases[alias.asname or alias.name] = (
                    f"{prefix}{separator}{alias.name}"
                )

    def visit_Name(self, value: ast.Name) -> None:
        """Discard aliases rebound or deleted by a target."""
        if isinstance(value.ctx, (ast.Store, ast.Del)):
            self.aliases.pop(value.id, None)

    def visit_Assign(self, value: ast.Assign) -> None:
        """Discard imports replaced by assignments."""
        self.visit(value.value)
        timing = timing_alias(value.value, self.aliases)
        for target in value.targets:
            for name in ast.walk(target):
                if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store):
                    self.aliases.pop(name.id, None)
            if timing and isinstance(target, ast.Name):
                self.aliases[target.id] = timing

    def visit_AnnAssign(self, value: ast.AnnAssign) -> None:
        """Discard an import replaced by an annotated assignment."""
        # Annotation execution varies by scope and future imports; review it manually.
        if value.value is not None:
            self.visit(value.value)
            timing = timing_alias(value.value, self.aliases)
            self.visit(value.target)
            if timing and isinstance(value.target, ast.Name):
                self.aliases[value.target.id] = timing

    def visit_AugAssign(self, value: ast.AugAssign) -> None:
        """Discard aliases replaced by an augmented assignment."""
        self.visit(value.value)
        self.visit(value.target)

    def visit_NamedExpr(self, value: ast.NamedExpr) -> None:
        """Record a timing alias bound by an assignment expression."""
        self.visit(value.value)
        timing = timing_alias(value.value, self.aliases)
        self.aliases.pop(value.target.id, None)
        if timing:
            self.aliases[value.target.id] = timing

    def visit_With(self, value: ast.With | ast.AsyncWith) -> None:
        """Context targets replace aliases before visiting the body."""
        for item in value.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                for name in ast.walk(item.optional_vars):
                    if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store):
                        self.aliases.pop(name.id, None)
        for statement in value.body:
            self.visit(statement)

    def visit_AsyncWith(self, value: ast.AsyncWith) -> None:
        """Apply the same binding rules to async context managers."""
        self.visit_With(value)

    def branches(self, alternatives: Iterable[Iterable[ast.AST]]) -> None:
        """Prefer possible sleep aliases across mutually exclusive branches.
        Review other mixed timer targets manually."""
        # Return, raise, and nested early exits are not modeled as a control-flow graph.
        before = self.aliases.copy()
        merged: dict[str, str] = {}
        # Broad names rank aliases; the shared predicate identifies primitives.
        timing = {
            "time",
            "asyncio",
            "signal",
            "threading",
            "concurrent.futures",
            "sleep",
            "wait",
            "wait_for",
            "timeout",
            "timeout_at",
        }

        def is_timing(target: str) -> bool:
            """Prefer timing aliases when alternatives bind the same name."""
            return target in timing or target.rsplit(".", 1)[-1] in timing

        for statements in alternatives:
            self.aliases.clear()
            self.aliases.update(before)
            for statement in statements:
                self.visit(statement)
            for name, target in self.aliases.items():
                old = merged.get(name, "")
                if (
                    name not in merged
                    or (is_timing_target(target) and not is_timing_target(old))
                    or (
                        is_timing_target(target)
                        and target.endswith(".sleep")
                        and not (is_timing_target(old) and old.endswith(".sleep"))
                    )
                    or (
                        not is_timing_target(old)
                        and is_timing(target)
                        and not is_timing(old)
                    )
                    or (
                        not is_timing_target(old)
                        and target.endswith(".sleep")
                        and not old.endswith(".sleep")
                    )
                ):
                    merged[name] = target
        self.aliases.clear()
        self.aliases.update(merged)

    def visit_If(self, value: ast.If) -> None:
        """Retain either branch as a possible deferred binding."""
        self.visit(value.test)
        self.branches([value.body, value.orelse])

    def visit_Try(self, value: ast.Try | ast.TryStar) -> None:
        """Keep try and handler alternatives before the unconditional finally."""
        alternatives: list[list[ast.AST]] = [[*value.body, *value.orelse]]
        alternatives.extend(
            [*value.body[:index], handler]
            for handler in value.handlers
            for index in range(len(value.body) + 1)
        )
        self.branches(alternatives)
        for statement in value.finalbody:
            self.visit(statement)

    def visit_ExceptHandler(self, value: ast.ExceptHandler) -> None:
        """Mask an exception target during its body and clear it afterward."""
        if value.type is not None:
            self.visit(value.type)
        if value.name:
            self.aliases.pop(value.name, None)
        for statement in value.body:
            self.visit(statement)
        if value.name:
            self.aliases.pop(value.name, None)

    def visit_TryStar(self, value: ast.TryStar) -> None:
        """Apply conservative exception branches to exception groups."""
        self.visit_Try(value)

    def visit_For(self, value: ast.For | ast.AsyncFor) -> None:
        """Retain bindings from both an entered and a skipped loop."""
        self.visit(value.iter)
        # A skipped loop retains the old alias; an entered loop binds its target.
        self.branches(
            [
                value.orelse,
                [value.target, *value.body, *value.orelse],
                *(
                    [value.target, *value.body[: index + 1]]
                    for index, statement in enumerate(value.body)
                    if direct_break([statement])
                ),
            ]
        )

    def visit_AsyncFor(self, value: ast.AsyncFor) -> None:
        """Retain both outcomes of an asynchronous loop."""
        self.visit_For(value)

    def visit_While(self, value: ast.While) -> None:
        """Retain bindings from both an entered and a skipped loop."""
        self.visit(value.test)
        self.branches(
            [
                value.orelse,
                value.body + value.orelse,
                *(
                    value.body[: index + 1]
                    for index, statement in enumerate(value.body)
                    if direct_break([statement])
                ),
            ]
        )

    def visit_MatchAs(self, value: ast.MatchAs) -> None:
        """Discard an alias rebound by a capture pattern."""
        if value.name:
            self.aliases.pop(value.name, None)
        self.generic_visit(value)

    def visit_MatchStar(self, value: ast.MatchStar) -> None:
        """Discard an alias rebound by a starred capture."""
        if value.name:
            self.aliases.pop(value.name, None)

    def visit_MatchMapping(self, value: ast.MatchMapping) -> None:
        """Discard a mapping rest capture and visit nested patterns."""
        if value.rest:
            self.aliases.pop(value.rest, None)
        self.generic_visit(value)

    def visit_Match(self, value: ast.Match) -> None:
        """Retain possible bindings from each case and the no-match path."""
        self.visit(value.subject)
        alternatives: list[list[ast.AST]] = []
        prefix: list[ast.AST] = []
        for case in value.cases:
            alternatives.append(
                [
                    *prefix,
                    case.pattern,
                    *([case.guard] if case.guard else []),
                    *case.body,
                ]
            )
            if case.guard is not None and irrefutable_pattern(case.pattern):
                prefix.extend([case.pattern, case.guard])
        if not exhaustive_match(value):
            alternatives.append(prefix)
        # Refutable guard failures and branch termination can lose possible bindings.
        self.branches(alternatives)

    def visit_FunctionDef(self, value: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        """Visit definition-time expressions without entering the body."""
        for expression in definition_expressions(value):
            self.visit(expression)
        self.aliases.pop(value.name, None)

    def visit_AsyncFunctionDef(self, value: ast.AsyncFunctionDef) -> None:
        """Apply definition-time rules to async functions."""
        self.visit_FunctionDef(value)

    def visit_ClassDef(self, value: ast.ClassDef) -> None:
        """Visit class definition expressions without entering its body."""
        # Class-body global effects are outside this hint and require manual review.
        for expression in (*value.decorator_list, *value.bases):
            self.visit(expression)
        for keyword in value.keywords:
            self.visit(keyword.value)
        self.aliases.pop(value.name, None)

    def visit_Dict(self, value: ast.Dict) -> None:
        """Visit each dictionary key before its corresponding value."""
        for key, item in zip(value.keys, value.values, strict=True):
            if key is not None:
                self.visit(key)
            self.visit(item)

    def visit_Compare(self, value: ast.Compare) -> None:
        """Retain bindings from every comparison short-circuit path."""
        self.visit(value.left)
        self.visit(value.comparators[0])
        remaining = value.comparators[1:]
        self.branches(remaining[:index] for index in range(len(remaining) + 1))

    def visit_BoolOp(self, value: ast.BoolOp) -> None:
        """Retain bindings from every short-circuit path."""
        self.visit(value.values[0])
        self.branches(value.values[1 : index + 1] for index in range(len(value.values)))

    def visit_IfExp(self, value: ast.IfExp) -> None:
        """Merge the two possible conditional expression paths."""
        self.visit(value.test)
        self.branches([[value.body], [value.orelse]])

    def visit_GeneratorExp(self, value: ast.GeneratorExp) -> None:
        """Visit the outer iterable but leave the generator body deferred."""
        self.visit(value.generators[0].iter)

    def comprehension(self, value: ast.ListComp | ast.SetComp | ast.DictComp) -> None:
        """Mask iteration targets while retaining possible outer bindings."""
        first, *rest = value.generators
        self.visit(first.iter)
        entered: list[ast.AST] = [first.target]
        alternatives: list[list[ast.AST]] = [[]]
        for condition in first.ifs:
            entered.append(condition)
            alternatives.append(entered.copy())
        for generator in rest:
            entered.append(generator.iter)
            alternatives.append(entered.copy())
            entered.append(generator.target)
            for condition in generator.ifs:
                entered.append(condition)
                alternatives.append(entered.copy())
        if isinstance(value, ast.DictComp):
            entered.extend([value.key, value.value])
        else:
            entered.append(value.elt)
        self.branches([*alternatives, entered])

    def visit_ListComp(self, node: ast.ListComp) -> None:
        """Track the list comprehension's possible bindings."""
        self.comprehension(node)

    def visit_SetComp(self, node: ast.SetComp) -> None:
        """Track the set comprehension's possible bindings."""
        self.comprehension(node)

    def visit_DictComp(self, node: ast.DictComp) -> None:
        """Track the dictionary comprehension's possible bindings."""
        self.comprehension(node)

    def visit_Lambda(self, value: ast.Lambda) -> None:
        """Visit lambda defaults without entering the deferred body."""
        for default in (*value.args.defaults, *value.args.kw_defaults):
            if default is not None:
                self.visit(default)
