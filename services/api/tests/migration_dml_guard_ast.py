"""Shared AST traversal, introspection, and container-mutation helpers for DML guard."""

from __future__ import annotations

import ast
from collections.abc import Callable, Collection, Iterable, Iterator

from migration_dml_guard_sql import (
    SqlEnv,
    arg_names,
    drop_names,
    param_default_pairs,
    subscript_root_name,
    target_names,
)

_AST_OP_NODES = (ast.expr_context, ast.operator, ast.unaryop, ast.cmpop, ast.boolop)
AST_LEAF_NODES = (ast.Name, ast.Constant, *_AST_OP_NODES)
_SKIP_STMT_EXPR = (ast.stmt, ast.FunctionDef, ast.AsyncFunctionDef, *_AST_OP_NODES)
_SKIP_STMT_CALL = (ast.stmt, ast.FunctionDef, ast.AsyncFunctionDef, *AST_LEAF_NODES)
COMP_CONTAINER_NODES = (
    ast.If,
    ast.Try,
    ast.TryStar,
    ast.While,
    ast.Match,
    ast.ExceptHandler,
    ast.match_case,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
)

MUTATING_METHODS = frozenset(
    {
        "append",
        "extend",
        "insert",
        "pop",
        "popitem",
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
SAFE_FRESH_NAMES = frozenset(
    {
        "print",
        "len",
        "str",
        "int",
        "float",
        "bool",
        "bytes",
        "frozenset",
        "repr",
        "id",
        "hash",
        "ord",
        "chr",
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
            and isinstance(node.ctx, (ast.Store, ast.Del))
            and node.id in watched
        ):
            shadows.add(node.id)
        elif isinstance(node, ast.Attribute) and isinstance(
            node.ctx, (ast.Store, ast.Del)
        ):
            if node.attr == "SimpleNamespace":
                shadows.update(k for k in ("types", "SimpleNamespace") if k in watched)
            elif (
                isinstance(node.value, ast.Name)
                and node.value.id == "types"
                and "types" in watched
            ):
                shadows.add("types")
        elif isinstance(node, ast.Subscript) and isinstance(
            node.ctx, (ast.Store, ast.Del)
        ):
            val = node.value
            is_types_dict = (
                isinstance(val, ast.Attribute)
                and isinstance(val.value, ast.Name)
                and (
                    (val.value.id == "types" and val.attr == "__dict__")
                    or (val.value.id == "sys" and val.attr == "modules")
                )
            ) or (
                isinstance(val, ast.Call)
                and isinstance(val.func, ast.Name)
                and val.func.id == "vars"
                and val.args
                and isinstance(val.args[0], ast.Name)
                and val.args[0].id == "types"
            )
            if is_types_dict:
                shadows.update(k for k in ("types", "SimpleNamespace") if k in watched)
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id == "setattr" and len(node.args) >= 2:
                tgt_arg, attr_arg = node.args[0], node.args[1]
                if (isinstance(tgt_arg, ast.Name) and tgt_arg.id == "types") or (
                    isinstance(attr_arg, ast.Constant)
                    and attr_arg.value == "SimpleNamespace"
                ):
                    shadows.update(
                        k for k in ("types", "SimpleNamespace") if k in watched
                    )
            elif (
                isinstance(fn, ast.Attribute)
                and fn.attr in MUTATING_METHODS | {"__setitem__", "__delitem__"}
                and (
                    (
                        isinstance(fn.value, ast.Attribute)
                        and isinstance(fn.value.value, ast.Name)
                        and (
                            (
                                fn.value.value.id == "types"
                                and fn.value.attr == "__dict__"
                            )
                            or (
                                fn.value.value.id == "sys"
                                and fn.value.attr == "modules"
                            )
                        )
                    )
                    or (
                        isinstance(fn.value, ast.Call)
                        and isinstance(fn.value.func, ast.Name)
                        and fn.value.func.id == "vars"
                        and fn.value.args
                        and isinstance(fn.value.args[0], ast.Name)
                        and fn.value.args[0].id == "types"
                    )
                )
            ):
                shadows.update(k for k in ("types", "SimpleNamespace") if k in watched)
        elif isinstance(node, ast.MatchMapping) and node.rest in watched:
            shadows.add(node.rest)
    return frozenset(shadows)


def iter_write_leaf_targets(targets: Iterable[ast.expr]) -> Iterator[ast.expr]:
    """Yield leaf write targets, unwrapping nested tuple, list, or starred unpacking."""
    stack = list(reversed(list(targets)))
    while stack:
        tgt = stack.pop()
        if isinstance(tgt, (ast.Tuple, ast.List)):
            stack.extend(reversed(tgt.elts))
        elif isinstance(tgt, ast.Starred):
            stack.append(tgt.value)
        else:
            yield tgt


def call_effect_targets(call: ast.Call, idx: int, p_name: str) -> list[ast.expr]:
    """Return call argument expressions bound to recorded parameter `(idx, p_name)`."""
    if idx == -2:
        return [kw.value for kw in call.keywords]
    if idx == -3:
        return list(call.args)
    targets = [kw.value for kw in call.keywords if kw.arg == p_name or kw.arg is None]
    if 0 <= idx < len(call.args):
        targets.append(call.args[idx])
    elif not targets:
        targets.extend(call.args)
    return targets


def param_effect_slot(
    fn_args: ast.arguments, name: str, pos_by_name: dict[str, int]
) -> int:
    """Return encoded slot index (`-2` kwarg, `-3` vararg, or positional/kw slot)."""
    if fn_args.kwarg is not None and name == fn_args.kwarg.arg:
        return -2
    if fn_args.vararg is not None and name == fn_args.vararg.arg:
        return -3
    return pos_by_name.get(name, -1)


def call_eval_order_key(
    item: tuple[ast.AST, object, object],
) -> tuple[int, int, int, int]:
    """Sort key ordering nested calls in Python left-to-right evaluation order."""
    node = item[0]
    lineno = int(getattr(node, "lineno", 0) or 0)
    end_lineno = int(getattr(node, "end_lineno", None) or lineno)
    col = int(getattr(node, "col_offset", 0) or 0)
    end_col = int(getattr(node, "end_col_offset", 0) or 0)
    return (end_lineno, end_col, -lineno, -col)


def stmt_discard_attr_call(stmt: ast.stmt) -> ast.Call | None:
    """Return top-level discarded non-mutating attribute call of `Expr`, else None."""
    if (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Attribute)
        and stmt.value.func.attr not in MUTATING_METHODS
    ):
        return stmt.value
    return None


def escaped_load_roots(
    expr: ast.AST,
    discard_call: ast.Call | None = None,
    dict_target_fn: Callable[[ast.AST], ast.expr | None] | None = None,
) -> Iterable[str]:
    """Yield variable names loaded as values/args (skipping discarded attr calls)."""
    stack: list[ast.AST] = [expr]
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.Name) and isinstance(cur.ctx, ast.Load):
            yield cur.id
        elif isinstance(cur, ast.Call):
            if not isinstance(cur.func, ast.Attribute):
                stack.append(cur.func)
            elif (
                dict_target_fn is not None
                and (dict_tgt := dict_target_fn(cur.func.value)) is not None
            ):
                stack.append(dict_tgt)
            elif cur is not discard_call or cur.func.attr in MUTATING_METHODS:
                stack.append(cur.func.value)
            stack.extend(cur.args)
            stack.extend(kw.value for kw in cur.keywords)
        else:
            stack.extend(ast.iter_child_nodes(cur))


def assign_src_root(node: ast.AST) -> str | None:
    """Return variable or subscript root of an assignment RHS when trackable."""
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        if isinstance(node.value, ast.Name):
            return node.value.id
        if isinstance(node.value, ast.Subscript):
            return subscript_root_name(node.value)
    return None


def stmt_named_exprs(stmt: ast.stmt) -> Iterator[tuple[ast.NamedExpr, bool]]:
    """Yield `(named_expr, unconditional)` pairs directly owned by `stmt`."""
    stack: list[tuple[ast.AST, bool]] = []
    for field in stmt._fields:
        val = getattr(stmt, field)
        if isinstance(val, ast.AST) and not isinstance(val, _SKIP_STMT_EXPR):
            stack.append((val, True))
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, ast.AST) and not isinstance(item, _SKIP_STMT_EXPR):
                    stack.append((item, True))
    while stack:
        cur, uncond = stack.pop()
        if isinstance(cur, ast.NamedExpr):
            yield cur, uncond
            if not isinstance(cur.value, _SKIP_STMT_EXPR):
                stack.append((cur.value, uncond))
            continue
        if isinstance(cur, ast.Lambda):
            for d in (*cur.args.defaults, *cur.args.kw_defaults):
                if d is not None and not isinstance(d, _SKIP_STMT_EXPR):
                    stack.append((d, uncond))
            continue
        if isinstance(cur, ast.BoolOp) and cur.values:
            stack.append((cur.values[0], uncond))
            for val in cur.values[1:]:
                stack.append((val, False))
            continue
        if isinstance(cur, ast.IfExp):
            stack.extend(((cur.test, uncond), (cur.body, False), (cur.orelse, False)))
            continue
        if isinstance(cur, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            if cur.generators:
                stack.append((cur.generators[0].iter, uncond))
                for gen in cur.generators[1:]:
                    stack.append((gen.iter, False))
                for gen in cur.generators:
                    for cond in gen.ifs:
                        stack.append((cond, False))
            for elt in (
                (cur.key, cur.value) if isinstance(cur, ast.DictComp) else (cur.elt,)
            ):
                stack.append((elt, False))
            continue
        for field in cur._fields:
            val = getattr(cur, field)
            if isinstance(val, ast.AST) and not isinstance(val, _SKIP_STMT_EXPR):
                stack.append((val, uncond))
            elif isinstance(val, list):
                for item in val:
                    if isinstance(item, ast.AST) and not isinstance(
                        item, _SKIP_STMT_EXPR
                    ):
                        stack.append((item, uncond))


def def_scope_ref_names(
    stmt: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
) -> Iterator[str]:
    """Yield variable names loaded or declared `global`/`nonlocal` inside `stmt`."""
    for node in ast.walk(stmt):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            yield node.id
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            yield from node.names


def unpack_assign_targets(target: ast.AST) -> Iterator[ast.AST]:
    """Yield leaf write targets across tuple, list, dict values, and starred nodes."""
    stack: list[ast.AST] = [target]
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.Tuple | ast.List):
            stack.extend(cur.elts)
        elif isinstance(cur, ast.Dict):
            stack.extend(cur.values)
        elif isinstance(cur, ast.Starred):
            stack.append(cur.value)
        else:
            yield cur


def call_param_binds(
    call: ast.Call, fn_args: ast.arguments
) -> list[tuple[ast.expr, list[ast.expr]]]:
    """Map actual call arguments onto formal parameter `Name` targets."""
    pos_names = [a.arg for a in (*fn_args.posonlyargs, *fn_args.args)]
    kw_names = pos_names[len(fn_args.posonlyargs) :] + [
        a.arg for a in fn_args.kwonlyargs
    ]
    all_names = [*pos_names, *(a.arg for a in fn_args.kwonlyargs)]
    binds: list[tuple[ast.expr, list[ast.expr]]] = []
    for idx, arg in enumerate(call.args):
        if isinstance(arg, ast.Starred):
            tgts: list[ast.expr] = [ast.Name(id=n) for n in all_names[idx:]]
            if fn_args.vararg is not None:
                tgts.append(ast.Name(id=fn_args.vararg.arg))
            if tgts:
                binds.append((arg.value, tgts))
        elif idx < len(pos_names):
            binds.append((arg, [ast.Name(id=pos_names[idx])]))
        elif fn_args.vararg is not None:
            binds.append((arg, [ast.Name(id=fn_args.vararg.arg)]))
    for kw in call.keywords:
        if kw.arg is None:
            tgts = [ast.Name(id=n) for n in kw_names]
            if fn_args.kwarg is not None:
                tgts.append(ast.Name(id=fn_args.kwarg.arg))
            if tgts:
                binds.append((kw.value, tgts))
        elif kw.arg in kw_names:
            binds.append((kw.value, [ast.Name(id=kw.arg)]))
        elif fn_args.kwarg is not None:
            binds.append((kw.value, [ast.Name(id=fn_args.kwarg.arg)]))
    return binds


def escaped_names_in(tree: ast.Module) -> set[str]:
    """Return bare variable names passed into calls or stored in container literals."""
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            out.update(e.id for e in node.elts if isinstance(e, ast.Name))
        elif isinstance(node, ast.Dict):
            out.update(v.id for v in node.values if isinstance(v, ast.Name))
        elif isinstance(node, ast.Call):
            vals = [*node.args, *(kw.value for kw in node.keywords)]
            out.update(v.id for v in vals if isinstance(v, ast.Name))
    return out
