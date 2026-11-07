"""Find Python polling candidates and retain embedded shell literals."""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Callable, Sequence
from copy import copy
from dataclasses import dataclass

from scripts.polling_guard.bindings import (
    TEMPORAL_WAIT_TARGETS,
    ScopeImports,
    definition_expressions,
    dotted,
    exhaustive_match,
    function_bindings,
    irrefutable_pattern,
    timing_alias,
)
from scripts.polling_guard.common import CONFIG_NAMES, Site, config_enabled


def visit_assignment_target(
    node: ast.AST, visit: Callable[[ast.AST], object], bind: Callable[[str], None]
) -> None:
    """Evaluate and bind assignment targets from left to right."""
    if isinstance(node, ast.Name):
        bind(node.id)
    elif isinstance(node, (ast.Tuple, ast.List)):
        for item in node.elts:
            visit_assignment_target(item, visit, bind)
    elif isinstance(node, ast.Starred):
        visit_assignment_target(node.value, visit, bind)
    else:
        visit(node)


def match_captures(pattern: ast.pattern) -> set[str]:
    """Return names captured by a successfully matched pattern."""
    names: set[str] = set()
    for part in ast.walk(pattern):
        if isinstance(part, (ast.MatchAs, ast.MatchStar)) and part.name:
            names.add(part.name)
        elif isinstance(part, ast.MatchMapping) and part.rest:
            names.add(part.rest)
    return names


def simple_break(statements: Sequence[ast.stmt]) -> bool:
    """Recognize a direct break after straight-line statements."""
    return (
        bool(statements)
        and isinstance(statements[-1], ast.Break)
        and all(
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
            for statement in statements[:-1]
        )
    )


def loop_fallthrough(statements: Sequence[ast.stmt]) -> list[ast.stmt]:
    """Exclude direct conditional-break branches from loop-else alias hints."""
    result: list[ast.stmt] = []
    for statement in statements:
        if isinstance(statement, ast.If) and (
            simple_break(statement.body) or simple_break(statement.orelse)
        ):
            filtered = copy(statement)
            filtered.body = [] if simple_break(statement.body) else statement.body
            filtered.orelse = [] if simple_break(statement.orelse) else statement.orelse
            result.append(filtered)
        else:
            result.append(statement)
    return result


def directly_recursive(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    names: set[str],
    future_annotations: bool,
) -> bool:
    """Find direct self-calls without entering nested declarations."""
    # Async self-calls may be unconsumed; verify coroutine consumption manually.

    class Calls(ast.NodeVisitor):
        """Collect direct calls made while this function executes."""

        def __init__(self) -> None:
            """Track the result and names shadowed by immediate lambdas."""
            self.found = False
            self.shadowed: set[str] = set()

        def visit_Call(self, call: ast.Call) -> None:
            """Recognize bare self-calls and self or cls method calls."""
            name = dotted(call.func)
            if name in names and name.partition(".")[0] not in self.shadowed:
                self.found = True
            self.generic_visit(call)
            if isinstance(call.func, ast.Lambda):
                args = call.func.args
                local = {
                    arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)
                }
                local.update(arg.arg for arg in (args.vararg, args.kwarg) if arg)
                old_shadowed = self.shadowed
                self.shadowed = old_shadowed | local
                self.visit(call.func.body)
                self.shadowed = old_shadowed

        def visit_FunctionDef(
            self, value: ast.FunctionDef | ast.AsyncFunctionDef
        ) -> None:
            """Visit expressions evaluated when the nested function is defined."""
            expressions = (
                (*value.decorator_list, *value.args.defaults, *value.args.kw_defaults)
                if future_annotations
                else definition_expressions(value)
            )
            for expression in expressions:
                if expression is not None:
                    self.visit(expression)

        def visit_AsyncFunctionDef(self, value: ast.AsyncFunctionDef) -> None:
            """Apply the same definition-time rules to async functions."""
            self.visit_FunctionDef(value)

        def visit_ClassDef(self, value: ast.ClassDef) -> None:
            """Visit class headers without entering their bodies."""
            for expression in (*value.decorator_list, *value.bases):
                self.visit(expression)
            for keyword in value.keywords:
                self.visit(keyword.value)

        def visit_Lambda(self, value: ast.Lambda) -> None:
            """Visit defaults but leave deferred lambda bodies alone."""
            for default in (*value.args.defaults, *value.args.kw_defaults):
                if default is not None:
                    self.visit(default)

        def visit_GeneratorExp(self, value: ast.GeneratorExp) -> None:
            """Visit the eager outer iterable; review consumed generators manually."""
            self.visit(value.generators[0].iter)

        def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
            """Visit evaluated local targets and values, not their annotations."""
            if node.value is not None:
                self.visit(node.value)
            if not isinstance(node.target, ast.Name):
                self.visit(node.target)

        def visit_TypeAlias(self, node: ast.TypeAlias) -> None:
            """Leave a type alias's lazy value outside the execution scope."""

        def bind_target(self, name: str) -> None:
            """Mask a comprehension binding for subsequent target expressions."""
            self.shadowed = self.shadowed | {name}

        def comprehension(
            self, node: ast.ListComp | ast.SetComp | ast.DictComp
        ) -> None:
            """Visit eager comprehensions with their local target names masked."""
            old_shadowed = self.shadowed
            self.visit(node.generators[0].iter)
            for generator in node.generators:
                for item in ast.walk(generator.target):
                    if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store):
                        self.bind_target(item.id)
            for index, generator in enumerate(node.generators):
                if index:
                    self.visit(generator.iter)
                visit_assignment_target(generator.target, self.visit, self.bind_target)
                for condition in generator.ifs:
                    self.visit(condition)
            if isinstance(node, ast.DictComp):
                self.visit(node.key)
                self.visit(node.value)
            else:
                self.visit(node.elt)
            self.shadowed = old_shadowed

        visit_ListComp = comprehension
        visit_SetComp = comprehension
        visit_DictComp = comprehension

    visitor = Calls()
    for statement in node.body:
        visitor.visit(statement)
    return visitor.found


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
        self.future_annotations = False

    def visit_Module(self, node: ast.Module) -> None:
        """Collect module bindings and detect postponed annotations."""
        # Annotation hints follow the repository's pinned runtime semantics;
        # later-runtime default-lazy annotation modes require manual review.
        self.future_annotations = any(
            isinstance(statement, ast.ImportFrom)
            and statement.module == "__future__"
            and any(alias.name == "annotations" for alias in statement.names)
            for statement in node.body
        )
        bindings = ScopeImports(self.module_aliases)

        def mark_nontimer(name: str) -> None:
            """Preserve known module bindings for deferred lookups."""
            self.module_aliases.setdefault(name, "")

        # ScopeImports visits declaration expressions, not nested declaration bodies.
        # Wrapped mutations and compound module effects require manual review.
        for statement in node.body:
            bindings.visit(statement)
            if isinstance(
                statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                mark_nontimer(statement.name)
            elif isinstance(statement, ast.Assign):
                # Unresolved unpacking is not proof of a non-timing binding.
                for target in statement.targets:
                    if isinstance(target, ast.Name):
                        mark_nontimer(target.id)
            elif (
                isinstance(statement, ast.AnnAssign)
                and statement.value is not None
                and isinstance(statement.target, ast.Name)
            ):
                mark_nontimer(statement.target.id)
            elif isinstance(statement, ast.Expr) and isinstance(
                statement.value, ast.NamedExpr
            ):
                mark_nontimer(statement.value.target.id)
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
        ScopeImports(self.aliases).visit_ImportFrom(node)

    def visit_Import(self, node: ast.Import) -> None:
        """Keep module aliases such as asyncio as aio visible."""
        for alias in node.names:
            top = alias.name.split(".")[0]
            self.aliases[alias.asname or top] = alias.name if alias.asname else top

    def alternatives(self, branches: Sequence[Sequence[ast.AST]]) -> None:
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
        final_entry = before.copy()
        ScopeImports(final_entry).branches(
            [
                [*node.body, *node.orelse],
                *(
                    [*node.body[:index], handler]
                    for handler in node.handlers
                    for index in range(len(node.body) + 1)
                ),
            ]
        )
        prefix = before.copy()
        ScopeImports(prefix).branches(
            node.body[:index] for index in range(len(node.body) + 1)
        )
        self.aliases = before.copy()
        for statement in (*node.body, *node.orelse):
            self.visit(statement)
        # Cross-handler binding effects in exception-match expressions need review.
        for handler in node.handlers:
            self.aliases = prefix.copy()
            if handler.type is not None:
                self.visit(handler.type)
            if handler.name:
                self.aliases[handler.name] = ""
            for statement in handler.body:
                self.visit(statement)
        self.aliases = final_entry
        for statement in node.finalbody:
            self.visit(statement)
        self.aliases = merged

    def visit_TryStar(self, node: ast.TryStar) -> None:
        """Scan exception-group branches using the same prefix logic."""
        # Cumulative effects of multiple matching handlers require manual review.
        self.visit_Try(node)

    def context_with(self, node: ast.With | ast.AsyncWith) -> None:
        """Bind context targets before scanning the body."""
        # Branch summaries retain known timers; unresolved star imports need review.
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                visit_assignment_target(
                    item.optional_vars, self.visit, self.bind_context_target
                )
        for statement in node.body:
            self.visit(statement)

    def bind_context_target(self, name: str) -> None:
        """Keep a context target masked for the rest of its scope."""
        self.aliases[name] = ""
        self.loop_targets = self.loop_targets | {name}

    def bind_loop_target(self, name: str) -> None:
        """Mask a loop target in its body and later target expressions."""
        self.bind_context_target(name)
        self.shadowed = self.shadowed | {name}

    def bind_comprehension_target(self, name: str) -> None:
        """Mask a comprehension name without rebinding its enclosing scope."""
        self.aliases[name] = ""
        self.shadowed = self.shadowed | {name}
        self.comprehension_targets = self.comprehension_targets | {name}

    def bind_assignment_target(self, name: str) -> None:
        """Mask a directly rebound or deleted name."""
        self.aliases[name] = ""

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
        """Scan cases with bindings left by failed irrefutable guards."""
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
        if exhaustive_match(node):
            captures = [match_captures(case.pattern) for case in node.cases]
            for name in set.intersection(*captures):
                merged.setdefault(name, "")
        entry, entry_targets = before.copy(), old_targets.copy()
        for case in node.cases:
            self.aliases = entry.copy()
            self.match_targets = entry_targets.copy()
            self.visit(case.pattern)
            if case.guard is not None:
                self.visit(case.guard)
                if irrefutable_pattern(case.pattern):
                    entry, entry_targets = (
                        self.aliases.copy(),
                        self.match_targets.copy(),
                    )
            for statement in case.body:
                self.visit(statement)
        self.aliases, self.match_targets = merged, old_targets

    def named(
        self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
    ) -> None:
        """Keep class evaluation in scope; reset separately invoked function bodies."""
        # Implicit calls through inline lambda decorators require manual review.
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            expressions = (
                (*node.decorator_list, *node.args.defaults, *node.args.kw_defaults)
                if self.future_annotations
                else definition_expressions(node)
            )
            for expression in expressions:
                if expression is not None:
                    self.visit(expression)
        else:
            for expression in (*node.decorator_list, *node.bases):
                self.visit(expression)
            for keyword in node.keywords:
                self.visit(keyword.value)
        # Definition expressions use enclosing state; scope state is restored together.
        old_loops = self.loops
        old_aliases = self.aliases
        old_shadowed = self.shadowed
        old_targets = self.loop_targets
        is_class = isinstance(node, ast.ClassDef)
        inherited = self.lexical_aliases[-1] if self.lexical_aliases else {}
        recursive_names: set[str] = set()
        if is_class:
            self.aliases = (
                self.module_aliases | inherited
                if self.owner_classes and self.owner_classes[-1]
                else self.aliases.copy()
            )
            future = inherited.copy()
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            method = bool(self.owner_classes and self.owner_classes[-1])
            # Python rejects assignment expressions in function annotations.
            local, global_names = function_bindings(node)
            if method:
                # Aliased decorators and fully qualified nested-class calls need review.
                if self.owners[-1] not in local:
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
            self.loops = int(
                directly_recursive(node, recursive_names, self.future_annotations)
            )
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
        self.loop_targets = old_targets
        self.aliases[node.name] = ""

    visit_ClassDef = named
    visit_FunctionDef = named
    visit_AsyncFunctionDef = named

    def visit_arg(self, node: ast.arg) -> None:
        """Visit argument annotations only when Python evaluates them."""
        if node.annotation is not None and not self.future_annotations:
            self.visit(node.annotation)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        """Keep defaults in the enclosing scope and reset only the lambda body."""
        self.lambda_body(node)

    def lambda_body(self, node: ast.Lambda, call: ast.Call | None = None) -> None:
        """Evaluate defaults and arguments before the optionally immediate body."""
        # Deferred bodies may resolve later enclosing bindings; review them manually.
        # Immediate argument-to-parameter aliasing also requires manual review.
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
        Review loop-carried aliases, complex breaks and helper recurrence manually."""
        if isinstance(node, (ast.For, ast.AsyncFor)):
            self.visit(node.iter)
        old_aliases, old_shadowed, old_targets = (
            self.aliases,
            self.shadowed,
            self.loop_targets,
        )
        possible = old_aliases.copy()
        ScopeImports(possible).visit(node)
        else_entry = old_aliases.copy()
        before_else = copy(node)
        before_else.orelse = []
        before_else.body = loop_fallthrough(node.body)
        ScopeImports(else_entry).visit(before_else)
        self.aliases = old_aliases.copy()
        self.loops += 1
        if isinstance(node, ast.While):
            self.visit(node.test)
        else:
            visit_assignment_target(node.target, self.visit, self.bind_loop_target)
        for statement in node.body:
            self.visit(statement)
        self.loops -= 1
        straight_break = simple_break(node.body)
        if isinstance(node, ast.While) and any(
            isinstance(part, ast.NamedExpr) for part in ast.walk(node.test)
        ):
            straight_break = False
        self.aliases, self.shadowed, self.loop_targets = (
            old_aliases.copy() if straight_break else else_entry,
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
        # All targets are local after the eager first iterable, even in later iterables.
        for generator in node.generators:
            for item in ast.walk(generator.target):
                if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store):
                    self.bind_comprehension_target(item.id)
        self.loops += 1
        for index, generator in enumerate(node.generators):
            if index:
                self.visit(generator.iter)
            visit_assignment_target(
                generator.target, self.visit, self.bind_comprehension_target
            )
            for condition in generator.ifs:
                self.visit(condition)
        if isinstance(node, ast.DictComp):
            self.visit(node.key)
            self.visit(node.value)
        else:
            self.visit(node.elt)
        self.loops -= 1
        # Class-body lookup and enclosing-scope walrus bindings need manual review.
        self.aliases, self.shadowed = old_aliases, old_shadowed
        self.comprehension_targets = old_targets

    visit_ListComp = comprehension
    visit_SetComp = comprehension
    visit_DictComp = comprehension
    visit_GeneratorExp = comprehension

    def visit_Dict(self, node: ast.Dict) -> None:
        """Inspect settings and visit dictionary pairs in execution order."""
        for key, value in zip(node.keys, node.values, strict=True):
            if key is not None:
                self.config(key, value)
                self.visit(key)
            self.visit(value)

    def optional_expression(self, node: ast.AST) -> None:
        """Scan an expression once and retain its skipped binding path."""
        merged = self.aliases.copy()
        ScopeImports(merged).branches([[], [node]])
        self.visit(node)
        self.aliases = merged

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        """Scan short-circuit operands without losing skipped aliases."""
        self.visit(node.values[0])
        for value in node.values[1:]:
            self.optional_expression(value)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        """Scan conditional expression branches independently."""
        self.visit(node.test)
        self.alternatives([[node.body], [node.orelse]])

    def visit_Compare(self, node: ast.Compare) -> None:
        """Keep skipped bindings from later chained comparators."""
        self.visit(node.left)
        self.visit(node.comparators[0])
        for value in node.comparators[1:]:
            self.optional_expression(value)

    def visit_Assert(self, node: ast.Assert) -> None:
        """Scan an assertion message without leaking it to the success path."""
        self.visit(node.test)
        if node.msg is not None:
            before = self.aliases.copy()
            self.visit(node.msg)
            self.aliases = before

    def visit_Call(self, node: ast.Call) -> None:
        """Count loop waits and timer APIs; standalone deadlines do not recur."""
        named_callable = isinstance(node.func, ast.NamedExpr)
        if isinstance(node.func, ast.NamedExpr):
            self.visit(node.func)
            name = dotted(node.func.target)
        else:
            name = dotted(node.func)
        first, dot, rest = name.partition(".")
        name = self.aliases.get(first, first) + (dot + rest if dot else "")
        if isinstance(node.func, ast.Name) and first in (
            self.shadowed
            | self.comprehension_targets
            | self.loop_targets
            | self.match_targets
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
            # A sleep(0) recheck loop busy-polls, but the scanner cannot tell it
            # from a yield; the repo's only one is a paging yield, so review these.
            if not zero_delay(node):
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
            or (name in TEMPORAL_WAIT_TARGETS and timed_argument(node, None))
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
        elif named_callable:
            for argument in (*node.args, *node.keywords):
                self.visit(argument)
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
        """Track named settings and assignment bindings in execution order."""
        timing = timing_alias(node.value, self.aliases)
        self.visit(node.value)
        for target in node.targets:
            self.config(target, node.value)
            visit_assignment_target(target, self.visit, self.bind_assignment_target)
            if timing and isinstance(target, ast.Name):
                self.aliases[target.id] = timing

    def visit_Delete(self, node: ast.Delete) -> None:
        """Discard direct bindings while inspecting evaluated targets."""
        for target in node.targets:
            visit_assignment_target(target, self.visit, self.bind_assignment_target)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        """Visit the value before discarding an augmented name binding."""
        self.visit(node.target)
        self.visit(node.value)
        if isinstance(node.target, ast.Name):
            self.aliases[node.target.id] = ""

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        """Track annotated settings and their evaluated bindings."""
        if node.value is not None:
            timing = timing_alias(node.value, self.aliases)
            self.visit(node.value)
            self.config(node.target, node.value)
            visit_assignment_target(
                node.target, self.visit, self.bind_assignment_target
            )
            if timing and isinstance(node.target, ast.Name):
                self.aliases[node.target.id] = timing
        elif not isinstance(node.target, ast.Name):
            self.visit(node.target)
        if not self.future_annotations and (not self.owners or self.owner_classes[-1]):
            self.visit(node.annotation)

    def visit_TypeAlias(self, node: ast.TypeAlias) -> None:
        """Mask the alias name without evaluating its lazy value."""
        if isinstance(node.name, ast.Name):
            self.aliases[node.name.id] = ""

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        """Bind a named expression after evaluating its value."""
        timing = timing_alias(node.value, self.aliases)
        self.visit(node.value)
        if isinstance(node.target, ast.Name):
            self.aliases[node.target.id] = timing or ""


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


def zero_delay(node: ast.Call) -> bool:
    """Treat a literal zero-second sleep as a cooperative yield, not a wait."""
    values = [*node.args[:1]]
    values += [k.value for k in node.keywords if k.arg in {"delay", "seconds", "secs"}]
    return bool(values) and all(
        isinstance(value, ast.Constant) and value.value == 0 for value in values
    )


@dataclass(frozen=True)
class PythonScan:
    """Group sites and literals with fixed fields; the sites counter stays mutable."""

    sites: Counter[Site]
    shell_literals: tuple[tuple[str, str], ...]


def scan_python(path: str, source: str) -> PythonScan:
    """Scan Python and retain non-docstring literals without scanning them yet."""
    visitor = PythonSites(path)
    visitor.visit(ast.parse(source, filename=path))
    return PythonScan(visitor.sites, tuple(visitor.shell_literals))
