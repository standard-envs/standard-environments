"""SQLAlchemy `text` provenance and monkeypatch detection for migration DML guard."""

from __future__ import annotations

import ast
from collections.abc import Collection, Iterable, Sequence
from weakref import WeakKeyDictionary

from migration_dml_guard_ast import (
    AST_LEAF_NODES,
    INTROSPECT_CALLS,
    append_ast_children,
    compound_entry_bound_names,
    iter_write_leaf_targets,
    mutating_call_target,
    record_target_names,
    stmt_nodes,
)
from migration_dml_guard_sql import (
    ANY_ATTR_PREFIX,
    CHECKED_METHODS,
    FN_FX_PREFIX,
    FRESH_PREFIX,
    SA_DISABLED_KEY,
    SA_MOD_PREFIX,
    SA_TEXT_PREFIX,
    SqlEnv,
    SqlVal,
    arg_names,
    attr_prefixes,
    attr_root_name,
    child_stmt_blocks,
    clear_alias_name,
    clear_sa_aliases,
    decl_names,
    drop_names,
    eval_sql_expr,
    imported_local_names,
    iter_def_scopes,
    merge_aliases,
    subscript_root_name,
    target_names,
)

DEFAULT_SA_ROOTS = frozenset({"sqlalchemy", "sql", "expression"})
SA_PATCH_ATTRS = frozenset({"text", "sql", "expression"})
_SA_WRITE_ATTRS = SA_PATCH_ATTRS | {"__class__"}
BUILTIN_EXEC_ROOTS = frozenset({"builtins", "__builtins__"})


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
    if stmt.level != 0:
        return {}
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


def is_sys_modules_access(
    node: ast.AST,
    sys_roots: Collection[str] = ("sys",),
    sys_mod_roots: Collection[str] = (),
) -> bool:
    """True for `sys.modules`, `getattr(sys, 'modules')`, aliases, or lookups."""
    target = node
    while isinstance(target, ast.Subscript):
        target = target.value
    if (
        isinstance(target, ast.Call)
        and isinstance(target.func, ast.Attribute)
        and target.func.attr == "get"
    ):
        target = target.func.value
    if isinstance(target, ast.Name) and target.id in sys_mod_roots:
        return True
    if (
        isinstance(target, ast.Attribute)
        and target.attr == "modules"
        and isinstance(target.value, ast.Name)
        and target.value.id in sys_roots
    ):
        return True
    return (
        isinstance(target, ast.Call)
        and bool(target.args)
        and (
            (
                isinstance(target.func, ast.Name)
                and target.func.id == "getattr"
                and len(target.args) >= 2
                and isinstance(target.args[0], ast.Name)
                and target.args[0].id in sys_roots
                and isinstance(target.args[1], ast.Constant)
                and target.args[1].value == "modules"
            )
            or (
                isinstance(target.func, ast.Attribute)
                and target.func.attr == "__getattribute__"
                and isinstance(target.func.value, ast.Name)
                and target.func.value.id in sys_roots
                and isinstance(target.args[0], ast.Constant)
                and target.args[0].value == "modules"
            )
        )
    )


_SYS_HOOK_ATTRS = frozenset({"meta_path", "path", "path_hooks"})


def is_sys_hook_expr(node: ast.AST, sys_roots: Collection[str] = ("sys",)) -> bool:
    """True when `node` accesses `sys.meta_path`, `sys.path`, or `sys.path_hooks`."""
    return (
        isinstance(node, ast.Attribute)
        and node.attr in _SYS_HOOK_ATTRS
        and attr_root_name(node) in sys_roots
    )


def sys_module_aliases(tree: ast.AST) -> tuple[frozenset[str], frozenset[str]]:
    """Return `(sys_module_names, sys_modules_dict_names)` including aliases."""
    sys_roots: set[str] = {"sys"}
    mod_roots: set[str] = set()
    binds: list[tuple[ast.expr, set[str]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "sys":
                    sys_roots.add(alias.asname or "sys")
        elif isinstance(node, ast.ImportFrom) and node.module == "sys":
            for alias in node.names:
                if alias.name == "modules":
                    mod_roots.add(alias.asname or "modules")
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            tgts = node.targets if isinstance(node, ast.Assign) else [node.target]
            if names := {n for tgt in tgts for n in target_names(tgt)}:
                binds.append((node.value, names))
        elif isinstance(node, ast.NamedExpr):
            binds.append((node.value, {node.target.id}))
    changed = bool(binds)
    while changed:
        changed = False
        for val, names in binds:
            if (
                isinstance(val, ast.Name)
                and val.id in sys_roots
                and not names <= sys_roots
            ):
                sys_roots.update(names)
                changed = True
            elif (
                is_sys_modules_access(val, sys_roots, mod_roots)
                and not names <= mod_roots
            ):
                mod_roots.update(names)
                changed = True
    return frozenset(sys_roots), frozenset(mod_roots)


def sa_target_obj_patched(
    node: ast.AST,
    sa_mod_roots: set[str],
    sa_text_roots: set[str] | frozenset[str] = frozenset(),
    sys_roots: Collection[str] = ("sys",),
    sys_mod_roots: Collection[str] = (),
) -> bool:
    """True when `node` names a tracked SQLAlchemy object or `sys.modules[...]`."""
    if is_sys_modules_access(node, sys_roots, sys_mod_roots):
        return True
    if isinstance(node, ast.Name):
        return node.id in sa_mod_roots or node.id in sa_text_roots
    if isinstance(node, ast.Attribute):
        if isinstance(node.value, ast.AST) and is_sys_modules_access(
            node.value, sys_roots, sys_mod_roots
        ):
            return True
        root = attr_root_name(node)
        return root in sa_mod_roots or root in sa_text_roots
    return False


def is_import_module_sa_call(node: ast.AST) -> bool:
    """True when `node` calls `import_module` for `sqlalchemy` or dynamic name."""
    if not isinstance(node, ast.Call):
        return False
    fn = node.func
    if not (
        (isinstance(fn, ast.Name) and fn.id in {"import_module", "__import__"})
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


def write_targets_of(node: ast.AST) -> list[ast.expr]:
    """Return assignment/delete/aug-assign/loop/with targets mutated by a node."""
    if isinstance(node, (ast.Assign, ast.Delete)):
        return node.targets
    if isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor)):
        return [node.target]
    if isinstance(node, (ast.With, ast.AsyncWith)):
        return [
            item.optional_vars for item in node.items if item.optional_vars is not None
        ]
    return []


def sa_dict_expr(
    node: ast.AST,
    sa_mod_roots: set[str],
    sa_text_roots: set[str] | frozenset[str] = frozenset(),
    sys_roots: Collection[str] = ("sys",),
    sys_mod_roots: Collection[str] = (),
) -> bool:
    """True for `<sa>.__dict__`, `<text>.__globals__`, `vars(<sa>)`, `sys.modules`."""
    if is_sys_modules_access(node, sys_roots, sys_mod_roots):
        return True
    if isinstance(node, ast.Attribute):
        root = attr_root_name(node)
        if node.attr == "__dict__" and root in sa_mod_roots:
            return True
        if node.attr == "__globals__" and (
            root in sa_mod_roots or root in sa_text_roots
        ):
            return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if (
            node.func.id in {"globals", "vars", "locals"}
            and not node.args
            and not node.keywords
        ):
            return True
        if (
            node.func.id == "vars"
            and bool(node.args)
            and sa_target_obj_patched(node.args[0], sa_mod_roots, sa_text_roots)
        ):
            return True
        if (
            node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value in {"__dict__", "__globals__"}
            and sa_target_obj_patched(node.args[0], sa_mod_roots, sa_text_roots)
        ):
            return True
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "__getattribute__"
        and bool(node.args)
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value in {"__dict__", "__globals__"}
        and sa_target_obj_patched(node.func.value, sa_mod_roots, sa_text_roots)
    )


def _expr_sa_root(target: ast.AST) -> str | None:
    """Return direct module/variable root referenced by an expression."""
    if is_sys_modules_access(target):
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


def sa_attr_chain_patched(
    tgt: ast.Attribute,
    sa_mod_roots: set[str],
    sa_text_roots: set[str] | frozenset[str],
    sys_roots: Collection[str] = ("sys",),
    sys_mod_roots: Collection[str] = (),
) -> bool:
    """True when attribute write hits a tracked SQLAlchemy text helper or submodule."""
    segs: list[str] = []
    cur: ast.AST = tgt
    while isinstance(cur, ast.Attribute):
        segs.append(cur.attr)
        cur = cur.value
    if is_sys_modules_access(cur, sys_roots, sys_mod_roots):
        return not segs or any(seg in _SA_WRITE_ATTRS for seg in segs)
    if isinstance(cur, ast.Name):
        if cur.id in sa_text_roots:
            return True
        return cur.id in sa_mod_roots and any(seg in _SA_WRITE_ATTRS for seg in segs)
    if isinstance(cur, ast.Call):
        return any(seg in _SA_WRITE_ATTRS for seg in segs)
    return False


def drop_sa_target_attr(target: ast.AST, aliases: dict[str, str]) -> None:
    """Drop SQLAlchemy provenance when `sa.text`/submodule/module dict is patched."""
    mod_roots = _sa_mod_roots(aliases)
    text_roots = _sa_text_roots(aliases)
    if (
        isinstance(target, ast.Attribute)
        and sa_attr_chain_patched(target, mod_roots, text_roots)
        or isinstance(target, ast.Subscript)
        and (
            is_sys_modules_access(target)
            or sa_dict_expr(target.value, mod_roots, text_roots)
        )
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


DICT_MUTATING_METHODS = frozenset(
    {"update", "setdefault", "pop", "popitem", "clear", "__setitem__", "__delitem__"}
)
_SA_CAND_CACHE: WeakKeyDictionary[ast.stmt, tuple[ast.AST, ...]] = WeakKeyDictionary()


def _is_sa_patch_cand(cur: ast.AST) -> bool:
    """True if `cur` is a wildcard import, write target, or mutating call for SA."""
    return (
        (
            isinstance(cur, ast.ImportFrom)
            and any(a.name == "*" for a in cur.names)
            and (cur.module or "") != "alembic.op"
        )
        or isinstance(
            cur,
            (
                ast.Assign,
                ast.AnnAssign,
                ast.AugAssign,
                ast.Delete,
                ast.For,
                ast.AsyncFor,
                ast.With,
                ast.AsyncWith,
            ),
        )
        or (isinstance(cur, ast.Call) and bool(setattr_sa_roots(cur)))
        or (
            isinstance(cur, ast.Call)
            and isinstance(cur.func, ast.Attribute)
            and cur.func.attr in DICT_MUTATING_METHODS
        )
    )


def _stmt_sa_patch_cands(stmt: ast.stmt) -> tuple[ast.AST, ...]:
    """Return SA-relevant nodes owned by `stmt`, cached without retaining `stmt`."""
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return ()
    cached = _SA_CAND_CACHE.get(stmt)
    if cached is None:
        cands: list[ast.AST] = []
        stack: list[ast.AST] = []
        # Cache strict descendants only so WeakKeyDictionary values never retain `stmt`.
        append_ast_children(stmt, stack, AST_LEAF_NODES)
        while stack:
            cur = stack.pop()
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if _is_sa_patch_cand(cur):
                cands.append(cur)
            append_ast_children(cur, stack, AST_LEAF_NODES)
        cached = tuple(cands)
        _SA_CAND_CACHE[stmt] = cached
    return (stmt, *cached) if _is_sa_patch_cand(stmt) else cached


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
            if targets := write_targets_of(cur):
                for target in iter_write_leaf_targets(targets):
                    drop_sa_target_attr(target, aliases)
            elif (
                any(
                    r in sa_mod_roots or r in sa_text_roots
                    for r in setattr_sa_roots(cur)
                )
                or (
                    isinstance(cur, ast.Call)
                    and isinstance(cur.func, ast.Attribute)
                    and (
                        sa_dict_expr(cur.func.value, sa_mod_roots, sa_text_roots)
                        or (
                            cur.func.attr in DICT_MUTATING_METHODS
                            and bool(cur.args)
                            and sa_dict_expr(cur.args[0], sa_mod_roots, sa_text_roots)
                        )
                    )
                )
                or (
                    isinstance(cur, ast.AugAssign)
                    and isinstance(cur.op, ast.BitOr)
                    and sa_dict_expr(cur.target, sa_mod_roots, sa_text_roots)
                )
            ):
                clear_sa_aliases(aliases)


def _collect_return_sa_refs(
    stmts: Sequence[ast.stmt],
    scoped: dict[str, str],
    out: dict[ast.Return, frozenset[str]],
) -> None:
    """Record per-`Return` trusted SQLAlchemy `text` keys across branches."""
    cur = dict(scoped)
    for sub in stmts:
        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            clear_sa_aliases(cur, (sub.name,))
            continue
        if isinstance(sub, (ast.Import, ast.ImportFrom)):
            clear_sa_aliases(cur, imported_local_names(sub))
            if (
                isinstance(sub, ast.ImportFrom)
                and any(a.name == "*" for a in sub.names)
                and (sub.module or "") != "alembic.op"
            ):
                clear_sa_aliases(cur)
            cur.update(import_aliases(sub))
            continue
        if isinstance(sub, ast.Return):
            snap = dict(cur)
            clear_sa_aliases(snap, mutated_names([sub], include_calls=False))
            drop_sa_attr_and_star([sub], snap)
            out[sub] = sa_refs(snap)
            continue
        if isinstance(sub, (ast.Try, ast.TryStar)):
            _collect_return_sa_refs(sub.body, cur, out)
            post = dict(cur)
            clear_sa_aliases(post, mutated_names(sub.body, include_calls=False))
            drop_sa_attr_and_star(sub.body, post)
            h_names = {h.name for h in sub.handlers if h.name}
            for block, h_nm in [
                *((h.body, h.name) for h in sub.handlers),
                (sub.orelse, None),
            ]:
                if block:
                    b_cur = dict(post)
                    if h_nm:
                        clear_sa_aliases(b_cur, (h_nm,))
                    _collect_return_sa_refs(block, b_cur, out)
            if sub.finalbody:
                pre_fin = [
                    s
                    for blk in child_stmt_blocks(sub)
                    if blk is not sub.finalbody
                    for s in blk
                ]
                fin_cur = dict(cur)
                clear_sa_aliases(
                    fin_cur, mutated_names(pre_fin, include_calls=False) | h_names
                )
                drop_sa_attr_and_star(pre_fin, fin_cur)
                _collect_return_sa_refs(sub.finalbody, fin_cur, out)
        else:
            block_cur = dict(cur)
            if entry := compound_entry_bound_names(sub):
                clear_sa_aliases(block_cur, entry)
            if isinstance(sub, (ast.For, ast.AsyncFor, ast.While)):
                loop_cur = dict(block_cur)
                clear_sa_aliases(loop_cur, mutated_names(sub.body, include_calls=False))
                drop_sa_attr_and_star(sub.body, loop_cur)
                _collect_return_sa_refs(sub.body, loop_cur, out)
                if sub.orelse:
                    _collect_return_sa_refs(sub.orelse, loop_cur, out)
            else:
                for block in child_stmt_blocks(sub):
                    _collect_return_sa_refs(block, block_cur, out)
        pre = dict(cur)
        clear_sa_aliases(cur, mutated_names([sub], include_calls=False))
        drop_sa_attr_and_star([sub], cur)
        if isinstance(sub, (ast.Assign, ast.AnnAssign)) and sub.value is not None:
            tgts = sub.targets if isinstance(sub, ast.Assign) else [sub.target]
            prov = sa_expr_provenance(sub.value, cur) or (
                sa_expr_provenance(sub.value, pre)
                if isinstance(sub.value, ast.Name)
                and any(isinstance(t, ast.Name) and t.id == sub.value.id for t in tgts)
                else None
            )
            if prov is not None:
                val_str = "sqlalchemy" if prov == SA_MOD_PREFIX else "text"
                for tgt in tgts:
                    if isinstance(tgt, ast.Name):
                        cur[f"{prov}{tgt.id}"] = val_str


def helper_return_sa_refs(
    stmt: ast.FunctionDef | ast.AsyncFunctionDef,
    base_aliases: dict[str, str],
    args: frozenset[str],
) -> dict[ast.Return, frozenset[str]]:
    """Return trusted SQLAlchemy `text` helper keys active at each `Return`."""
    if SA_DISABLED_KEY in base_aliases:
        return {}
    scoped = {k: base_aliases[k] for k in sa_refs(base_aliases, args)}
    out: dict[ast.Return, frozenset[str]] = {}
    _collect_return_sa_refs(stmt.body, scoped, out)
    return out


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


_MUTATED_CACHE: WeakKeyDictionary[
    ast.stmt,
    tuple[frozenset[str], frozenset[str], frozenset[str], frozenset[str]],
] = WeakKeyDictionary()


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
                record_target_names(target, no_calls, direct, non_sa)
        elif isinstance(cur, (ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor)):
            record_target_names(cur.target, no_calls, direct, non_sa)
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
        append_ast_children(cur, stack, AST_LEAF_NODES)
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
                for tgt in iter_write_leaf_targets(write_targets_of(node)):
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
    stack: list[ast.stmt] = list(stmts)
    while stack:
        sub = stack.pop()
        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if (
            isinstance(sub, ast.ImportFrom)
            and (sub.module or "") != "alembic.op"
            and any(a.name == "*" for a in sub.names)
        ):
            return INTROSPECT_CALLS
        for block in child_stmt_blocks(sub):
            stack.extend(block)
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
            if (
                isinstance(sub, ast.ImportFrom)
                and any(a.name == "*" for a in sub.names)
                and (sub.module or "") != "alembic.op"
            ):
                clear_sa_aliases(imported)
            else:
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


def copy_fn_fx_aliases(
    src: dict[str, str], src_name: str, dst: dict[str, str], dst_name: str
) -> None:
    """Propagate side-effect helper identity keys from `src_name` to `dst_name`."""
    pfx = f"{FN_FX_PREFIX}{src_name}:"
    for key, val in list(src.items()):
        if key.startswith(pfx):
            dst[f"{FN_FX_PREFIX}{dst_name}:{key[len(pfx) :]}"] = val


def reroot_attr_key(key: str, old_root: str, new_root: str) -> str:
    """Rewrite an `attr:`, `attr*:`, or `anyattr:` key from `old_root` to `new_root`."""
    prefix, rest = key.split(":", 1)
    if key.startswith(ANY_ATTR_PREFIX):
        return f"{ANY_ATTR_PREFIX}{new_root}"
    if rest.startswith(f"{old_root}."):
        return f"{prefix}:{new_root}.{rest[len(old_root) + 1 :]}"
    if rest.startswith(f"{old_root}["):
        return f"{prefix}:{new_root}{rest[len(old_root) :]}"
    return key


def reroot_attr_aliases(
    aliases: dict[str, str],
    src_name: str,
    dst_name: str,
    src_aliases: dict[str, str] | None = None,
) -> None:
    """Copy attribute sink bindings from `src_name` to `dst_name` on alias rebind."""
    src = aliases if src_aliases is None else src_aliases
    for old_p, new_p in zip(
        attr_prefixes(src_name), attr_prefixes(dst_name), strict=True
    ):
        for key, val in list(src.items()):
            if key.startswith(old_p):
                merge_aliases(aliases, {new_p + key[len(old_p) :]: val})
    if (any_val := src.get(f"{ANY_ATTR_PREFIX}{src_name}")) is not None:
        merge_aliases(aliases, {f"{ANY_ATTR_PREFIX}{dst_name}": any_val})


def bind_delete_or_import(
    stmt: ast.Delete | ast.Import | ast.ImportFrom, env: SqlEnv, aliases: dict[str, str]
) -> None:
    """Update SQL and alias bindings for `del` and `import` statements."""
    if isinstance(stmt, ast.Delete):
        for target in stmt.targets:
            drop_names(env, target_names(target))
            drop_sa_target_attr(target, aliases)
            for name in target_names(target):
                clear_alias_name(aliases, name)
    else:
        for name in imported_local_names(stmt):
            env.pop(name, None)
            clear_alias_name(aliases, name)
        if (
            isinstance(stmt, ast.ImportFrom)
            and any(a.name == "*" for a in stmt.names)
            and (stmt.module or "") != "alembic.op"
        ):
            env.clear()
            clear_sa_aliases(aliases)
        aliases.update(import_aliases(stmt))


def fn_scope_sets(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    globals_: set[str],
    nonlocals_: set[str],
) -> tuple[set[str], set[str], set[str]]:
    """Return `(local_only, param_roots, direct_only)` for side-effect analysis."""
    shared = globals_ | nonlocals_
    local_only = mutated_names(fn.body, include_calls=False) - shared
    direct_only = direct_name_rebounds(fn.body) - shared
    return local_only, arg_names(fn.args) - direct_only, direct_only


def eval_scoped_sql(
    node: ast.AST,
    env: SqlEnv,
    aliases: dict[str, str],
    shadows: frozenset[str],
    sa_mask: frozenset[str] = frozenset(),
    call_overrides: dict[int, SqlVal | None] | None = None,
    sa_text_ok: bool | None = None,
) -> SqlVal | None:
    """Evaluate `node` after filtering `shadows` out of `env` and SA provenance."""
    masked_env = {k: v for k, v in env.items() if k not in shadows} if shadows else env
    return eval_sql_expr(
        node,
        masked_env,
        sa_refs(aliases, shadows | sa_mask),
        call_overrides,
        sa_text_ok,
    )
