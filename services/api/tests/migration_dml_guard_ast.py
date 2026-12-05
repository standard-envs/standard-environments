"""Shared AST traversal, introspection, and container-mutation helpers for DML guard."""

from __future__ import annotations

import ast
from collections.abc import Collection, Iterator

from migration_dml_guard_sql import (
    SqlEnv,
    arg_names,
    drop_names,
    param_default_pairs,
    target_names,
)

_AST_OP_NODES = (ast.expr_context, ast.operator, ast.unaryop, ast.cmpop, ast.boolop)
AST_LEAF_NODES = (ast.Name, ast.Constant, *_AST_OP_NODES)
_SKIP_STMT_EXPR = (ast.stmt, ast.FunctionDef, ast.AsyncFunctionDef, *_AST_OP_NODES)
_SKIP_STMT_CALL = (ast.stmt, ast.FunctionDef, ast.AsyncFunctionDef, *AST_LEAF_NODES)

MUTATING_METHODS = frozenset(
    {
        "append",
        "extend",
        "insert",
        "pop",
        "clear",
        "update",
        "setdefault",
        "remove",
        "sort",
        "reverse",
        "add",
        "discard",
    }
)
INTROSPECT_CALLS = frozenset(
    {
        "hasattr",
        "isinstance",
        "issubclass",
        "callable",
        "repr",
        "str",
        "id",
        "type",
        "list",
        "tuple",
        "set",
        "iter",
        "next",
    }
)

_LamScope = tuple[str, frozenset[str], tuple[tuple[str, ast.AST], ...]]
_CompScope = tuple[str, ast.expr, ast.expr]
_ExprScope = _LamScope | _CompScope


def append_ast_children(
    node: ast.AST, stack: list[ast.AST], skip: tuple[type[ast.AST], ...]
) -> None:
    """Push direct child AST nodes onto `stack`, skipping node types in `skip`."""
    for field in node._fields:
        val = getattr(node, field)
        if isinstance(val, ast.AST):
            if not isinstance(val, skip):
                stack.append(val)
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, ast.AST) and not isinstance(item, skip):
                    stack.append(item)


def mutating_call_target(node: ast.AST) -> str | None:
    """Return receiver variable name for an in-place mutating method call."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in MUTATING_METHODS
        and isinstance(node.func.value, ast.Name)
    ):
        return node.func.value.id
    return None


def stmt_nodes_scoped(
    node: ast.AST, target_type: type[ast.AST] | None = None
) -> Iterator[tuple[ast.AST, frozenset[str], tuple[_ExprScope, ...]]]:
    """Yield `(node, shadowed_names, expr_scopes)` within `node`."""
    skip = _SKIP_STMT_CALL if target_type is not None else _SKIP_STMT_EXPR
    stack: list[tuple[ast.AST, frozenset[str], tuple[_ExprScope, ...]]] = [
        (node, frozenset(), ())
    ]
    while stack:
        current, shadows, expr_scopes = stack.pop()
        if target_type is None or isinstance(current, target_type):
            yield current, shadows, expr_scopes
        if isinstance(current, AST_LEAF_NODES):
            continue
        if isinstance(current, ast.Lambda):
            for d in (*current.args.defaults, *current.args.kw_defaults):
                if d is not None:
                    stack.append((d, shadows, expr_scopes))
            params = frozenset(arg_names(current.args))
            lam: _LamScope = ("lam", params, tuple(param_default_pairs(current.args)))
            stack.append((current.body, shadows | params, (*expr_scopes, lam)))
            continue
        if isinstance(
            current, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
        ):
            comp_shadows, comp_scopes = set(shadows), list(expr_scopes)
            for gen in current.generators:
                stack.append((gen.iter, frozenset(comp_shadows), tuple(comp_scopes)))
                comp_shadows.update(target_names(gen.target))
                comp_scopes.append(("comp", gen.target, gen.iter))
                for cond in gen.ifs:
                    stack.append((cond, frozenset(comp_shadows), tuple(comp_scopes)))
            b_sh, b_sc = frozenset(comp_shadows), tuple(comp_scopes)
            elts = (
                (current.key, current.value)
                if isinstance(current, ast.DictComp)
                else (current.elt,)
            )
            for elt in elts:
                if not isinstance(elt, skip):
                    stack.append((elt, b_sh, b_sc))
            continue
        for field in current._fields:
            val = getattr(current, field)
            if isinstance(val, ast.AST):
                if not isinstance(val, skip):
                    stack.append((val, shadows, expr_scopes))
            elif isinstance(val, list):
                for item in val:
                    if isinstance(item, ast.AST) and not isinstance(item, skip):
                        stack.append((item, shadows, expr_scopes))


def stmt_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Yield AST nodes owned directly by `node`, stopping at nested definitions."""
    return (child for child, _, _ in stmt_nodes_scoped(node))


def invalidate_sql_target(target: ast.AST, env: SqlEnv) -> None:
    """Drop stale SQL bindings for variables written by `target`."""
    drop_names(env, target_names(target))


def collect_fresh_shadows(tree: ast.Module, names: Collection[str]) -> frozenset[str]:
    """Return tracked fresh constructor/module names bound or shadowed in `tree`."""
    watched = frozenset(names)
    shadows: set[str] = set()
    named_nodes = (
        ast.FunctionDef,
        ast.AsyncFunctionDef,
        ast.ClassDef,
        ast.ExceptHandler,
        ast.MatchAs,
        ast.MatchStar,
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                if local in watched and not (
                    alias.name == "types" and alias.asname is None
                ):
                    shadows.add(local)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                if alias.name == "*":
                    if mod != "alembic.op":
                        shadows.update(watched)
                else:
                    local = alias.asname or alias.name
                    if local in watched and not (
                        mod == "types"
                        and alias.name == "SimpleNamespace"
                        and alias.asname is None
                    ):
                        shadows.add(local)
        elif isinstance(node, named_nodes) and node.name is not None:
            if node.name in watched:
                shadows.add(node.name)
        elif isinstance(node, ast.arg) and node.arg in watched:
            shadows.add(node.arg)
        elif (
            isinstance(node, ast.Name)
            and isinstance(node.ctx, ast.Store)
            and node.id in watched
        ):
            shadows.add(node.id)
        elif isinstance(node, ast.MatchMapping) and node.rest in watched:
            shadows.add(node.rest)
    return frozenset(shadows)
