"""Find Python polling candidates without interpreting embedded shell strings."""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from scripts.polling_guard.common import CONFIG_NAMES, Site, config_enabled


def dotted(node: ast.AST) -> str:
    """Return a syntactic callable name without resolving dynamic imports."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{dotted(node.value)}.{node.attr}"
    return ""


def timing_alias(node: ast.AST, aliases: dict[str, str]) -> str | None:
    """Resolve direct assignments to recognized timing primitives."""
    name = dotted(node)
    first, dot, rest = name.partition(".")
    target = aliases.get(first, first) + (dot + rest if dot else "")
    return (
        target
        if target.rsplit(".", 1)[-1]
        in {"call_later", "call_at", "Timer", "TimerHandle"}
        or target
        in {
            "time.sleep",
            "asyncio.sleep",
            "asyncio.wait",
            "asyncio.wait_for",
            "asyncio.timeout",
            "asyncio.timeout_at",
            "concurrent.futures.wait",
        }
        else None
    )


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

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            """Bind a nested function without reading its body."""
            local.add(node.name)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            """Bind a nested async function without reading its body."""
            local.add(node.name)

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            """Bind a nested class without reading its body."""
            local.add(node.name)

        def visit_Lambda(self, value: ast.Lambda) -> None:
            """Leave lambda bindings in their own scope."""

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


def directly_recursive(
    node: ast.FunctionDef | ast.AsyncFunctionDef, names: set[str]
) -> bool:
    """Find direct self-calls without entering nested declarations."""

    class Calls(ast.NodeVisitor):
        """Collect direct calls made while this function executes."""

        found = False

        def visit_Call(self, call: ast.Call) -> None:
            """Recognize bare self-calls and self or cls method calls."""
            name = dotted(call.func)
            if name in names:
                self.found = True
            self.generic_visit(call)

        def visit_FunctionDef(self, value: ast.FunctionDef) -> None:
            """Visit definition-time expressions, but not the deferred body."""
            for expression in (
                *value.decorator_list,
                *value.args.defaults,
                *value.args.kw_defaults,
                value.returns,
            ):
                if expression is not None:
                    self.visit(expression)

        def visit_AsyncFunctionDef(self, value: ast.AsyncFunctionDef) -> None:
            """Visit async definition-time expressions without its body."""
            for expression in (
                *value.decorator_list,
                *value.args.defaults,
                *value.args.kw_defaults,
                value.returns,
            ):
                if expression is not None:
                    self.visit(expression)

        def visit_ClassDef(self, value: ast.ClassDef) -> None:
            """Skip nested classes."""

        def visit_Lambda(self, value: ast.Lambda) -> None:
            """Skip independently invoked lambdas."""

    visitor = Calls()
    for statement in node.body:
        visitor.visit(statement)
    return visitor.found


def exhaustive_match(node: ast.Match) -> bool:
    """Recognize a terminal unguarded capture or wildcard."""
    case = node.cases[-1]
    return (
        case.guard is None
        and isinstance(case.pattern, ast.MatchAs)
        and case.pattern.pattern is None
    )


def direct_break(statements: list[ast.stmt]) -> bool:
    """Find breaks belonging to this loop, excluding nested scopes and loops."""

    class Breaks(ast.NodeVisitor):
        """Inspect statements that execute in the surrounding loop."""

        found = False

        def visit_Break(self, value: ast.Break) -> None:
            """Record a break from the surrounding loop."""
            self.found = True

        def visit_For(self, value: ast.For | ast.AsyncFor | ast.While) -> None:
            """Do not inspect nested loop bodies."""

        def visit_AsyncFor(self, value: ast.AsyncFor) -> None:
            """Do not inspect nested async loop bodies."""

        def visit_While(self, value: ast.While) -> None:
            """Do not inspect nested while loop bodies."""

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
        for alias in value.names:
            self.aliases[alias.asname or alias.name] = f"{value.module}.{alias.name}"

    def visit_Assign(self, value: ast.Assign) -> None:
        """Discard imports replaced by assignments."""
        timing = timing_alias(value.value, self.aliases)
        for target in value.targets:
            for name in ast.walk(target):
                if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store):
                    self.aliases.pop(name.id, None)
            if timing and isinstance(target, ast.Name):
                self.aliases[target.id] = timing

    def visit_AnnAssign(self, value: ast.AnnAssign) -> None:
        """Discard an import replaced by an annotated assignment."""
        if value.value is not None and isinstance(value.target, ast.Name):
            timing = timing_alias(value.value, self.aliases)
            self.aliases.pop(value.target.id, None)
            if timing:
                self.aliases[value.target.id] = timing

    def visit_With(self, value: ast.With | ast.AsyncWith) -> None:
        """Context targets replace aliases before visiting the body."""
        for item in value.items:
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
        before = self.aliases.copy()
        merged: dict[str, str] = {}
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
                    or (is_timing(target) and not is_timing(old))
                    or (target.endswith(".sleep") and not old.endswith(".sleep"))
                ):
                    merged[name] = target
        self.aliases.clear()
        self.aliases.update(merged)

    def visit_If(self, value: ast.If) -> None:
        """Retain either branch as a possible deferred binding."""
        self.branches([value.body, value.orelse])

    def visit_Try(self, value: ast.Try | ast.TryStar) -> None:
        """Keep try and handler alternatives before the unconditional finally."""
        alternatives = [value.body + value.orelse]
        alternatives.extend(
            value.body[:index] + handler.body
            for handler in value.handlers
            for index in range(len(value.body) + 1)
        )
        self.branches(alternatives)
        for statement in value.finalbody:
            self.visit(statement)

    def visit_TryStar(self, value: ast.TryStar) -> None:
        """Apply conservative exception branches to exception groups."""
        self.visit_Try(value)

    def visit_For(self, value: ast.For | ast.AsyncFor) -> None:
        """Retain bindings from both an entered and a skipped loop."""
        self.branches(
            [
                value.orelse,
                value.body + value.orelse,
                *([value.body] if direct_break(value.body) else []),
            ]
        )

    def visit_AsyncFor(self, value: ast.AsyncFor) -> None:
        """Retain both outcomes of an asynchronous loop."""
        self.visit_For(value)

    def visit_While(self, value: ast.While) -> None:
        """Retain bindings from both an entered and a skipped loop."""
        self.branches(
            [
                value.orelse,
                value.body + value.orelse,
                *([value.body] if direct_break(value.body) else []),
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
        alternatives: list[list[ast.AST]] = [
            [
                case.pattern,
                *([case.guard] if case.guard is not None else []),
                *case.body,
            ]
            for case in value.cases
        ]
        self.branches([*([[]] if not exhaustive_match(value) else []), *alternatives])

    def visit_FunctionDef(self, value: ast.FunctionDef) -> None:
        """A declaration replaces the alias but its body has another scope."""
        self.aliases.pop(value.name, None)

    def visit_AsyncFunctionDef(self, value: ast.AsyncFunctionDef) -> None:
        """An async declaration also rebinds its name."""
        self.aliases.pop(value.name, None)

    def visit_ClassDef(self, value: ast.ClassDef) -> None:
        """A class declaration binds its name without exposing its body."""
        self.aliases.pop(value.name, None)


class PythonSites(ast.NodeVisitor):
    """Find Python wait candidates and retain embedded string literals."""

    def __init__(self, path: str) -> None:
        """Start with a module owner and no active loop."""
        self.path = path
        self.owners: list[str] = []
        self.loops = 0
        self.sites: Counter[Site] = Counter()
        self.aliases: dict[str, str] = {}
        self.module_aliases: dict[str, str] = {}
        self.shadowed: set[str] = set()
        self.comprehension_targets: set[str] = set()
        self.loop_targets: set[str] = set()
        self.match_targets: set[str] = set()
        self.owner_classes: list[bool] = []
        self.lexical_aliases: list[dict[str, str]] = []
        self.recursive_names: list[set[str]] = []
        self.docstrings: set[ast.Constant] = set()
        self.shell_literals: list[tuple[str, str]] = []

    def visit_Module(self, node: ast.Module) -> None:
        """Keep usage examples in declaration docstrings out of embedded shell scans."""
        bindings = ScopeImports(self.module_aliases)
        for statement in node.body:
            bindings.visit(statement)
        for declaration in ast.walk(node):
            if (
                isinstance(
                    declaration,
                    (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
                )
                and declaration.body
            ):
                first = declaration.body[0]
                if (
                    isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)
                ):
                    self.docstrings.add(first.value)
        self.generic_visit(node)

    def add(self, kind: str, detail: str = "") -> None:
        """Count a site under its stable enclosing declaration."""
        symbol = ".".join(self.owners) or "<module>"
        self.sites[Site(self.path, symbol + detail, kind)] += 1

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        """Keep direct imports of timing primitives visible through aliases."""
        for alias in node.names:
            self.aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"

    def visit_Import(self, node: ast.Import) -> None:
        """Keep module aliases such as asyncio as aio visible."""
        for alias in node.names:
            top = alias.name.split(".")[0]
            self.aliases[alias.asname or top] = alias.name if alias.asname else top

    def alternatives(self, branches: list[list[ast.stmt]]) -> None:
        """Scan each branch with its own aliases and retain possible bindings."""
        before = self.aliases.copy()
        merged = before.copy()
        ScopeImports(merged).branches(branches)
        for branch in branches:
            self.aliases = before.copy()
            for statement in branch:
                self.visit(statement)
        self.aliases = merged

    def visit_If(self, node: ast.If) -> None:
        """Scan conditional branches without treating them as sequential."""
        self.visit(node.test)
        self.alternatives([node.body, node.orelse])

    def visit_Try(self, node: ast.Try | ast.TryStar) -> None:
        """Scan try alternatives before the unconditional finally body."""
        before = self.aliases.copy()
        merged = self.aliases.copy()
        ScopeImports(merged).visit_Try(node)
        prefix = before.copy()
        ScopeImports(prefix).branches(
            node.body[:index] for index in range(len(node.body) + 1)
        )
        self.aliases = before.copy()
        for statement in (*node.body, *node.orelse):
            self.visit(statement)
        for handler in node.handlers:
            self.aliases = prefix.copy()
            if handler.type is not None:
                self.visit(handler.type)
            for statement in handler.body:
                self.visit(statement)
        self.aliases = merged.copy()
        for statement in node.finalbody:
            self.visit(statement)
        self.aliases = merged

    def visit_TryStar(self, node: ast.TryStar) -> None:
        """Scan exception-group branches using the same prefix logic."""
        self.visit_Try(node)

    def context_with(self, node: ast.With | ast.AsyncWith) -> None:
        """Bind context targets before scanning the body."""
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                self.visit(item.optional_vars)
                targets = {
                    part.id
                    for part in ast.walk(item.optional_vars)
                    if isinstance(part, ast.Name) and isinstance(part.ctx, ast.Store)
                }
                for target in targets:
                    self.aliases.pop(target, None)
                self.loop_targets = self.loop_targets | targets
        for statement in node.body:
            self.visit(statement)

    visit_With = context_with
    visit_AsyncWith = context_with

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        """Hide an alias captured by this pattern."""
        if node.name:
            self.aliases.pop(node.name, None)
            self.match_targets.add(node.name)
        self.generic_visit(node)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        """Hide an alias captured by a starred pattern."""
        if node.name:
            self.aliases.pop(node.name, None)
            self.match_targets.add(node.name)

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        """Hide a mapping rest capture and visit nested patterns."""
        if node.rest:
            self.aliases.pop(node.rest, None)
            self.match_targets.add(node.rest)
        self.generic_visit(node)

    def visit_Match(self, node: ast.Match) -> None:
        """Scan each case independently while retaining possible later aliases."""
        self.visit(node.subject)
        before, old_targets = self.aliases.copy(), self.match_targets
        merged = before.copy()
        alternatives: list[list[ast.AST]] = [
            [
                case.pattern,
                *([case.guard] if case.guard is not None else []),
                *case.body,
            ]
            for case in node.cases
        ]
        ScopeImports(merged).branches(
            [*([[]] if not exhaustive_match(node) else []), *alternatives]
        )
        for case in node.cases:
            self.aliases = before.copy()
            self.match_targets = old_targets.copy()
            self.visit(case.pattern)
            if case.guard is not None:
                self.visit(case.guard)
            for statement in case.body:
                self.visit(statement)
        self.aliases, self.match_targets = merged, old_targets

    def named(
        self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
    ) -> None:
        """Keep class evaluation in scope; reset separately invoked function bodies."""
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self.visit(node.args)
            for expression in (*node.decorator_list, node.returns):
                if expression is not None:
                    self.visit(expression)
        else:
            for expression in (*node.decorator_list, *node.bases):
                self.visit(expression)
            for keyword in node.keywords:
                self.visit(keyword.value)
        old_loops = self.loops
        old_aliases = self.aliases
        old_shadowed = self.shadowed
        is_class = isinstance(node, ast.ClassDef)
        inherited = self.lexical_aliases[-1] if self.lexical_aliases else {}
        recursive_names: set[str] = set()
        if is_class:
            self.aliases = self.aliases.copy()
            future = inherited.copy()
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            method = bool(self.owner_classes and self.owner_classes[-1])
            local, global_names = function_bindings(node)
            if method:
                recursive_names.add(f"{self.owners[-1]}.{node.name}")
                positional = (*node.args.posonlyargs, *node.args.args)
                is_static = any(
                    dotted(item).rsplit(".", 1)[-1] == "staticmethod"
                    for item in node.decorator_list
                )
                if positional and not is_static:
                    recursive_names.add(f"{positional[0].arg}.{node.name}")
            elif node.name not in local:
                recursive_names.add(node.name)
            self.loops = int(directly_recursive(node, recursive_names))
            self.aliases = {
                name: target
                for name, target in self.module_aliases.items()
                if name not in self.shadowed or name in global_names
            } | inherited
            for name in local:
                self.aliases.pop(name, None)
            for name in global_names:
                if name in self.module_aliases:
                    self.aliases[name] = self.module_aliases[name]
            self.shadowed = (self.shadowed | local) - global_names
            future = self.aliases.copy()
            bindings = ScopeImports(future)
            for statement in node.body:
                bindings.visit(statement)
        else:
            future = inherited.copy()
        self.owners.append(node.name)
        self.owner_classes.append(is_class)
        self.lexical_aliases.append(future)
        self.recursive_names.append(recursive_names)
        for statement in node.body:
            self.visit(statement)
        self.owners.pop()
        self.owner_classes.pop()
        self.lexical_aliases.pop()
        self.recursive_names.pop()
        self.loops = old_loops
        self.aliases = old_aliases
        self.shadowed = old_shadowed
        self.aliases.pop(node.name, None)

    visit_ClassDef = named
    visit_FunctionDef = named
    visit_AsyncFunctionDef = named

    def visit_Lambda(self, node: ast.Lambda) -> None:
        """Keep defaults in the enclosing scope and reset only the lambda body."""
        self.lambda_body(node)

    def lambda_body(self, node: ast.Lambda, call: ast.Call | None = None) -> None:
        """Evaluate defaults and arguments before the optionally immediate body."""
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        if call is not None:
            for arg in call.args:
                self.visit(arg)
            for keyword in call.keywords:
                self.visit(keyword.value)
        old_loops = self.loops
        old_aliases = self.aliases
        old_shadowed = self.shadowed
        local = {
            arg.arg
            for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
        }
        local.update(arg.arg for arg in (node.args.vararg, node.args.kwarg) if arg)
        self.aliases = {
            name: value for name, value in self.aliases.items() if name not in local
        }
        self.shadowed = self.shadowed | local
        self.loops = old_loops if call is not None else 0
        self.visit(node.body)
        self.loops = old_loops
        self.aliases = old_aliases
        self.shadowed = old_shadowed

    def loop(self, node: ast.For | ast.AsyncFor | ast.While) -> None:
        """Visit one-shot iterable and completion waits in their enclosing scope.
        Review recurrence through helper calls separately."""
        if isinstance(node, (ast.For, ast.AsyncFor)):
            self.visit(node.iter)
        old_aliases, old_shadowed, old_targets = (
            self.aliases,
            self.shadowed,
            self.loop_targets,
        )
        possible = old_aliases.copy()
        ScopeImports(possible).visit(node)
        self.aliases = old_aliases.copy()
        if isinstance(node, (ast.For, ast.AsyncFor)):
            targets = {
                value.id
                for value in ast.walk(node.target)
                if isinstance(value, ast.Name) and isinstance(value.ctx, ast.Store)
            }
            self.aliases = {
                name: value
                for name, value in self.aliases.items()
                if name not in targets
            }
            self.shadowed = self.shadowed | targets
            self.loop_targets = self.loop_targets | targets
        self.loops += 1
        self.visit(node.test if isinstance(node, ast.While) else node.target)
        for statement in node.body:
            self.visit(statement)
        self.loops -= 1
        straight_break = isinstance(node.body[-1], ast.Break) and all(
            isinstance(
                statement,
                (
                    ast.Import,
                    ast.ImportFrom,
                    ast.Assign,
                    ast.AnnAssign,
                    ast.Expr,
                    ast.Pass,
                ),
            )
            for statement in node.body[:-1]
        )
        if isinstance(node, ast.While) and any(
            isinstance(part, ast.NamedExpr) for part in ast.walk(node.test)
        ):
            straight_break = False
        self.aliases, self.shadowed, self.loop_targets = (
            old_aliases.copy() if straight_break else possible.copy(),
            old_shadowed,
            old_targets,
        )
        for statement in node.orelse:
            self.visit(statement)
        self.aliases = possible

    visit_For = loop
    visit_AsyncFor = loop
    visit_While = loop

    def comprehension(
        self, node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp
    ) -> None:
        """Count bodies and filters after evaluating the outer iterable once."""
        self.visit(node.generators[0].iter)
        old_aliases, old_shadowed = self.aliases, self.shadowed
        old_targets = self.comprehension_targets
        self.aliases = self.aliases.copy()
        self.loops += 1
        for index, generator in enumerate(node.generators):
            if index:
                self.visit(generator.iter)
            targets = {
                item.id
                for item in ast.walk(generator.target)
                if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store)
            }
            for target in targets:
                self.aliases.pop(target, None)
            self.shadowed = self.shadowed | targets
            self.comprehension_targets = self.comprehension_targets | targets
            for condition in generator.ifs:
                self.visit(condition)
        if isinstance(node, ast.DictComp):
            self.visit(node.key)
            self.visit(node.value)
        else:
            self.visit(node.elt)
        self.loops -= 1
        self.aliases, self.shadowed = old_aliases, old_shadowed
        self.comprehension_targets = old_targets

    visit_ListComp = comprehension
    visit_SetComp = comprehension
    visit_DictComp = comprehension
    visit_GeneratorExp = comprehension

    def visit_Call(self, node: ast.Call) -> None:
        """Count loop waits and timer APIs; standalone deadlines do not recur."""
        name = dotted(node.func)
        first, dot, rest = name.partition(".")
        name = self.aliases.get(first, first) + (dot + rest if dot else "")
        if isinstance(node.func, ast.Name) and first in (
            self.comprehension_targets | self.loop_targets | self.match_targets
        ):
            name = self.aliases.get(first, "")
        tail = name.rsplit(".", 1)[-1]
        if name in {"dict", "os.environ.update"}:
            for keyword in node.keywords:
                if keyword.arg:
                    self.config(ast.Constant(keyword.arg), keyword.value)
        if name == "os.environ.setdefault" and len(node.args) >= 2:
            self.config(node.args[0], node.args[1])
        if self.loops and tail == "sleep":
            self.add("loop-sleep")
        elif self.loops and (
            (
                tail in {"wait_for", "timeout", "timeout_at"}
                and timed_argument(
                    node,
                    1 if tail == "wait_for" else 0,
                    {"timeout": "delay", "timeout_at": "when"}.get(tail, "timeout"),
                )
            )
            or (
                tail == "wait"
                and timed_argument(
                    node,
                    None
                    if name == "asyncio.wait"
                    else 1
                    if name == "concurrent.futures.wait"
                    else 0,
                )
            )
            or (
                name
                in {"workflow.wait_condition", "temporalio.workflow.wait_condition"}
                and timed_argument(node, None)
            )
        ):
            self.add("loop-timeout")
        if name == "signal.setitimer":
            interval = next(
                (
                    keyword.value
                    for keyword in node.keywords
                    if keyword.arg == "interval"
                ),
                node.args[2] if len(node.args) > 2 else None,
            )
            seconds = next(
                (
                    keyword.value
                    for keyword in node.keywords
                    if keyword.arg == "seconds"
                ),
                node.args[1] if len(node.args) > 1 else None,
            )
            if interval is not None and not any(
                isinstance(value, ast.Constant) and value.value == 0
                for value in (interval, seconds)
            ):
                self.add("scheduled-callback")
        if tail in {"call_later", "call_at", "Timer", "TimerHandle"}:
            callback = (
                node.args[1]
                if len(node.args) > 1
                else next(
                    (
                        arg.value
                        for arg in node.keywords
                        if arg.arg in {"callback", "function"}
                    ),
                    None,
                )
            )
            recursive = bool(
                self.recursive_names
                and callback is not None
                and dotted(callback) in self.recursive_names[-1]
            )
            if self.loops or recursive:
                self.add("scheduled-callback")
        if tail in {
            "Sweep",
            "ScheduleIntervalSpec",
            "ScheduleSpec",
            "CronTrigger",
            "IntervalTrigger",
        }:
            detail = (
                f"[{node.args[0].value}]"
                if node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                else ""
            )
            self.add("schedule", detail)
        if isinstance(node.func, ast.Lambda):
            self.lambda_body(node.func, node)
        else:
            self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        """Collect non-docstring literals for the later shell scan."""
        if isinstance(node.value, str) and node not in self.docstrings:
            symbol = ".".join(self.owners) or "<module>"
            self.shell_literals.append((symbol, node.value))

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        """Collect one static command shape and visit its evaluated expressions."""
        symbol = ".".join(self.owners) or "<module>"
        literal = "".join(
            part.value
            if isinstance(part, ast.Constant) and isinstance(part.value, str)
            else "__GE_DYNAMIC__"
            for part in node.values
        )
        self.shell_literals.append((symbol, literal))

        def expressions(value: ast.JoinedStr) -> None:
            """Visit interpolations, including nested format specifications."""
            for part in value.values:
                if isinstance(part, ast.FormattedValue):
                    self.visit(part.value)
                    if isinstance(part.format_spec, ast.JoinedStr):
                        expressions(part.format_spec)

        expressions(node)

    def config(self, key: ast.AST, value: ast.AST) -> None:
        """Count named settings in assignments and dictionary construction."""
        if isinstance(key, ast.Subscript):
            key = key.slice
        name = (
            key.id
            if isinstance(key, ast.Name)
            else key.value
            if isinstance(key, ast.Constant)
            else None
        )
        if (
            isinstance(name, str)
            and name in CONFIG_NAMES
            and config_enabled(name, ast.unparse(value).strip("'\""))
        ):
            self.sites[Site(self.path, name, "polling-config")] += 1

    def visit_Assign(self, node: ast.Assign) -> None:
        """Inspect assignment targets without treating text literals as settings."""
        timing = timing_alias(node.value, self.aliases)
        self.visit(node.value)
        for target in node.targets:
            self.config(target, node.value)
            self.visit(target)
            for name in ast.walk(target):
                if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store):
                    self.aliases.pop(name.id, None)
            if timing and isinstance(target, ast.Name):
                self.aliases[target.id] = timing

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        """Inspect annotated assignments with values."""
        if node.value is not None:
            timing = timing_alias(node.value, self.aliases)
            self.visit(node.value)
            self.config(node.target, node.value)
            self.visit(node.target)
            if isinstance(node.target, ast.Name):
                self.aliases.pop(node.target.id, None)
                if timing:
                    self.aliases[node.target.id] = timing
        self.visit(node.annotation)

    def visit_Dict(self, node: ast.Dict) -> None:
        """Inspect configuration dictionary keys and values."""
        for key, value in zip(node.keys, node.values, strict=True):
            if key is not None:
                self.config(key, value)
        self.generic_visit(node)


def timed_argument(node: ast.Call, position: int | None, name: str = "timeout") -> bool:
    """Literal None disables a timeout; dynamic expressions remain candidates."""
    value = next(
        (arg.value for arg in node.keywords if arg.arg == name),
        node.args[position]
        if position is not None and len(node.args) > position
        else None,
    )
    return value is not None and not (
        isinstance(value, ast.Constant) and value.value is None
    )


@dataclass(frozen=True)
class PythonScan:
    """Return Python sites and embedded literals for the later shell scanner."""

    sites: Counter[Site]
    shell_literals: tuple[tuple[str, str], ...]


def scan_python(path: str, source: str) -> PythonScan:
    """Scan Python and retain non-docstring literals without scanning them yet."""
    visitor = PythonSites(path)
    visitor.visit(ast.parse(source, filename=path))
    return PythonScan(visitor.sites, tuple(visitor.shell_literals))
