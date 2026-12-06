"""Fresh-namespace and `types`/`sys` shadow detectors for DML guard."""

from __future__ import annotations

import ast
from collections.abc import Callable, Collection

import migration_dml_guard_ast as _ast
import migration_dml_guard_sql as _sql
from migration_dml_guard_patch import UNSAFE_MODULE_DICT_KEYS, arg_exposes_dict


def is_types_or_sys_dict(expr: ast.AST, dict_aliases: Collection[str] = ()) -> bool:
    """True when `expr` references `types.__dict__`, `vars(types)`, or `sys.modules`."""
    while isinstance(expr, ast.NamedExpr):
        expr = expr.value
    if isinstance(expr, ast.Name) and expr.id in dict_aliases:
        return True
    if (
        isinstance(expr, ast.Call)
        and (
            (isinstance(expr.func, ast.Name) and expr.func.id == "getattr")
            or (isinstance(expr.func, ast.Attribute) and expr.func.attr == "getattr")
        )
        and len(expr.args) >= 2
        and isinstance(expr.args[0], ast.Name)
        and expr.args[0].id in {"types", "sys"}
        and not (
            isinstance(expr.args[1], ast.Constant)
            and expr.args[1].value not in {"__dict__", "modules"}
        )
    ):
        return True
    resolved = _ast.resolve_getattr_expr(expr) or expr
    return (
        isinstance(resolved, ast.Attribute)
        and isinstance(resolved.value, ast.Name)
        and (
            (resolved.value.id == "types" and resolved.attr == "__dict__")
            or (resolved.value.id == "sys" and resolved.attr == "modules")
        )
    ) or (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "vars"
        and bool(expr.args)
        and isinstance(expr.args[0], ast.Name)
        and expr.args[0].id in {"types", "sys"}
    )


def collect_fresh_shadows(
    tree: ast.Module,
    names: Collection[str],
    *,
    has_builtins: bool = True,
    builtin_shadow_fn: Callable[[ast.AST, Collection[str]], frozenset[str]]
    | None = None,
) -> frozenset[str]:
    """Return tracked fresh constructor/module names bound or shadowed in `tree`."""
    watched = frozenset(names)
    shadows: set[str] = set()
    saw_builtin = False
    dict_aliases: set[str] = set()
    named_nodes = (
        ast.FunctionDef,
        ast.AsyncFunctionDef,
        ast.ClassDef,
        ast.ExceptHandler,
        ast.MatchAs,
        ast.MatchStar,
    )
    nodes = list(ast.walk(tree))
    changed = True
    while changed:
        changed = False
        for node in nodes:
            if (
                isinstance(node, (ast.Assign, ast.AnnAssign))
                and node.value is not None
                and is_types_or_sys_dict(node.value, dict_aliases)
            ):
                tgts = node.targets if isinstance(node, ast.Assign) else [node.target]
                for tgt in tgts:
                    added = _sql.target_names(tgt) - dict_aliases
                    if added:
                        dict_aliases.update(added)
                        changed = True
            elif (
                isinstance(node, ast.NamedExpr)
                and is_types_or_sys_dict(node.value, dict_aliases)
                and node.target.id not in dict_aliases
            ):
                dict_aliases.add(node.target.id)
                changed = True
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "builtins":
                    saw_builtin = True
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
        elif isinstance(node, ast.Name):
            if node.id in {"builtins", "__builtins__", "setattr"}:
                saw_builtin = True
            if isinstance(node.ctx, (ast.Store, ast.Del)) and node.id in watched:
                shadows.add(node.id)
        elif isinstance(node, ast.Attribute):
            if node.attr in {"setattr", "__setattr__"}:
                saw_builtin = True
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                if node.attr == "SimpleNamespace":
                    shadows.update(
                        k for k in ("types", "SimpleNamespace") if k in watched
                    )
                elif (
                    isinstance(node.value, ast.Name)
                    and node.value.id == "types"
                    and "types" in watched
                ):
                    shadows.add("types")
        elif isinstance(node, ast.Subscript) and isinstance(
            node.ctx, (ast.Store, ast.Del)
        ):
            if is_types_or_sys_dict(node.value, dict_aliases):
                shadows.update(k for k in ("types", "SimpleNamespace") if k in watched)
        elif isinstance(node, ast.AugAssign) and is_types_or_sys_dict(
            node.target, dict_aliases
        ):
            shadows.update(k for k in ("types", "SimpleNamespace") if k in watched)
        elif isinstance(node, ast.Call):
            fn = node.func
            resolved_fn = _ast.resolve_getattr_expr(fn) or fn
            unsafe_keys = frozenset(dict_aliases) | UNSAFE_MODULE_DICT_KEYS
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
                isinstance(resolved_fn, ast.Attribute)
                and (
                    (
                        resolved_fn.attr in _ast.MUTATING_METHODS
                        and is_types_or_sys_dict(resolved_fn.value, dict_aliases)
                    )
                    or (
                        resolved_fn.attr in (_ast.MUTATING_METHODS | {"setitem"})
                        and any(
                            is_types_or_sys_dict(arg, dict_aliases)
                            or (isinstance(arg, ast.Name) and arg.id == "types")
                            for arg in (*node.args, *(kw.value for kw in node.keywords))
                        )
                    )
                )
            ) or (
                not (isinstance(fn, ast.Name) and fn.id in {"len", "bool"})
                and any(
                    arg_exposes_dict(
                        arg,
                        lambda e: is_types_or_sys_dict(e, dict_aliases),
                        unsafe_keys,
                    )
                    for arg in (*node.args, *(kw.value for kw in node.keywords))
                )
            ):
                shadows.update(k for k in ("types", "SimpleNamespace") if k in watched)
        elif isinstance(node, ast.MatchMapping) and node.rest in watched:
            shadows.add(node.rest)
    if has_builtins and saw_builtin and builtin_shadow_fn is not None:
        shadows.update(builtin_shadow_fn(tree, watched))
    return frozenset(shadows)
