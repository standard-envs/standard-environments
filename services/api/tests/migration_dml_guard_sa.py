"""SQLAlchemy `text` provenance and monkeypatch detection for migration DML guard."""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator, Sequence
from weakref import WeakKeyDictionary

from migration_dml_guard_sql import (
    CHECKED_METHODS,
    FRESH_PREFIX,
    SA_DISABLED_KEY,
    SA_MOD_PREFIX,
    SA_TEXT_PREFIX,
    SqlEnv,
    arg_names,
    attr_root_name,
    child_stmt_blocks,
    clear_sa_aliases,
    decl_names,
    drop_names,
    imported_local_names,
    iter_def_scopes,
    param_default_pairs,
    subscript_root_name,
    target_names,
)

DEFAULT_SA_ROOTS = frozenset({"sqlalchemy", "sql", "expression"})
_SA_PATCH_ATTRS = frozenset({"text", "sql", "expression"})
_BUILTIN_EXEC_ROOTS = frozenset({"builtins", "__builtins__"})
_AST_OP_NODES = (ast.expr_context, ast.operator, ast.unaryop, ast.cmpop, ast.boolop)
AST_LEAF_NODES = (ast.Name, ast.Constant, *_AST_OP_NODES)
_SKIP_STMT_EXPR = (ast.stmt, ast.FunctionDef, ast.AsyncFunctionDef, *_AST_OP_NODES)
_SKIP_STMT_CALL = (ast.stmt, ast.FunctionDef, ast.AsyncFunctionDef, *AST_LEAF_NODES)


def _append_children(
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


def import_aliases(stmt: ast.Import | ast.ImportFrom) -> dict[str, str]:
    """Return tracked `alembic.op` sinks and `sqlalchemy` text bindings from imports."""
    if isinstance(stmt, ast.Import):
        return {
            f"{SA_MOD_PREFIX}{a.asname or a.name.split('.')[0]}": "sqlalchemy"
            for a in stmt.names
            if a.name in {"sqlalchemy", "sqlalchemy.sql", "sqlalchemy.sql.expression"}
            or (a.asname is None and a.name.startswith("sqlalchemy."))
        }
    mod = stmt.module or ""
    if mod == "alembic.op":
        if any(a.name == "*" for a in stmt.names):
            return {name: name for name in CHECKED_METHODS}
        return {
            a.asname or a.name: a.name for a in stmt.names if a.name in CHECKED_METHODS
        }
    if mod in {"sqlalchemy", "sqlalchemy.sql", "sqlalchemy.sql.expression"}:
        out: dict[str, str] = {}
        for a in stmt.names:
            if a.name == "*":
                out[f"{SA_TEXT_PREFIX}text"] = "text"
            elif a.name == "text":
                out[f"{SA_TEXT_PREFIX}{a.asname or 'text'}"] = "text"
            elif a.name in {"sql", "expression"}:
                out[f"{SA_MOD_PREFIX}{a.asname or a.name}"] = "sqlalchemy"
        return out
    return {}


def sa_refs(
    aliases: dict[str, str], shadows: frozenset[str] = frozenset()
) -> frozenset[str]:
    """Return active SQLAlchemy `text` helper keys unshadowed in current scope."""
    if SA_DISABLED_KEY in aliases:
        return frozenset()
    return frozenset(
        k
        for k in aliases
        if (
            k.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX))
            and k.split(":", 1)[1] not in shadows
        )
    )


def _is_sys_modules_access(node: ast.AST) -> bool:
    """True for `sys.modules` or `sys.modules[...]`."""
    target = node.value if isinstance(node, ast.Subscript) else node
    return (
        isinstance(target, ast.Attribute)
        and target.attr == "modules"
        and isinstance(target.value, ast.Name)
        and target.value.id == "sys"
    )


def _sa_target_obj_patched(
    node: ast.AST,
    sa_mod_roots: set[str],
    sa_text_roots: set[str] | frozenset[str] = frozenset(),
) -> bool:
    """True when `node` names a tracked SQLAlchemy object or `sys.modules[...]`."""
    if _is_sys_modules_access(node):
        return True
    if isinstance(node, ast.Name):
        return node.id in sa_mod_roots or node.id in sa_text_roots
    if isinstance(node, ast.Attribute):
        if isinstance(node.value, ast.AST) and _is_sys_modules_access(node.value):
            return True
        root = attr_root_name(node)
        return root in sa_mod_roots or root in sa_text_roots
    return False


def _is_import_module_sa_call(node: ast.AST) -> bool:
    """True when `node` calls `import_module` for `sqlalchemy` or dynamic name."""
    if not isinstance(node, ast.Call):
        return False
    fn = node.func
    if not (
        (isinstance(fn, ast.Name) and fn.id == "import_module")
        or (isinstance(fn, ast.Attribute) and fn.attr == "import_module")
    ):
        return False
    if (
        node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    ):
        mod = node.args[0].value
        return mod == "sqlalchemy" or mod.startswith("sqlalchemy.")
    return True


def _is_unknown_dict_expr(
    node: ast.AST, unknown_dict_roots: set[str] | frozenset[str] = frozenset()
) -> bool:
    """True when `node` accesses an un-typed `.__dict__`, `vars(...)`, or alias."""
    return (
        (isinstance(node, ast.Attribute) and node.attr == "__dict__")
        or (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "vars"
        )
        or (isinstance(node, ast.Name) and node.id in unknown_dict_roots)
    )


def _is_module_namespace_dict(node: ast.AST) -> bool:
    """True when `node` names `sys.modules[...]`, `globals()`, or `vars()`."""
    return _is_sys_modules_access(node) or (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"globals", "vars"}
        and not node.args
        and not node.keywords
    )


def _write_targets_of(node: ast.AST) -> list[ast.expr]:
    """Return assignment/delete/aug-assign targets mutated by a statement node."""
    if isinstance(node, (ast.Assign, ast.Delete)):
        return node.targets
    if isinstance(node, (ast.AnnAssign, ast.AugAssign)):
        return [node.target]
    return []


def has_dynamic_namespace_write(tree: ast.AST) -> bool:
    """True when code mutates globals via `globals()`, `sys.modules`, or `exec`."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            if (isinstance(fn, ast.Name) and fn.id == "exec") or (
                isinstance(fn, (ast.Attribute, ast.Subscript))
                and isinstance(fn.value, ast.Name)
                and fn.value.id in _BUILTIN_EXEC_ROOTS
                and (
                    (isinstance(fn, ast.Attribute) and fn.attr == "exec")
                    or (
                        isinstance(fn, ast.Subscript)
                        and isinstance(fn.slice, ast.Constant)
                        and fn.slice.value == "exec"
                    )
                )
            ):
                return True
            if (
                isinstance(fn, ast.Name)
                and fn.id == "setattr"
                and node.args
                and _is_module_namespace_dict(node.args[0])
            ):
                return True
            if (
                isinstance(fn, ast.Attribute)
                and fn.attr in _DICT_MUTATING_METHODS
                and _is_module_namespace_dict(fn.value)
            ):
                return True
            continue
        for tgt in _write_targets_of(node):
            for sub in ast.walk(tgt):
                if isinstance(sub, ast.Subscript) and _is_module_namespace_dict(
                    sub.value
                ):
                    return True
    return False


def _sa_dict_expr(node: ast.AST, sa_mod_roots: set[str]) -> bool:
    """True for `<sa>.__dict__`, `vars(<sa>)`, `globals()`, `vars()`, `sys.modules`."""
    if _is_sys_modules_access(node):
        return True
    if (
        isinstance(node, ast.Attribute)
        and node.attr == "__dict__"
        and attr_root_name(node) in sa_mod_roots
    ):
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id in {"globals", "vars"} and not node.args and not node.keywords:
            return True
        if (
            node.func.id == "vars"
            and bool(node.args)
            and _sa_target_obj_patched(node.args[0], sa_mod_roots)
        ):
            return True
    return False


def _expr_sa_root(target: ast.AST) -> str | None:
    """Return direct module/variable root referenced by an expression."""
    if _is_sys_modules_access(target):
        return "sqlalchemy"
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return attr_root_name(target)
    return None


def setattr_sa_roots(node: ast.AST) -> tuple[str, ...]:
    """Return candidate target root names modified by `setattr` or `__setattr__`."""
    if not isinstance(node, ast.Call):
        return ()
    if isinstance(node.func, ast.Name) and node.func.id == "setattr" and node.args:
        root = _expr_sa_root(node.args[0])
        return (root,) if root is not None else ()
    if (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "__setattr__"
        and node.args
    ):
        roots = [_expr_sa_root(node.func.value), _expr_sa_root(node.args[0])]
        return tuple(r for r in roots if r is not None)
    return ()


def _sa_mod_roots(aliases: dict[str, str]) -> set[str]:
    """Return active SQLAlchemy module/submodule root names plus built-in defaults."""
    return set(DEFAULT_SA_ROOTS) | {
        k.split(":", 1)[1] for k in aliases if k.startswith(SA_MOD_PREFIX)
    }


def _sa_text_roots(aliases: dict[str, str]) -> set[str]:
    """Return active imported SQLAlchemy `text` function names in `aliases`."""
    return {k.split(":", 1)[1] for k in aliases if k.startswith(SA_TEXT_PREFIX)}


def _sa_attr_chain_patched(
    tgt: ast.Attribute,
    sa_mod_roots: set[str],
    sa_text_roots: set[str] | frozenset[str],
) -> bool:
    """True when attribute write hits a tracked SQLAlchemy text helper or submodule."""
    segs: list[str] = []
    cur: ast.AST = tgt
    while isinstance(cur, ast.Attribute):
        segs.append(cur.attr)
        cur = cur.value
    if _is_sys_modules_access(cur):
        return not segs or any(seg in _SA_PATCH_ATTRS for seg in segs)
    if isinstance(cur, ast.Name):
        if cur.id in sa_text_roots:
            return True
        return cur.id in sa_mod_roots and any(seg in _SA_PATCH_ATTRS for seg in segs)
    if isinstance(cur, ast.Call):
        return any(seg in _SA_PATCH_ATTRS for seg in segs)
    return False


def drop_sa_target_attr(target: ast.AST, aliases: dict[str, str]) -> None:
    """Drop SQLAlchemy provenance when `sa.text`/submodule/module dict is patched."""
    mod_roots = _sa_mod_roots(aliases)
    if (
        isinstance(target, ast.Attribute)
        and _sa_attr_chain_patched(target, mod_roots, _sa_text_roots(aliases))
        or isinstance(target, ast.Subscript)
        and (_is_sys_modules_access(target) or _sa_dict_expr(target.value, mod_roots))
    ):
        clear_sa_aliases(aliases)


def merge_branch_sa_aliases(
    stmt: ast.stmt, seens: Sequence[dict[str, str]], dst: dict[str, str]
) -> None:
    """Restore SA provenance after unconditional or all-branch `if` blocks."""
    if SA_DISABLED_KEY in dst or not seens or any(SA_DISABLED_KEY in s for s in seens):
        return
    if not isinstance(stmt, ast.If):
        return
    is_const_true = (
        isinstance(stmt.test, ast.Constant)
        and bool(stmt.test.value)
        and not stmt.orelse
    )
    if not is_const_true and not stmt.orelse:
        return
    branches = [stmt.body, *([stmt.orelse] if stmt.orelse else [])]
    live = [
        seen
        for blk, seen in zip(branches, seens, strict=True)
        if not (blk and isinstance(blk[-1], (ast.Raise, ast.Return)))
    ]
    if not live:
        return
    first = live[0]
    for k, v in first.items():
        if k.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX)) and all(
            s.get(k) == v for s in live[1:]
        ):
            dst[k] = v


_DICT_MUTATING_METHODS = frozenset(
    {"update", "setdefault", "pop", "popitem", "clear", "__setitem__", "__delitem__"}
)
_SA_CAND_CACHE: WeakKeyDictionary[ast.stmt, tuple[ast.AST, ...]] = WeakKeyDictionary()


def _stmt_sa_patch_cands(stmt: ast.stmt) -> tuple[ast.AST, ...]:
    """Return SA-relevant import/target/call nodes owned by `stmt`, cached."""
    cached = _SA_CAND_CACHE.get(stmt)
    if cached is not None:
        return cached
    cands: list[ast.AST] = []
    stack: list[ast.AST] = [stmt]
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if (
            (
                isinstance(cur, ast.ImportFrom)
                and any(a.name == "*" for a in cur.names)
                and (cur.module or "") != "alembic.op"
            )
            or isinstance(cur, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete))
            or (isinstance(cur, ast.Call) and bool(setattr_sa_roots(cur)))
            or (
                isinstance(cur, ast.Call)
                and isinstance(cur.func, ast.Attribute)
                and cur.func.attr in _DICT_MUTATING_METHODS
            )
        ):
            cands.append(cur)
        _append_children(cur, stack, AST_LEAF_NODES)
    res = tuple(cands)
    _SA_CAND_CACHE[stmt] = res
    return res


def drop_sa_attr_and_star(nodes: Sequence[ast.stmt], aliases: dict[str, str]) -> None:
    """Drop SQLAlchemy text provenance on `sa.text=`/`setattr` and `*` imports."""
    if not nodes or not any(
        k.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX)) for k in aliases
    ):
        return
    sa_mod_roots = _sa_mod_roots(aliases)
    sa_text_roots = _sa_text_roots(aliases)
    for stmt in nodes:
        for cur in _stmt_sa_patch_cands(stmt):
            if isinstance(cur, ast.ImportFrom):
                clear_sa_aliases(aliases)
                return
            if targets := _write_targets_of(cur):
                for target in targets:
                    drop_sa_target_attr(target, aliases)
            elif any(
                r in sa_mod_roots or r in sa_text_roots for r in setattr_sa_roots(cur)
            ) or (
                isinstance(cur, ast.Call)
                and isinstance(cur.func, ast.Attribute)
                and _sa_dict_expr(cur.func.value, sa_mod_roots)
            ):
                clear_sa_aliases(aliases)


def helper_sa_refs(
    stmt: ast.FunctionDef | ast.AsyncFunctionDef,
    base_aliases: dict[str, str],
    args: frozenset[str],
    sub_mutated: Sequence[set[str]],
) -> frozenset[str]:
    """Return SQLAlchemy `text` helper keys active inside `stmt`."""
    if SA_DISABLED_KEY in base_aliases:
        return frozenset()
    scoped = {k: base_aliases[k] for k in sa_refs(base_aliases, args)}
    for sub, mut in zip(stmt.body, sub_mutated, strict=True):
        if isinstance(sub, (ast.Import, ast.ImportFrom)):
            clear_sa_aliases(scoped, imported_local_names(sub))
            if (
                isinstance(sub, ast.ImportFrom)
                and any(a.name == "*" for a in sub.names)
                and (sub.module or "") != "alembic.op"
            ):
                clear_sa_aliases(scoped)
            scoped.update(import_aliases(sub))
        else:
            clear_sa_aliases(scoped, mut)
            drop_sa_attr_and_star([sub], scoped)
    return sa_refs(scoped)


def _escaped_names_in(tree: ast.Module) -> set[str]:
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


def _record_sa_bind(
    val: ast.expr,
    targets: list[ast.expr],
    sa_roots: set[str],
    alias_binds: list[tuple[ast.expr, list[ast.expr]]],
    dict_binds: list[tuple[ast.expr, list[ast.expr]]],
) -> None:
    """Queue candidate SA module/text alias or dict-surface bindings."""
    if (
        isinstance(val, ast.Name)
        or (isinstance(val, ast.Attribute) and val.attr in _SA_PATCH_ATTRS)
        or _is_sys_modules_access(val)
        or _is_import_module_sa_call(val)
    ):
        alias_binds.append((val, targets))
    if (
        isinstance(val, ast.Name)
        or _sa_dict_expr(val, sa_roots)
        or _is_unknown_dict_expr(val)
    ):
        dict_binds.append((val, targets))


def _is_sa_or_tracked_dict(
    node: ast.AST, sa_roots: set[str], sa_dict_roots: set[str]
) -> bool:
    """True when `node` is an SA dict expression or tracked alias to one."""
    return _sa_dict_expr(node, sa_roots) or (
        isinstance(node, ast.Name) and node.id in sa_dict_roots
    )


def _add_target_names(
    targets: list[ast.expr], dest: set[str], also: set[str] | None = None
) -> bool:
    """Add target names to `dest` (and optionally `also`); return True if changed."""
    changed = False
    for tgt in targets:
        for name in target_names(tgt):
            if name not in dest:
                dest.add(name)
                changed = True
            if also is not None and name not in also:
                also.add(name)
                changed = True
    return changed


def is_sa_monkeypatched(tree: ast.Module) -> bool:
    """True when `sqlalchemy` mod/submod/`text`/alias/dict/`sys.modules` is patched."""
    sa_roots = set(DEFAULT_SA_ROOTS)
    imported_sa_roots = {"sqlalchemy"}
    sa_text_roots: set[str] = set()
    sa_dict_roots: set[str] = set()
    unknown_dict_roots: set[str] = set()
    alias_binds: list[tuple[ast.expr, list[ast.expr]]] = []
    dict_binds: list[tuple[ast.expr, list[ast.expr]]] = []
    call_candidates: list[ast.Call] = []
    write_targets: list[ast.Attribute | ast.Subscript] = []
    walk_stack: list[ast.AST] = [tree]
    while walk_stack:
        node = walk_stack.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for key in import_aliases(node):
                if key.startswith(SA_MOD_PREFIX):
                    name = key.split(":", 1)[1]
                    sa_roots.add(name)
                    imported_sa_roots.add(name)
                elif key.startswith(SA_TEXT_PREFIX):
                    sa_text_roots.add(key.split(":", 1)[1])
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            _record_sa_bind(node.value, targets, sa_roots, alias_binds, dict_binds)
        for tgt in _write_targets_of(node):
            if isinstance(tgt, (ast.Attribute, ast.Subscript)):
                write_targets.append(tgt)
        if isinstance(node, ast.NamedExpr):
            _record_sa_bind(
                node.value, [node.target], sa_roots, alias_binds, dict_binds
            )
        elif isinstance(node, ast.Call):
            fn = node.func
            if (isinstance(fn, ast.Name) and fn.id == "setattr" and node.args) or (
                isinstance(fn, ast.Attribute)
                and (
                    (fn.attr == "__setattr__" and node.args)
                    or fn.attr in _DICT_MUTATING_METHODS
                )
            ):
                call_candidates.append(node)
        _append_children(node, walk_stack, AST_LEAF_NODES)
    if not call_candidates and not write_targets:
        return False
    changed = bool(alias_binds or dict_binds)
    while changed:
        changed = False
        for val, targets in alias_binds:
            src_root = (
                "sqlalchemy"
                if (_is_sys_modules_access(val) or _is_import_module_sa_call(val))
                else val.id
                if isinstance(val, ast.Name)
                else attr_root_name(val)
                if isinstance(val, ast.Attribute) and val.attr in _SA_PATCH_ATTRS
                else None
            )
            if src_root in sa_roots:
                also = imported_sa_roots if src_root in imported_sa_roots else None
                changed |= _add_target_names(targets, sa_roots, also)
            elif src_root in sa_text_roots:
                changed |= _add_target_names(targets, sa_text_roots)
        for val, targets in dict_binds:
            is_sa_dict = _is_sa_or_tracked_dict(val, sa_roots, sa_dict_roots)
            if is_sa_dict or _is_unknown_dict_expr(val, unknown_dict_roots):
                dest = sa_dict_roots if is_sa_dict else unknown_dict_roots
                changed |= _add_target_names(targets, dest)
    has_patch_surface = False
    for call in call_candidates:
        roots = setattr_sa_roots(call)
        if roots:
            has_patch_surface = True
        if any(r in sa_roots or r in sa_text_roots for r in roots):
            return True
        if isinstance(call.func, ast.Attribute):
            recv = call.func.value
            if _is_sa_or_tracked_dict(recv, sa_roots, sa_dict_roots):
                return True
            if _is_unknown_dict_expr(recv, unknown_dict_roots):
                has_patch_surface = True
    for tgt in write_targets:
        if isinstance(tgt, ast.Attribute):
            if tgt.attr in _SA_PATCH_ATTRS:
                has_patch_surface = True
            if _sa_attr_chain_patched(tgt, sa_roots, sa_text_roots):
                return True
        elif _is_sys_modules_access(tgt) or _is_sa_or_tracked_dict(
            tgt.value, sa_roots, sa_dict_roots
        ):
            return True
        elif _is_unknown_dict_expr(tgt.value, unknown_dict_roots):
            has_patch_surface = True
    if not has_patch_surface:
        return False
    return bool(_escaped_names_in(tree) & (imported_sa_roots | sa_text_roots))


_MUTATING_METHODS = frozenset(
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


def mutating_call_target(node: ast.AST) -> str | None:
    """Return receiver variable name for an in-place mutating method call."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _MUTATING_METHODS
        and isinstance(node.func.value, ast.Name)
    ):
        return node.func.value.id
    return None


_LamScope = tuple[str, frozenset[str], tuple[tuple[str, ast.AST], ...]]
_CompScope = tuple[str, ast.expr, ast.expr]
_ExprScope = _LamScope | _CompScope


def sa_expr_provenance(node: ast.AST | None, aliases: dict[str, str]) -> str | None:
    """Return SA mod or text prefix if `node` aliases a proven SQLAlchemy obj."""
    if node is None:
        return None
    attrs: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        attrs.append(cur.attr)
        cur = cur.value
    if not isinstance(cur, ast.Name):
        return None
    if not attrs:
        if f"{SA_MOD_PREFIX}{cur.id}" in aliases:
            return SA_MOD_PREFIX
        return SA_TEXT_PREFIX if f"{SA_TEXT_PREFIX}{cur.id}" in aliases else None
    if f"{SA_MOD_PREFIX}{cur.id}" not in aliases:
        return None
    chain = list(reversed(attrs))
    if chain[-1] == "text" and all(
        part in {"sql", "expression"} for part in chain[:-1]
    ):
        return SA_TEXT_PREFIX
    if all(part in {"sql", "expression"} for part in chain):
        return SA_MOD_PREFIX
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
            lam: _LamScope = (
                "lam",
                params,
                tuple(param_default_pairs(current.args)),
            )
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


_MUTATED_CACHE: WeakKeyDictionary[
    ast.stmt,
    tuple[frozenset[str], frozenset[str], frozenset[str], frozenset[str]],
] = WeakKeyDictionary()


def _record_target_names(
    target: ast.AST, no_calls: set[str], direct: set[str], non_sa: set[str]
) -> None:
    """Update non-call, non-SA, and direct variable target sets."""
    names = target_names(target)
    no_calls.update(names)
    non_sa.update(names)
    if isinstance(target, ast.Name):
        direct.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        direct.update(
            e.id
            for e in ast.walk(target)
            if isinstance(e, ast.Name) and isinstance(e.ctx, ast.Store)
        )


def _stmt_mutated_quad(
    stmt: ast.stmt,
) -> tuple[frozenset[str], frozenset[str], frozenset[str], frozenset[str]]:
    """Return `(non_call, call, direct, non_sa)` target sets cached per stmt."""
    cached = _MUTATED_CACHE.get(stmt)
    if cached is not None:
        return cached
    no_calls: set[str] = set()
    calls_only: set[str] = set()
    direct: set[str] = set()
    non_sa: set[str] = set()
    stack: list[ast.AST] = [stmt]
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            no_calls.add(cur.name)
            direct.add(cur.name)
            non_sa.add(cur.name)
            continue
        if isinstance(cur, (ast.Assign, ast.Delete)):
            for target in cur.targets:
                _record_target_names(target, no_calls, direct, non_sa)
        elif isinstance(cur, (ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor)):
            _record_target_names(cur.target, no_calls, direct, non_sa)
        elif isinstance(cur, (ast.With, ast.AsyncWith)):
            for item in cur.items:
                if item.optional_vars is not None:
                    bound = target_names(item.optional_vars)
                    no_calls.update(bound)
                    direct.update(bound)
                    non_sa.update(bound)
        elif isinstance(cur, (ast.Import, ast.ImportFrom)):
            imported = imported_local_names(cur)
            no_calls.update(imported)
            direct.update(imported)
            sa_imp = {
                k.split(":", 1)[1]
                for k in import_aliases(cur)
                if k.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX))
            }
            non_sa.update(n for n in imported if n not in sa_imp)
        elif isinstance(cur, (ast.ExceptHandler, ast.NamedExpr)):
            bound_name = cur.target.id if isinstance(cur, ast.NamedExpr) else cur.name
            if bound_name:
                no_calls.add(bound_name)
                direct.add(bound_name)
                non_sa.add(bound_name)
        elif isinstance(cur, (ast.MatchAs, ast.MatchStar, ast.MatchMapping)):
            pat_name = cur.rest if isinstance(cur, ast.MatchMapping) else cur.name
            if pat_name:
                no_calls.add(pat_name)
                non_sa.add(pat_name)
        elif (mut_target := mutating_call_target(cur)) is not None:
            calls_only.add(mut_target)
        if isinstance(cur, AST_LEAF_NODES):
            continue
        _append_children(cur, stack, AST_LEAF_NODES)
    quad = (
        frozenset(no_calls),
        frozenset(calls_only),
        frozenset(direct),
        frozenset(non_sa),
    )
    _MUTATED_CACHE[stmt] = quad
    return quad


def _collect_mutated_slot(nodes: Sequence[ast.stmt], slot: int) -> set[str]:
    """Union one `_stmt_mutated_quad` slot across `nodes`."""
    out: set[str] = set()
    for stmt in nodes:
        out.update(_stmt_mutated_quad(stmt)[slot])
    return out


def direct_name_rebounds(nodes: Sequence[ast.stmt]) -> set[str]:
    """Collect directly rebound bare variable names (skipping subscript writes)."""
    return _collect_mutated_slot(nodes, 2)


def stmt_call_mutated_names(stmt: ast.stmt) -> frozenset[str]:
    """Return cached container names mutated by in-place calls inside `stmt`."""
    return _stmt_mutated_quad(stmt)[1]


def mutated_names(nodes: Sequence[ast.stmt], *, include_calls: bool = True) -> set[str]:
    """Collect variable names rebound anywhere inside `nodes` in current scope."""
    mutated: set[str] = set()
    for stmt in nodes:
        no_calls, calls_only, _, _ = _stmt_mutated_quad(stmt)
        mutated.update(no_calls)
        if include_calls:
            mutated.update(calls_only)
    return mutated


def non_sa_mutated_names(nodes: Sequence[ast.stmt]) -> set[str]:
    """Collect variable names bound by non-SQLAlchemy statements in `nodes`."""
    return _collect_mutated_slot(nodes, 3)


def invalidate_sql_target(target: ast.AST, env: SqlEnv) -> None:
    """Drop stale SQL bindings for variables written by `target`."""
    drop_names(env, target_names(target))


def assigned_global_names(
    tree: ast.AST, enabled: bool, *, include_calls: bool = True
) -> set[str]:
    """Return `global`-declared names mutated in their declaring function or class."""
    if not enabled or not isinstance(tree, ast.Module):
        return set()
    assigned: set[str] = set()
    for scope in iter_def_scopes(tree.body, include_classes=True):
        scope_globals = decl_names(scope, ast.Global, enabled=True)
        if scope_globals:
            assigned |= scope_globals & mutated_names(
                scope.body, include_calls=include_calls
            )
    return assigned


def mutated_container_globals(tree: ast.AST, *, has_global: bool = True) -> set[str]:
    """Return non-local names mutated via container methods or subscript writes."""
    if not isinstance(tree, ast.Module):
        return set()
    mutated: set[str] = set()
    for scope in iter_def_scopes(tree.body, include_classes=True):
        args = (
            arg_names(scope.args)
            if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef))
            else set()
        )
        no_calls = mutated_names(scope.body, include_calls=False)
        calls = mutated_names(scope.body, include_calls=True)
        scope_globals = decl_names(scope, ast.Global, enabled=has_global)
        local = (args | no_calls) - scope_globals
        mutated.update(calls - no_calls - local)
        if not scope_globals:
            continue
        stmt_stack: list[ast.stmt] = list(scope.body)
        while stmt_stack:
            sub = stmt_stack.pop()
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for block in child_stmt_blocks(sub):
                stmt_stack.extend(block)
            for node in stmt_nodes(sub):
                for tgt in _write_targets_of(node):
                    if (
                        isinstance(tgt, ast.Subscript)
                        and (root := subscript_root_name(tgt)) is not None
                        and root not in local
                    ):
                        mutated.add(root)
    return mutated


def scope_introspect_shadows(
    stmts: list[ast.stmt], args: ast.arguments | None = None
) -> frozenset[str]:
    """Return builtin introspection names bound directly within a lexical scope."""
    bound = mutated_names(stmts)
    if args is not None:
        bound |= arg_names(args)
    return frozenset(bound & INTROSPECT_CALLS)


def guaranteed_try_imports(stmt: ast.Try) -> dict[str, str]:
    """Return unconditional `sqlalchemy` imports from `try` whose handlers all raise."""
    if (
        not stmt.handlers
        or stmt.orelse
        or not all(h.body and isinstance(h.body[-1], ast.Raise) for h in stmt.handlers)
    ):
        return {}
    imported: dict[str, str] = {}
    for sub in stmt.body:
        if isinstance(sub, (ast.Import, ast.ImportFrom)):
            clear_sa_aliases(imported, imported_local_names(sub))
            imported.update(import_aliases(sub))
        else:
            clear_sa_aliases(imported, mutated_names([sub], include_calls=False))
            drop_sa_attr_and_star([sub], imported)
    fin_mutated = mutated_names(stmt.finalbody, include_calls=False)
    clear_sa_aliases(imported, fin_mutated)
    drop_sa_attr_and_star(stmt.finalbody, imported)
    return {
        k: v
        for k, v in imported.items()
        if k.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX))
    }


def copy_aliases_dropping_sa(
    aliases: dict[str, str],
    drop_vars: Iterable[str],
    nodes: Sequence[ast.stmt] = (),
    drop_fresh: Iterable[str] = (),
) -> dict[str, str]:
    """Copy `aliases` and clear SA/fresh provenance for mutated/rebound names."""
    copied = dict(aliases)
    clear_sa_aliases(copied, drop_vars)
    for name in drop_fresh:
        copied.pop(f"{FRESH_PREFIX}{name}", None)
    if nodes:
        drop_sa_attr_and_star(nodes, copied)
    return copied


def merge_later_sa_aliases(
    fn_aliases: dict[str, str],
    later_found: dict[str, str],
    later_stmts: list[ast.stmt],
    excluded_names: Iterable[str],
) -> None:
    """Apply surviving SA import bindings from `later_stmts` into `fn_aliases`."""
    if SA_DISABLED_KEY in fn_aliases:
        return
    sa_only = {
        k: v
        for k, v in later_found.items()
        if k.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX))
    }
    if not sa_only:
        return
    clear_sa_aliases(sa_only, set(excluded_names) | non_sa_mutated_names(later_stmts))
    drop_sa_attr_and_star(later_stmts, sa_only)
    fn_aliases.update(sa_only)
