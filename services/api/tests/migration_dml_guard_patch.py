"""Dynamic namespace, builtin shadow, and SA monkeypatch detectors for DML guard."""

from __future__ import annotations

import ast
from collections.abc import Collection

import migration_dml_guard_ast as _ast
import migration_dml_guard_sa as _sa
import migration_dml_guard_sql as _sql
from migration_dml_guard_ast import (
    ISOLATED_CTOR_NAMES as ISOLATED_CTOR_NAMES,
)
from migration_dml_guard_ast import (
    invalidate_fresh_loads as invalidate_fresh_loads,
)
from migration_dml_guard_ast import (
    is_isolated_fresh_call as is_isolated_fresh_call,
)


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
                and bool(val.args)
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
                and fn.attr in _ast.MUTATING_METHODS | {"__setitem__", "__delitem__"}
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
                        and bool(fn.value.args)
                        and isinstance(fn.value.args[0], ast.Name)
                        and fn.value.args[0].id == "types"
                    )
                )
            ):
                shadows.update(k for k in ("types", "SimpleNamespace") if k in watched)
        elif isinstance(node, ast.MatchMapping) and node.rest in watched:
            shadows.add(node.rest)
    shadows.update(builtin_namespace_shadows(tree, watched))
    return frozenset(shadows)


def builtin_namespace_shadows(
    tree: ast.AST, names: Collection[str] = _ast.INTROSPECT_CALLS
) -> frozenset[str]:
    """Return `names` mutated via `builtins`/`__builtins__` attributes or dicts."""
    watched = frozenset(names)
    ns_roots: set[str] = {"builtins", "__builtins__"}
    dict_roots: set[str] = {"__builtins__"}
    setattr_aliases: set[str] = {"setattr"}
    unbound_setattr: set[str] = set()
    alias_pairs: list[tuple[str, ast.expr]] = []
    nodes = list(ast.walk(tree))
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "builtins":
                    ns_roots.add(alias.asname or "builtins")
        elif isinstance(node, ast.ImportFrom) and node.module == "builtins":
            for alias in node.names:
                if alias.name == "setattr":
                    setattr_aliases.add(alias.asname or "setattr")
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            tgts = node.targets if isinstance(node, ast.Assign) else [node.target]
            for tgt in tgts:
                for tname in _sql.target_names(tgt):
                    alias_pairs.append((tname, node.value))
        elif isinstance(node, ast.NamedExpr):
            alias_pairs.append((node.target.id, node.value))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            alias_pairs.extend(_sql.param_default_pairs(node.args))
    changed = True
    while changed and alias_pairs:
        changed = False
        for tname, val in alias_pairs:
            if (
                isinstance(val, ast.Name)
                and val.id in ns_roots
                and tname not in ns_roots
            ):
                ns_roots.add(tname)
                changed = True
            if (
                _ast.is_builtin_dict_expr(val, ns_roots, dict_roots)
                and tname not in dict_roots
            ):
                dict_roots.add(tname)
                changed = True
            resolved = _ast.resolve_getattr_expr(val) or val
            if (
                isinstance(val, ast.Name)
                and val.id in setattr_aliases
                or isinstance(resolved, ast.Attribute)
                and resolved.attr == "setattr"
                and isinstance(resolved.value, ast.Name)
                and resolved.value.id in ns_roots
                or isinstance(val, ast.Subscript)
                and isinstance(val.slice, ast.Constant)
                and val.slice.value == "setattr"
                and _ast.is_builtin_dict_expr(val.value, ns_roots, dict_roots)
            ) and tname not in setattr_aliases:
                setattr_aliases.add(tname)
                changed = True
            elif (
                isinstance(val, ast.Name)
                and val.id in unbound_setattr
                or isinstance(resolved, ast.Attribute)
                and resolved.attr == "__setattr__"
                and isinstance(resolved.value, ast.Name)
                and resolved.value.id == "object"
            ) and tname not in unbound_setattr:
                unbound_setattr.add(tname)
                changed = True
    out: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Attribute) and isinstance(
            node.ctx, (ast.Store, ast.Del)
        ):
            if (
                isinstance(node.value, ast.Name)
                and node.value.id in ns_roots
                and node.attr in watched
            ):
                out.add(node.attr)
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, (ast.Store, ast.Del))
            and _ast.is_builtin_dict_expr(node.value, ns_roots, dict_roots)
        ):
            sl = node.slice
            if isinstance(sl, ast.Constant) and isinstance(sl.value, str):
                if sl.value in watched:
                    out.add(sl.value)
            else:
                return watched
        elif (
            isinstance(node, ast.AugAssign)
            and isinstance(node.op, ast.BitOr)
            and _ast.is_builtin_dict_expr(node.target, ns_roots, dict_roots)
        ):
            if isinstance(node.value, ast.Dict) and all(
                isinstance(k, ast.Constant) and isinstance(k.value, str)
                for k in node.value.keys
            ):
                out.update(
                    k.value
                    for k in node.value.keys
                    if isinstance(k, ast.Constant)
                    and isinstance(k.value, str)
                    and k.value in watched
                )
            else:
                return watched
        elif isinstance(node, ast.Call):
            fn = node.func
            is_setattr = (
                (
                    isinstance(fn, ast.Name)
                    and fn.id in setattr_aliases | unbound_setattr
                )
                or (
                    isinstance(fn, ast.Attribute)
                    and fn.attr == "setattr"
                    and isinstance(fn.value, ast.Name)
                    and fn.value.id in ns_roots
                )
                or (
                    isinstance(fn, ast.Attribute)
                    and fn.attr == "__setattr__"
                    and isinstance(fn.value, ast.Name)
                    and fn.value.id == "object"
                )
            )
            if (
                is_setattr
                and len(node.args) >= 2
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id in ns_roots
            ) or (
                isinstance(fn, ast.Attribute)
                and fn.attr == "__setattr__"
                and node.args
                and isinstance(fn.value, ast.Name)
                and fn.value.id in ns_roots
            ):
                attr_arg = (
                    node.args[0]
                    if (
                        isinstance(fn, ast.Attribute)
                        and fn.attr == "__setattr__"
                        and isinstance(fn.value, ast.Name)
                        and fn.value.id in ns_roots
                    )
                    else node.args[1]
                )
                if isinstance(attr_arg, ast.Constant) and isinstance(
                    attr_arg.value, str
                ):
                    if attr_arg.value in watched:
                        out.add(attr_arg.value)
                else:
                    return watched
            elif (
                isinstance(fn, ast.Attribute)
                and fn.attr
                in {
                    "update",
                    "setdefault",
                    "__setitem__",
                    "__delitem__",
                    "pop",
                    "popitem",
                    "clear",
                }
                and _ast.is_builtin_dict_expr(fn.value, ns_roots, dict_roots)
            ):
                if (
                    fn.attr == "update"
                    and len(node.args) <= 1
                    and (
                        not node.args
                        or (
                            isinstance(node.args[0], ast.Dict)
                            and all(
                                isinstance(k, ast.Constant) and isinstance(k.value, str)
                                for k in node.args[0].keys
                            )
                        )
                    )
                ):
                    out.update(
                        kw.arg
                        for kw in node.keywords
                        if kw.arg is not None and kw.arg in watched
                    )
                    if node.args and isinstance(node.args[0], ast.Dict):
                        out.update(
                            k.value
                            for k in node.args[0].keys
                            if isinstance(k, ast.Constant)
                            and isinstance(k.value, str)
                            and k.value in watched
                        )
                elif (
                    fn.attr in {"setdefault", "__setitem__", "__delitem__", "pop"}
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    if node.args[0].value in watched:
                        out.add(node.args[0].value)
                else:
                    return watched
    return frozenset(out)


def _is_module_namespace_dict(
    node: ast.AST,
    ns_roots: Collection[str] = (),
    sys_roots: Collection[str] = ("sys",),
    sys_mod_roots: Collection[str] = (),
) -> bool:
    """True when `node` names `sys.modules[...]`, `globals()`, `vars()`, or alias."""
    return (
        _sa.is_sys_modules_access(node, sys_roots, sys_mod_roots)
        or (isinstance(node, ast.Name) and node.id in ns_roots)
        or (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id in ns_roots
        )
        or (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"globals", "vars", "locals"}
            and not node.args
            and not node.keywords
        )
    )


def dynamic_namespace_roots(
    tree: ast.AST,
    sys_roots: Collection[str] | None = None,
    sys_mod_roots: Collection[str] | None = None,
) -> frozenset[str]:
    """Return names bound directly or transitively to globals/vars/sys.modules."""
    if sys_roots is None or sys_mod_roots is None:
        sys_roots, sys_mod_roots = _sa.sys_module_aliases(tree)
    binds: list[tuple[ast.expr, list[ast.expr]]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            tgts = node.targets if isinstance(node, ast.Assign) else [node.target]
            if _is_module_namespace_dict(
                node.value, (), sys_roots, sys_mod_roots
            ) or isinstance(node.value, ast.Name):
                binds.append((node.value, tgts))
        elif isinstance(node, ast.NamedExpr) and (
            _is_module_namespace_dict(node.value, (), sys_roots, sys_mod_roots)
            or isinstance(node.value, ast.Name)
        ):
            binds.append((node.value, [node.target]))
    ns_roots: set[str] = set()
    changed = bool(binds)
    while changed:
        changed = False
        for val, tgts in binds:
            if _is_module_namespace_dict(val, ns_roots, sys_roots, sys_mod_roots):
                changed |= _ast.add_target_names(tgts, ns_roots)
    return frozenset(ns_roots)


def _has_dynamic_code_call(tree: ast.AST) -> bool:
    """True when code calls `exec`/`eval` directly, via builtins, or via aliases."""
    builtin_roots: set[str] = set(_sa.BUILTIN_EXEC_ROOTS) | {"builtins"}
    dyn_names: set[str] = {"exec", "eval"}
    binds: list[tuple[ast.expr, list[ast.expr]]] = []
    calls: list[ast.Call] = []
    fn_args_by_name: dict[str, list[ast.arguments]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_args_by_name.setdefault(node.name, []).append(node.args)
            for p_name, d_expr in _sql.param_default_pairs(node.args):
                binds.append((d_expr, [ast.Name(id=p_name)]))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "builtins":
                    builtin_roots.add(alias.asname or "builtins")
        elif isinstance(node, ast.ImportFrom) and node.module == "builtins":
            for alias in node.names:
                if alias.name in {"exec", "eval"}:
                    dyn_names.add(alias.asname or alias.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            tgts = node.targets if isinstance(node, ast.Assign) else [node.target]
            binds.append((node.value, tgts))
        elif isinstance(node, ast.NamedExpr):
            binds.append((node.value, [node.target]))
        elif isinstance(node, ast.Call):
            calls.append(node)
    for call in calls:
        if isinstance(call.func, ast.Name) and (
            defs := fn_args_by_name.get(call.func.id)
        ):
            for fn_args in defs:
                binds.extend(_ast.call_param_binds(call, fn_args))

    def is_dyn_expr(expr: ast.AST) -> bool:
        """True when `expr` resolves to `exec` or `eval`."""
        if isinstance(expr, ast.Name):
            return expr.id in dyn_names
        if isinstance(expr, ast.Subscript):
            sl = expr.slice
            return (
                isinstance(sl, ast.Constant)
                and sl.value in {"exec", "eval"}
                and (
                    _ast.is_builtin_dict_expr(
                        expr.value, builtin_roots, _sa.BUILTIN_EXEC_ROOTS
                    )
                    or (
                        isinstance(expr.value, ast.Name)
                        and expr.value.id in builtin_roots
                    )
                )
            )
        attr_expr = (
            expr if isinstance(expr, ast.Attribute) else _ast.resolve_getattr_expr(expr)
        )
        return (
            attr_expr is not None
            and attr_expr.attr in {"exec", "eval"}
            and isinstance(attr_expr.value, ast.Name)
            and attr_expr.value.id in builtin_roots
        )

    changed = bool(binds)
    while changed:
        changed = False
        for val, tgts in binds:
            if isinstance(val, ast.Name) and val.id in builtin_roots:
                changed |= _ast.add_target_names(tgts, builtin_roots)
            elif is_dyn_expr(val):
                changed |= _ast.add_target_names(tgts, dyn_names)
    return any(is_dyn_expr(call.func) for call in calls)


def has_dynamic_namespace_write(
    tree: ast.AST, ns_roots: Collection[str] | None = None
) -> bool:
    """True on globals/namespace dict writes, aliases, `exec`, or `eval`."""
    if _has_dynamic_code_call(tree):
        return True
    sys_roots, sys_mod_roots = _sa.sys_module_aliases(tree)
    roots = (
        dynamic_namespace_roots(tree, sys_roots, sys_mod_roots)
        if ns_roots is None
        else ns_roots
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            if (
                isinstance(fn, ast.Name)
                and fn.id == "setattr"
                and node.args
                and _is_module_namespace_dict(
                    node.args[0], roots, sys_roots, sys_mod_roots
                )
            ):
                return True
            if (
                isinstance(fn, ast.Attribute)
                and fn.attr in _sa.DICT_MUTATING_METHODS
                and _is_module_namespace_dict(fn.value, roots, sys_roots, sys_mod_roots)
            ):
                return True
            continue
        if (
            isinstance(node, ast.AugAssign)
            and isinstance(node.op, ast.BitOr)
            and _is_module_namespace_dict(node.target, roots, sys_roots, sys_mod_roots)
        ):
            return True
        for tgt in _sa.write_targets_of(node):
            for sub in ast.walk(tgt):
                if isinstance(sub, ast.Subscript) and _is_module_namespace_dict(
                    sub.value, roots, sys_roots, sys_mod_roots
                ):
                    return True
    return False


def _is_unknown_dict_expr(
    node: ast.AST, unknown_dict_roots: set[str] | frozenset[str] = frozenset()
) -> bool:
    """True when `node` accesses an un-typed `__dict__`/`__globals__` or alias."""
    return (
        (isinstance(node, ast.Attribute) and node.attr in {"__dict__", "__globals__"})
        or (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "vars"
        )
        or (isinstance(node, ast.Name) and node.id in unknown_dict_roots)
    )


_MUTATOR_ATTRS = frozenset({"setattr", "__setattr__"}) | _sa.DICT_MUTATING_METHODS
_MODTYPE_ROOTS = frozenset({"object", "ModuleType"})


def _is_sa_or_tracked_dict(
    node: ast.AST,
    sa_roots: set[str],
    sa_dict_roots: set[str],
    sa_text_roots: set[str] | frozenset[str] = frozenset(),
    sys_roots: Collection[str] = ("sys",),
    sys_mod_roots: Collection[str] = (),
) -> bool:
    """True when `node` is an SA dict expression or tracked alias to one."""
    return _sa.sa_dict_expr(
        node, sa_roots, sa_text_roots, sys_roots, sys_mod_roots
    ) or (isinstance(node, ast.Name) and node.id in sa_dict_roots)


def _sa_arg_root(
    expr: ast.AST,
    sa_roots: set[str],
    sa_text_roots: set[str] | frozenset[str],
    sys_roots: Collection[str] = ("sys",),
    sys_mod_roots: Collection[str] = (),
) -> str | None:
    """Return SA module/`text` root name if `expr` references a tracked SA object."""
    if _sa.is_sys_modules_access(
        expr, sys_roots, sys_mod_roots
    ) or _sa.is_import_module_sa_call(expr):
        return "sqlalchemy"
    if isinstance(expr, ast.Name) and (expr.id in sa_roots or expr.id in sa_text_roots):
        return expr.id
    if isinstance(expr, ast.Attribute):
        root = _sql.attr_root_name(expr)
        if root in sa_roots or root in sa_text_roots:
            return root
    return None


def _classify_mutator_expr(
    expr: ast.AST,
    sa_roots: set[str],
    sa_dict_roots: set[str],
    sa_text_roots: set[str],
    unknown_dict_roots: set[str],
    builtin_mod_roots: set[str],
    modtype_roots: set[str],
    setattr_aliases: set[str],
    unbound_dict_mut_aliases: set[str],
    bound_sa_mut_aliases: set[str],
    bound_unknown_mut_aliases: set[str],
    sys_roots: Collection[str] = ("sys",),
    sys_mod_roots: Collection[str] = (),
) -> str | None:
    """Classify `expr` as `setattr`, `unbound_dict`, `bound_sa`, or `bound_unknown`."""
    if isinstance(expr, ast.Name):
        for name_set, kind in (
            (setattr_aliases, "setattr"),
            (unbound_dict_mut_aliases, "unbound_dict"),
            (bound_sa_mut_aliases, "bound_sa"),
            (bound_unknown_mut_aliases, "bound_unknown"),
        ):
            if expr.id in name_set:
                return kind
        return None
    if isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Constant):
        key = expr.slice.value
        val = expr.value
        if key == "setattr" and (
            _ast.is_builtin_dict_expr(val, builtin_mod_roots, _sa.BUILTIN_EXEC_ROOTS)
            or (isinstance(val, ast.Name) and val.id in builtin_mod_roots)
        ):
            return "setattr"
        if key == "__setattr__" and (
            isinstance(val, ast.Attribute)
            and val.attr == "__dict__"
            and isinstance(val.value, ast.Name)
            and val.value.id in _MODTYPE_ROOTS | modtype_roots
        ):
            return "setattr"
        if key in _sa.DICT_MUTATING_METHODS and (
            isinstance(val, ast.Attribute)
            and val.attr == "__dict__"
            and isinstance(val.value, ast.Name)
            and val.value.id == "dict"
        ):
            return "unbound_dict"
    attr_expr = (
        expr if isinstance(expr, ast.Attribute) else _ast.resolve_getattr_expr(expr)
    )
    if attr_expr is None:
        return None
    recv, attr = attr_expr.value, attr_expr.attr
    if (
        attr == "setattr"
        and isinstance(recv, ast.Name)
        and recv.id in builtin_mod_roots
    ):
        return "setattr"
    if attr == "__setattr__":
        if (
            isinstance(recv, ast.Name) and recv.id in _MODTYPE_ROOTS | modtype_roots
        ) or (isinstance(recv, ast.Attribute) and recv.attr == "ModuleType"):
            return "setattr"
        if (
            _sa_arg_root(recv, sa_roots, sa_text_roots, sys_roots, sys_mod_roots)
            is not None
        ):
            return "bound_sa"
        return None
    if attr in _sa.DICT_MUTATING_METHODS:
        if isinstance(recv, ast.Name) and recv.id == "dict":
            return "unbound_dict"
        if _sa.is_sys_modules_access(
            recv, sys_roots, sys_mod_roots
        ) or _is_sa_or_tracked_dict(
            recv, sa_roots, sa_dict_roots, sa_text_roots, sys_roots, sys_mod_roots
        ):
            return "bound_sa"
        if _is_unknown_dict_expr(recv, unknown_dict_roots):
            return "bound_unknown"
    return None


def _record_sa_bind(
    val: ast.expr,
    targets: list[ast.expr],
    sa_roots: set[str],
    alias_binds: list[tuple[ast.expr, list[ast.expr]]],
    dict_binds: list[tuple[ast.expr, list[ast.expr]]],
    mutator_binds: list[tuple[ast.expr, list[ast.expr]]],
    sa_text_roots: set[str] | frozenset[str] = frozenset(),
    sys_roots: Collection[str] = ("sys",),
    sys_mod_roots: Collection[str] = (),
) -> None:
    """Queue candidate SA module/`text`, dict-surface, or mutator-alias bindings."""
    if (
        isinstance(val, ast.Name)
        or (isinstance(val, ast.Attribute) and val.attr in _sa.SA_PATCH_ATTRS)
        or _sa.is_sys_modules_access(val, sys_roots, sys_mod_roots)
        or _sa.is_import_module_sa_call(val)
        or _ast.resolve_getattr_expr(val) is not None
    ):
        alias_binds.append((val, targets))
    if (
        isinstance(val, ast.Name)
        or _sa.sa_dict_expr(val, sa_roots, sa_text_roots, sys_roots, sys_mod_roots)
        or _is_unknown_dict_expr(val)
    ):
        dict_binds.append((val, targets))
    if (
        isinstance(val, (ast.Name, ast.Subscript))
        or (isinstance(val, ast.Attribute) and val.attr in _MUTATOR_ATTRS)
        or _ast.resolve_getattr_expr(val) is not None
    ):
        mutator_binds.append((val, targets))


def is_sa_monkeypatched(tree: ast.Module) -> bool:
    """True when `sqlalchemy` mod/submod/`text`/alias/dict/`sys.modules` is patched."""
    sys_roots, sys_mod_roots = _sa.sys_module_aliases(tree)
    sa_roots, imported_sa_roots = set(_sa.DEFAULT_SA_ROOTS), {"sqlalchemy"}
    sa_text_roots: set[str] = set()
    sa_dict_roots: set[str] = set()
    unknown_dict_roots: set[str] = set()
    builtin_mod_roots: set[str] = set(_sa.BUILTIN_EXEC_ROOTS) | {"builtins"}
    modtype_roots: set[str] = set()
    setattr_aliases: set[str] = {"setattr"}
    unbound_dict_mut_aliases: set[str] = set()
    bound_sa_mut_aliases: set[str] = set()
    bound_unknown_mut_aliases: set[str] = set()
    alias_binds: list[tuple[ast.expr, list[ast.expr]]] = []
    dict_binds: list[tuple[ast.expr, list[ast.expr]]] = []
    mutator_binds: list[tuple[ast.expr, list[ast.expr]]] = []
    fn_args_by_name: dict[str, list[ast.arguments]] = {}
    call_candidates: list[ast.Call] = []
    param_calls: list[ast.Call] = []
    write_targets: list[ast.Attribute | ast.Subscript] = []
    aug_targets: list[ast.expr] = []
    walk_stack: list[ast.AST] = [tree]
    while walk_stack:
        node = walk_stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_args_by_name.setdefault(node.name, []).append(node.args)
            for p_name, d_expr in _sql.param_default_pairs(node.args):
                _record_sa_bind(
                    d_expr,
                    [ast.Name(id=p_name)],
                    sa_roots,
                    alias_binds,
                    dict_binds,
                    mutator_binds,
                    sa_text_roots,
                    sys_roots,
                    sys_mod_roots,
                )
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "builtins":
                        builtin_mod_roots.add(alias.asname or "builtins")
            elif isinstance(node, ast.ImportFrom):
                if node.module == "builtins":
                    for alias in node.names:
                        if alias.name == "setattr":
                            setattr_aliases.add(alias.asname or "setattr")
                elif node.module == "types":
                    for alias in node.names:
                        if alias.name == "ModuleType":
                            modtype_roots.add(alias.asname or "ModuleType")
            for key in _sa.import_aliases(node):
                if key.startswith(_sql.SA_MOD_PREFIX):
                    name = key.split(":", 1)[1]
                    sa_roots.add(name)
                    imported_sa_roots.add(name)
                elif key.startswith(_sql.SA_TEXT_PREFIX):
                    sa_text_roots.add(key.split(":", 1)[1])
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            _record_sa_bind(
                node.value,
                targets,
                sa_roots,
                alias_binds,
                dict_binds,
                mutator_binds,
                sa_text_roots,
                sys_roots,
                sys_mod_roots,
            )
        for tgt in _ast.iter_write_leaf_targets(_sa.write_targets_of(node)):
            if isinstance(tgt, (ast.Attribute, ast.Subscript)):
                base = tgt if isinstance(tgt, ast.Attribute) else tgt.value
                if _sa.is_sys_hook_expr(base, sys_roots):
                    return True
                write_targets.append(tgt)
        if isinstance(node, ast.AugAssign):
            if _sa.is_sys_hook_expr(node.target, sys_roots):
                return True
            if isinstance(node.op, ast.BitOr):
                aug_targets.append(node.target)
        if isinstance(node, ast.NamedExpr):
            _record_sa_bind(
                node.value,
                [node.target],
                sa_roots,
                alias_binds,
                dict_binds,
                mutator_binds,
                sa_text_roots,
                sys_roots,
                sys_mod_roots,
            )
        elif isinstance(node, ast.Call):
            fn = node.func
            if (
                isinstance(fn, ast.Attribute)
                and fn.attr in _ast.MUTATING_METHODS
                and _sa.is_sys_hook_expr(fn.value, sys_roots)
            ):
                return True
            if isinstance(fn, ast.Name) and (node.args or node.keywords):
                param_calls.append(node)
            if isinstance(fn, (ast.Name, ast.Subscript, ast.Call)) or (
                isinstance(fn, ast.Attribute) and fn.attr in _MUTATOR_ATTRS
            ):
                call_candidates.append(node)
        _ast.append_ast_children(node, walk_stack, _ast.AST_LEAF_NODES)
    if not call_candidates and not write_targets and not aug_targets:
        return False
    if builtin_namespace_shadows(tree, ("__import__",)):
        return True
    for call in param_calls:
        if isinstance(call.func, ast.Name) and (
            defs := fn_args_by_name.get(call.func.id)
        ):
            for fn_args in defs:
                for val, p_tgts in _ast.call_param_binds(call, fn_args):
                    _record_sa_bind(
                        val,
                        p_tgts,
                        sa_roots,
                        alias_binds,
                        dict_binds,
                        mutator_binds,
                        sa_text_roots,
                        sys_roots,
                        sys_mod_roots,
                    )
    mutator_dests = {
        "setattr": setattr_aliases,
        "unbound_dict": unbound_dict_mut_aliases,
        "bound_sa": bound_sa_mut_aliases,
        "bound_unknown": bound_unknown_mut_aliases,
    }
    changed = bool(alias_binds or dict_binds or mutator_binds)
    while changed:
        changed = False
        for val, targets in alias_binds:
            resolved = _ast.resolve_getattr_expr(val) or val
            src_root = (
                "sqlalchemy"
                if (
                    _sa.is_sys_modules_access(resolved, sys_roots, sys_mod_roots)
                    or _sa.is_import_module_sa_call(resolved)
                )
                else resolved.id
                if isinstance(resolved, ast.Name)
                else "sqlalchemy"
                if (
                    isinstance(resolved, ast.Attribute)
                    and resolved.attr in _sa.SA_PATCH_ATTRS
                    and (
                        _sa.is_sys_modules_access(
                            resolved.value, sys_roots, sys_mod_roots
                        )
                        or _sa.is_import_module_sa_call(resolved.value)
                    )
                )
                else _sql.attr_root_name(resolved)
                if isinstance(resolved, ast.Attribute)
                and resolved.attr in _sa.SA_PATCH_ATTRS
                else None
            )
            if src_root in sa_roots:
                if isinstance(resolved, ast.Attribute) and resolved.attr == "text":
                    changed |= _ast.add_target_names(targets, sa_text_roots)
                else:
                    also = imported_sa_roots if src_root in imported_sa_roots else None
                    changed |= _ast.add_target_names(targets, sa_roots, also)
            elif src_root in sa_text_roots:
                changed |= _ast.add_target_names(targets, sa_text_roots)
        for val, targets in dict_binds:
            is_sa_dict = _is_sa_or_tracked_dict(
                val, sa_roots, sa_dict_roots, sa_text_roots, sys_roots, sys_mod_roots
            )
            if is_sa_dict or _is_unknown_dict_expr(val, unknown_dict_roots):
                dest = sa_dict_roots if is_sa_dict else unknown_dict_roots
                changed |= _ast.add_target_names(targets, dest)
        for val, targets in mutator_binds:
            if isinstance(val, ast.Name) and val.id in builtin_mod_roots:
                changed |= _ast.add_target_names(targets, builtin_mod_roots)
            kind = _classify_mutator_expr(
                val,
                sa_roots,
                sa_dict_roots,
                sa_text_roots,
                unknown_dict_roots,
                builtin_mod_roots,
                modtype_roots,
                setattr_aliases,
                unbound_dict_mut_aliases,
                bound_sa_mut_aliases,
                bound_unknown_mut_aliases,
                sys_roots,
                sys_mod_roots,
            )
            if kind is not None:
                changed |= _ast.add_target_names(targets, mutator_dests[kind])
    has_patch_surface = False
    for call in call_candidates:
        kind = _classify_mutator_expr(
            call.func,
            sa_roots,
            sa_dict_roots,
            sa_text_roots,
            unknown_dict_roots,
            builtin_mod_roots,
            modtype_roots,
            setattr_aliases,
            unbound_dict_mut_aliases,
            bound_sa_mut_aliases,
            bound_unknown_mut_aliases,
            sys_roots,
            sys_mod_roots,
        )
        if kind == "bound_sa":
            return True
        if kind == "bound_unknown":
            has_patch_surface = True
        elif kind == "setattr" and call.args:
            has_patch_surface = True
            if (
                _sa_arg_root(
                    call.args[0], sa_roots, sa_text_roots, sys_roots, sys_mod_roots
                )
                is not None
            ):
                return True
        elif kind == "unbound_dict" and call.args:
            operand = call.args[0]
            if (
                _sa.is_sys_modules_access(operand, sys_roots, sys_mod_roots)
                or _is_sa_or_tracked_dict(
                    operand,
                    sa_roots,
                    sa_dict_roots,
                    sa_text_roots,
                    sys_roots,
                    sys_mod_roots,
                )
                or _sa_arg_root(
                    operand, sa_roots, sa_text_roots, sys_roots, sys_mod_roots
                )
                is not None
            ):
                return True
            if _is_unknown_dict_expr(operand, unknown_dict_roots):
                has_patch_surface = True
        roots = _sa.setattr_sa_roots(call)
        if roots:
            has_patch_surface = True
        if any(r in sa_roots or r in sa_text_roots for r in roots):
            return True
    for tgt in write_targets:
        if isinstance(tgt, ast.Attribute):
            if tgt.attr in _sa.SA_PATCH_ATTRS:
                has_patch_surface = True
            if _sa.sa_attr_chain_patched(
                tgt, sa_roots, sa_text_roots, sys_roots, sys_mod_roots
            ):
                return True
        elif _sa.is_sys_modules_access(
            tgt, sys_roots, sys_mod_roots
        ) or _is_sa_or_tracked_dict(
            tgt.value, sa_roots, sa_dict_roots, sa_text_roots, sys_roots, sys_mod_roots
        ):
            return True
        elif _is_unknown_dict_expr(tgt.value, unknown_dict_roots):
            has_patch_surface = True
    for tgt in aug_targets:
        if _sa.is_sys_modules_access(
            tgt, sys_roots, sys_mod_roots
        ) or _is_sa_or_tracked_dict(
            tgt, sa_roots, sa_dict_roots, sa_text_roots, sys_roots, sys_mod_roots
        ):
            return True
        if _is_unknown_dict_expr(tgt, unknown_dict_roots):
            has_patch_surface = True
    if not has_patch_surface:
        return False
    return bool(_ast.escaped_names_in(tree) & (imported_sa_roots | sa_text_roots))
