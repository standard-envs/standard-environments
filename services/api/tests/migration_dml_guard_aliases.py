"""Sink, attribute, dict-key, and SQLAlchemy `text` alias tracking for DML guard."""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator, Sequence
from weakref import WeakKeyDictionary

from migration_dml_guard_sa import (
    SA_DISABLED_KEY,
    SA_MOD_PREFIX,
    SA_TEXT_PREFIX,
    attr_root_name,
    child_stmt_blocks,
    clear_sa_aliases,
    decl_names,
    drop_sa_attr_and_star,
    drop_sa_target_attr,
    import_aliases,
    imported_local_names,
    iter_def_scopes,
    subscript_root_name,
    target_names,
)
from migration_dml_guard_sql import (
    ALWAYS_BOUNDED_METHODS,
    CHECKED_METHODS,
    helper_direct_returns,
)

KEY_ALIAS_PREFIX = "keys:"
FRESH_PREFIX = "fresh:"
ANY_ATTR_PREFIX = "anyattr:"
SINK_RET_PREFIX = "ret:"


def is_plain_seq_pair(lhs: ast.AST | None, rhs: ast.AST | None) -> bool:
    """True when `lhs` and `rhs` are equal-length non-starred tuple/list nodes."""
    return (
        isinstance(lhs, (ast.Tuple, ast.List))
        and isinstance(rhs, (ast.Tuple, ast.List))
        and len(lhs.elts) == len(rhs.elts)
        and not any(isinstance(e, ast.Starred) for e in (*lhs.elts, *rhs.elts))
    )


def combine_sink_methods(first: str | None, second: str | None) -> str | None:
    """Preserve strongest DB sink marker requirement across alternatives."""
    if first is None:
        return second
    if second is None:
        return first
    if first in ALWAYS_BOUNDED_METHODS or second in ALWAYS_BOUNDED_METHODS:
        return "bulk_insert"
    return first if first == second else "execute"


def _norm_attr_expr(node: ast.AST) -> str:
    """Normalize subscript slices to `[*]` along an attribute receiver chain."""
    if isinstance(node, ast.Attribute):
        return f"{_norm_attr_expr(node.value)}.{node.attr}"
    if isinstance(node, ast.Subscript):
        return f"{_norm_attr_expr(node.value)}[*]"
    return ast.unparse(node)


def _has_dynamic_subscript(node: ast.AST) -> bool:
    """True when an attribute receiver chain indexes with a non-constant slice."""
    cur: ast.AST = node
    while isinstance(cur, (ast.Attribute, ast.Subscript)):
        if isinstance(cur, ast.Subscript) and not isinstance(cur.slice, ast.Constant):
            return True
        cur = cur.value
    return False


def attr_alias_key(node: ast.Attribute) -> str:
    """Return receiver alias key (path, `attr*:...`, or `attr:.<attr>` fallback)."""
    if attr_root_name(node) is None:
        return f"attr:.{node.attr}"
    if _has_dynamic_subscript(node):
        return f"attr*:{_norm_attr_expr(node)}"
    return f"attr:{ast.unparse(node)}"


def attr_key_root(key: str) -> str | None:
    """Return base receiver variable name from an `attr:` or `attr*:` key."""
    body = key.split(":", 1)[1]
    if body.startswith("."):
        return None
    return body.split("[", 1)[0].split(".", 1)[0]


def _attr_lookup_method(node: ast.Attribute, aliases: dict[str, str]) -> str | None:
    """Resolve exact, opaque, subscript-wildcard, anyattr, and non-fresh attrs."""
    exact_key = attr_alias_key(node)
    root = attr_root_name(node)
    combined = combine_sink_methods(
        aliases.get(exact_key), aliases.get(f"attr:.{node.attr}")
    )
    if root is None:
        combined = combine_sink_methods(combined, aliases.get(f"{ANY_ATTR_PREFIX}."))
        attr_suffix = f".{node.attr}"
        for key, method in aliases.items():
            if (
                key.startswith(("attr:", "attr*:")) and key.endswith(attr_suffix)
            ) or key.startswith(ANY_ATTR_PREFIX):
                combined = combine_sink_methods(combined, method)
        return combined
    combined = combine_sink_methods(combined, aliases.get(f"{ANY_ATTR_PREFIX}{root}"))
    pat_suffix = _norm_attr_expr(node)
    combined = combine_sink_methods(combined, aliases.get(f"attr*:{pat_suffix}"))
    if _has_dynamic_subscript(node):
        prefix = f"attr:{root}"
        for key, method in aliases.items():
            if key.startswith(prefix) and "[" in key:
                try:
                    parsed = ast.parse(key[5:], mode="eval").body
                except SyntaxError:
                    continue
                if _norm_attr_expr(parsed) == pat_suffix:
                    combined = combine_sink_methods(combined, method)
    if f"{FRESH_PREFIX}{root}" not in aliases:
        attr_suffix = f".{node.attr}"
        for key, method in aliases.items():
            if key.startswith(("attr:", "attr*:")) and key.endswith(attr_suffix):
                stored_root = attr_key_root(key)
                if (
                    stored_root is not None
                    and f"{FRESH_PREFIX}{stored_root}" not in aliases
                ):
                    combined = combine_sink_methods(combined, method)
            elif key.startswith(ANY_ATTR_PREFIX):
                stored_root = key.split(":", 1)[1]
                if f"{FRESH_PREFIX}{stored_root}" not in aliases:
                    combined = combine_sink_methods(combined, method)
    return combined


def _getattr_method(attr: ast.AST) -> str | None:
    """Resolve `getattr`/`__getattribute__` attr arg to method or fail closed."""
    if isinstance(attr, ast.Constant) and isinstance(attr.value, str):
        return attr.value if attr.value in CHECKED_METHODS else None
    return "execute"


def exec_alias_method(node: ast.AST, aliases: dict[str, str]) -> str | None:
    """Return checked DB method name when `node` names, aliases, or reflects one."""
    if isinstance(node, ast.Attribute):
        if node.attr == "__call__":
            return combine_sink_methods(
                _attr_lookup_method(node, aliases),
                exec_alias_method(node.value, aliases),
            )
        if node.attr in CHECKED_METHODS:
            return node.attr
        return _attr_lookup_method(node, aliases)
    if isinstance(node, ast.Name) and node.id in aliases:
        return aliases[node.id]
    if isinstance(node, (ast.NamedExpr, ast.Starred, ast.Subscript)):
        return exec_alias_method(node.value, aliases)
    if isinstance(node, (ast.Tuple, ast.List, ast.Dict)):
        items = node.values if isinstance(node, ast.Dict) else node.elts
        combined: str | None = None
        for item in items:
            if item is not None:
                combined = combine_sink_methods(
                    combined, exec_alias_method(item, aliases)
                )
        return combined
    if isinstance(node, ast.IfExp):
        return combine_sink_methods(
            exec_alias_method(node.body, aliases),
            exec_alias_method(node.orelse, aliases),
        )
    if isinstance(node, ast.Call):
        fn = node.func
        if isinstance(fn, ast.Name) and fn.id == "getattr" and len(node.args) >= 2:
            return _getattr_method(node.args[1])
        if (
            isinstance(fn, ast.Attribute)
            and fn.attr in {"__getattribute__", "__getattr__"}
            and node.args
        ):
            return _getattr_method(node.args[0])
        if isinstance(fn, ast.Name) and f"{SINK_RET_PREFIX}{fn.id}" in aliases:
            return aliases[f"{SINK_RET_PREFIX}{fn.id}"]
        if isinstance(fn, ast.Lambda):
            lam_aliases = dict(aliases)
            for p in arg_names(fn.args):
                lam_aliases.pop(p, None)
            for p, d in param_default_pairs(fn.args):
                if dm := exec_alias_method(d, aliases):
                    lam_aliases[p] = dm
            return exec_alias_method(fn.body, lam_aliases)
        if isinstance(fn, ast.Attribute) and fn.attr in {"get", "pop", "setdefault"}:
            default_m = (
                exec_alias_method(node.args[1], aliases)
                if len(node.args) >= 2
                else None
            )
            return combine_sink_methods(exec_alias_method(fn.value, aliases), default_m)
    return None


def _attr_prefixes(target_prefix: str) -> tuple[str, ...]:
    """Return all exact/wildcard attribute key prefixes rooted at `target_prefix`."""
    return (
        f"attr:{target_prefix}.",
        f"attr:{target_prefix}[",
        f"attr*:{target_prefix}.",
        f"attr*:{target_prefix}[",
    )


def clear_attr_prefix(aliases: dict[str, str], target_prefix: str) -> None:
    """Drop attribute bindings anchored on `target_prefix` (name or subscript)."""
    prefixes = _attr_prefixes(target_prefix)
    for key in [k for k in aliases if k.startswith(prefixes)]:
        aliases.pop(key, None)


def clear_attr_and_sa(aliases: dict[str, str], name: str) -> None:
    """Drop attribute and SQLAlchemy text bindings anchored on receiver `name`."""
    clear_sa_aliases(aliases, (name,))
    clear_attr_prefix(aliases, name)


def clear_alias_name(aliases: dict[str, str], name: str) -> None:
    """Drop value, dict-key, fresh, return, attribute, and SA bindings for `name`."""
    aliases.pop(name, None)
    aliases.pop(f"{KEY_ALIAS_PREFIX}{name}", None)
    aliases.pop(f"{FRESH_PREFIX}{name}", None)
    aliases.pop(f"{SINK_RET_PREFIX}{name}", None)
    clear_attr_and_sa(aliases, name)


def dict_key_alias_method(node: ast.AST, aliases: dict[str, str]) -> str | None:
    """Return checked DB sink method yielded when iterating dictionary keys."""
    if isinstance(node, ast.Dict):
        combined: str | None = None
        for key, val in zip(node.keys, node.values, strict=True):
            key_method = (
                dict_key_alias_method(val, aliases)
                if key is None
                else exec_alias_method(key, aliases)
            )
            combined = combine_sink_methods(combined, key_method)
        return combined
    if isinstance(node, ast.Name):
        return aliases.get(f"{KEY_ALIAS_PREFIX}{node.id}")
    return None


def merge_aliases(dst: dict[str, str], src: dict[str, str]) -> None:
    """Keep all possible DB sink aliases across control-flow merges."""
    for name, method in src.items():
        if name.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX, FRESH_PREFIX, "meta:")):
            continue
        if name not in dst:
            dst[name] = method
        elif (merged := combine_sink_methods(dst[name], method)) is not None:
            dst[name] = merged


def set_name_alias(
    aliases: dict[str, str], key: str, method: str | None, clear: bool
) -> None:
    """Assign `aliases[key]` or clear it when `clear` is True."""
    if method is not None:
        aliases[key] = method
    elif clear:
        aliases.pop(key, None)


def merge_target_method(
    aliases: dict[str, str], target: ast.AST, method: str | None
) -> None:
    """Bind `method` across names, attributes, or subscripts in `target`."""
    if method is None:
        return
    stack: list[ast.AST] = [target]
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.Tuple, ast.List)):
            stack.extend(cur.elts)
        elif isinstance(cur, ast.Starred):
            stack.append(cur.value)
        elif isinstance(cur, ast.Name):
            merge_aliases(aliases, {cur.id: method})
        elif isinstance(cur, ast.Attribute):
            merge_aliases(aliases, {attr_alias_key(cur): method})
        elif isinstance(cur, ast.Subscript) and (root := subscript_root_name(cur)):
            merge_aliases(aliases, {root: method})


def merge_unpacked_later(
    target: ast.AST, rhs: ast.AST, aliases: dict[str, str], out: dict[str, str]
) -> None:
    """Propagate late sink aliases element-wise across matching unpack targets."""
    if (
        is_plain_seq_pair(target, rhs)
        and isinstance(target, (ast.Tuple, ast.List))
        and isinstance(rhs, (ast.Tuple, ast.List))
    ):
        for sub_t, sub_v in zip(target.elts, rhs.elts, strict=True):
            merge_unpacked_later(sub_t, sub_v, aliases, out)
        return
    if method := exec_alias_method(rhs, aliases):
        merge_target_method(out, target, method)
        merge_target_method(aliases, target, method)


def bind_for_aliases(
    target: ast.AST,
    iter_node: ast.AST,
    aliases: dict[str, str],
    eval_aliases: dict[str, str] | None = None,
) -> None:
    """Propagate DB sink aliases from static iterables or containers to `target`."""
    src = aliases if eval_aliases is None else eval_aliases
    if not isinstance(iter_node, (ast.Tuple, ast.List)):
        fn = iter_node.func if isinstance(iter_node, ast.Call) else None
        if (
            isinstance(fn, ast.Attribute)
            and isinstance(iter_node, ast.Call)
            and not (iter_node.args or iter_node.keywords)
            and fn.attr in {"keys", "values", "items"}
        ):
            key_m = (
                dict_key_alias_method(fn.value, src) if fn.attr != "values" else None
            )
            val_m = exec_alias_method(fn.value, src) if fn.attr != "keys" else None
            if (
                fn.attr == "items"
                and isinstance(target, (ast.Tuple, ast.List))
                and len(target.elts) == 2
                and not any(isinstance(e, ast.Starred) for e in target.elts)
            ):
                merge_target_method(aliases, target.elts[0], key_m)
                merge_target_method(aliases, target.elts[1], val_m)
                return
            merge_target_method(aliases, target, combine_sink_methods(key_m, val_m))
            return
        if isinstance(iter_node, ast.Dict):
            method = dict_key_alias_method(iter_node, src)
        else:
            method = dict_key_alias_method(iter_node, src) or exec_alias_method(
                iter_node, src
            )
        merge_target_method(aliases, target, method)
        return
    if (
        isinstance(target, (ast.Tuple, ast.List))
        and iter_node.elts
        and not any(isinstance(elt, ast.Starred) for elt in target.elts)
        and all(
            isinstance(row, (ast.Tuple, ast.List))
            and not any(isinstance(e, ast.Starred) for e in row.elts)
            and len(row.elts) == len(target.elts)
            for row in iter_node.elts
        )
    ):
        for col_idx, sub_target in enumerate(target.elts):
            col_nodes = [
                row.elts[col_idx]
                for row in iter_node.elts
                if isinstance(row, (ast.Tuple, ast.List))
            ]
            bind_for_aliases(sub_target, ast.Tuple(elts=col_nodes), aliases, src)
        return
    combined: str | None = None
    for elt in iter_node.elts:
        combined = combine_sink_methods(combined, exec_alias_method(elt, src))
    merge_target_method(aliases, target, combined)


_ISOLATED_CTOR_NAMES = frozenset({"SimpleNamespace", "dict", "list", "set", "tuple"})


def _is_known_fresh_ctor(func: ast.AST) -> bool:
    """True only for known side-effect-free fresh container constructors."""
    if isinstance(func, ast.Name):
        return func.id in _ISOLATED_CTOR_NAMES
    return (
        isinstance(func, ast.Attribute) and ast.unparse(func) == "types.SimpleNamespace"
    )


def is_isolated_fresh_call(
    node: ast.AST | None, aliases: dict[str, str], mutated: set[str]
) -> bool:
    """True when `node` constructs fresh containers from constants/fresh calls only."""
    if not isinstance(node, ast.Call) or not _is_known_fresh_ctor(node.func):
        return False
    stack: list[ast.AST] = [*node.args, *(kw.value for kw in node.keywords)]
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.Constant):
            continue
        if isinstance(cur, ast.Name):
            if (
                cur.id in mutated
                or cur.id in aliases
                or f"{FRESH_PREFIX}{cur.id}" in aliases
            ):
                return False
            continue
        if isinstance(cur, ast.Call) and _is_known_fresh_ctor(cur.func):
            stack.extend(cur.args)
            stack.extend(kw.value for kw in cur.keywords)
            continue
        if isinstance(cur, (ast.Tuple, ast.List, ast.Set)):
            stack.extend(cur.elts)
            continue
        if isinstance(cur, ast.Dict):
            stack.extend(k for k in cur.keys if k is not None)
            stack.extend(cur.values)
            continue
        return False
    return True


def _escaped_load_roots(expr: ast.AST) -> Iterable[str]:
    """Yield variable names loaded as values/args (skipping `x.attr` call chains)."""
    stack: list[ast.AST] = [expr]
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.Name) and isinstance(cur.ctx, ast.Load):
            yield cur.id
        elif isinstance(cur, ast.Call):
            if not isinstance(cur.func, ast.Attribute):
                stack.append(cur.func)
            elif (dict_tgt := _obj_dict_target(cur.func.value)) is not None:
                stack.append(dict_tgt)
            stack.extend(cur.args)
            stack.extend(kw.value for kw in cur.keywords)
        else:
            stack.extend(ast.iter_child_nodes(cur))


def invalidate_fresh_loads(
    stmt: ast.stmt, aliases: dict[str, str], mutated: set[str]
) -> None:
    """Drop `fresh:<name>` when `<name>` escapes or aliases another object."""
    if not any(k.startswith(FRESH_PREFIX) for k in aliases):
        return
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        for node in ast.walk(stmt):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                aliases.pop(f"{FRESH_PREFIX}{node.id}", None)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                for name in node.names:
                    aliases.pop(f"{FRESH_PREFIX}{name}", None)
        return
    if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None:
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        if not is_isolated_fresh_call(stmt.value, aliases, mutated):
            for tgt in targets:
                if (
                    isinstance(tgt, ast.Attribute)
                    and (root := attr_root_name(tgt)) is not None
                ):
                    aliases.pop(f"{FRESH_PREFIX}{root}", None)
        exprs: list[ast.AST] = [stmt.value]
    else:
        exprs = [stmt]
    for root_expr in exprs:
        for name in _escaped_load_roots(root_expr):
            aliases.pop(f"{FRESH_PREFIX}{name}", None)


def bind_class_attrs(
    cls_stmt: ast.ClassDef, cls_aliases: dict[str, str], dst: dict[str, str]
) -> None:
    """Record direct class-body attribute sinks (`class C: run = op.execute`)."""
    local_cls = dict(cls_aliases)
    for sub in cls_stmt.body:
        if isinstance(sub, (ast.Assign, ast.AnnAssign)) and sub.value is not None:
            targets = sub.targets if isinstance(sub, ast.Assign) else [sub.target]
            method = exec_alias_method(sub.value, local_cls)
            for tgt in targets:
                if isinstance(tgt, ast.Name):
                    set_name_alias(local_cls, tgt.id, method, clear=True)
                    if method is not None:
                        merge_aliases(dst, {f"attr:{cls_stmt.name}.{tgt.id}": method})


def copy_global_aliases(
    fn_aliases: dict[str, str], mod_aliases: dict[str, str], global_names: Iterable[str]
) -> None:
    """Restore module-level sink, attr, and SA aliases for `global` declarations."""
    for gname in global_names:
        sa_keys = (f"{SA_MOD_PREFIX}{gname}", f"{SA_TEXT_PREFIX}{gname}")
        direct_keys = (
            gname,
            f"{KEY_ALIAS_PREFIX}{gname}",
            f"{FRESH_PREFIX}{gname}",
            *sa_keys,
        )
        for direct in direct_keys:
            fn_aliases.pop(direct, None)
            if direct in mod_aliases:
                fn_aliases[direct] = mod_aliases[direct]
        clear_attr_prefix(fn_aliases, gname)
        prefixes = _attr_prefixes(gname)
        for key, val in mod_aliases.items():
            if key.startswith(prefixes):
                fn_aliases[key] = val


_MUTATING_METHODS = frozenset(
    {"append", "extend", "insert", "pop", "clear", "update"}
    | {"setdefault", "remove", "sort", "reverse", "add", "discard"}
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


def pattern_bound_names(pattern: ast.pattern) -> set[str]:
    """Return variable names bound by a structural `match` pattern."""
    names: set[str] = set()
    for node in ast.walk(pattern):
        if isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            names.add(node.rest)
    return names


_MUTATED_CACHE: WeakKeyDictionary[ast.stmt, tuple[frozenset[str], frozenset[str]]] = (
    WeakKeyDictionary()
)


def _stmt_mutated_pair(stmt: ast.stmt) -> tuple[frozenset[str], frozenset[str]]:
    """Return `(non_call_mutated, call_mutated)` for one statement."""
    cached = _MUTATED_CACHE.get(stmt)
    if cached is not None:
        return cached
    no_calls: set[str] = set()
    calls_only: set[str] = set()
    stack: list[ast.AST] = [stmt]
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            no_calls.add(cur.name)
            continue
        if isinstance(cur, (ast.Assign, ast.Delete)):
            for target in cur.targets:
                no_calls.update(target_names(target))
        elif isinstance(cur, (ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor)):
            no_calls.update(target_names(cur.target))
        elif isinstance(cur, (ast.With, ast.AsyncWith)):
            for item in cur.items:
                if item.optional_vars is not None:
                    no_calls.update(target_names(item.optional_vars))
        elif isinstance(cur, (ast.Import, ast.ImportFrom)):
            no_calls.update(imported_local_names(cur))
        elif isinstance(cur, ast.ExceptHandler) and cur.name:
            no_calls.add(cur.name)
        elif isinstance(cur, ast.NamedExpr):
            no_calls.add(cur.target.id)
        elif isinstance(cur, (ast.MatchAs, ast.MatchStar)) and cur.name:
            no_calls.add(cur.name)
        elif isinstance(cur, ast.MatchMapping) and cur.rest:
            no_calls.add(cur.rest)
        elif (mut_target := mutating_call_target(cur)) is not None:
            calls_only.add(mut_target)
        if isinstance(cur, (ast.Name, ast.Constant, ast.expr_context)):
            continue
        stack.extend(ast.iter_child_nodes(cur))
    pair = (frozenset(no_calls), frozenset(calls_only))
    _MUTATED_CACHE[stmt] = pair
    return pair


def mutated_names(nodes: Sequence[ast.stmt], *, include_calls: bool = True) -> set[str]:
    """Collect variable names rebound anywhere inside `nodes` in current scope."""
    mutated: set[str] = set()
    for stmt in nodes:
        no_calls, calls_only = _stmt_mutated_pair(stmt)
        mutated.update(no_calls)
        if include_calls:
            mutated.update(calls_only)
    return mutated


def copy_aliases_dropping_sa(
    aliases: dict[str, str],
    drop_names: Iterable[str],
    nodes: Sequence[ast.stmt] = (),
    drop_fresh: Iterable[str] = (),
) -> dict[str, str]:
    """Copy `aliases` and clear SA/fresh provenance for mutated/rebound names."""
    copied = dict(aliases)
    clear_sa_aliases(copied, drop_names)
    for name in drop_fresh:
        copied.pop(f"{FRESH_PREFIX}{name}", None)
    if nodes:
        drop_sa_attr_and_star(nodes, copied)
    return copied


def later_aliases(
    nodes: list[ast.stmt],
    base: dict[str, str],
    *,
    include_sa_imports: bool = False,
) -> dict[str, str]:
    """Collect DB sink aliases (and optional SA imports) assigned after a point."""
    if not nodes:
        return {}
    out: dict[str, str] = {}
    sa_out: dict[str, str] = {}
    aliases = dict(base)
    stack: list[tuple[ast.AST, bool]] = [(n, True) for n in reversed(nodes)]
    while stack:
        cur, is_top = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(cur, (ast.Assign, ast.AnnAssign)) and cur.value is not None:
            for target in cur.targets if isinstance(cur, ast.Assign) else [cur.target]:
                merge_unpacked_later(target, cur.value, aliases, out)
                clear_sa_aliases(sa_out, target_names(target))
                drop_sa_target_attr(target, sa_out)
        elif isinstance(cur, (ast.Delete, ast.AugAssign, ast.For, ast.AsyncFor)):
            targets = cur.targets if isinstance(cur, ast.Delete) else [cur.target]
            for target in targets:
                clear_sa_aliases(sa_out, target_names(target))
                drop_sa_target_attr(target, sa_out)
        elif isinstance(cur, ast.NamedExpr):
            if method := exec_alias_method(cur.value, aliases):
                merge_aliases(out, {cur.target.id: method})
                merge_aliases(aliases, {cur.target.id: method})
            clear_sa_aliases(sa_out, (cur.target.id,))
        elif isinstance(cur, (ast.Import, ast.ImportFrom)):
            imported = import_aliases(cur)
            merge_aliases(out, imported)
            merge_aliases(aliases, imported)
            clear_sa_aliases(sa_out, imported_local_names(cur))
            if (
                isinstance(cur, ast.ImportFrom)
                and any(a.name == "*" for a in cur.names)
                and (cur.module or "") != "alembic.op"
            ):
                clear_sa_aliases(sa_out)
            elif include_sa_imports and is_top and SA_DISABLED_KEY not in aliases:
                for k, v in imported.items():
                    if k.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX)):
                        sa_out[k] = v
        for child in reversed(list(ast.iter_child_nodes(cur))):
            stack.append((child, False))
    out.update(sa_out)
    return out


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
    clear_sa_aliases(sa_only, excluded_names)
    drop_sa_attr_and_star(later_stmts, sa_only)
    fn_aliases.update(sa_only)


def fn_sink_return(
    stmt: ast.FunctionDef | ast.AsyncFunctionDef, aliases: dict[str, str]
) -> str | None:
    """Return combined DB sink method returned by `stmt` when returns are sinks."""
    returns = helper_direct_returns(stmt)
    if not returns:
        return None
    combined: str | None = None
    for ret in returns:
        if ret.value is None:
            continue
        if method := exec_alias_method(ret.value, aliases):
            combined = combine_sink_methods(combined, method)
    return combined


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


def mutated_container_globals(tree: ast.AST) -> set[str]:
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
        local = (args | mutated_names(scope.body, include_calls=False)) - decl_names(
            scope, ast.Global, enabled=True
        )
        stmt_stack: list[ast.stmt] = list(scope.body)
        while stmt_stack:
            sub = stmt_stack.pop()
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for block in child_stmt_blocks(sub):
                stmt_stack.extend(block)
            for node in stmt_nodes(sub):
                if (
                    mut_target := mutating_call_target(node)
                ) is not None and mut_target not in local:
                    mutated.add(mut_target)
                elif isinstance(node, (ast.Assign, ast.Delete)):
                    for tgt in node.targets:
                        if (
                            isinstance(tgt, ast.Subscript)
                            and (root := subscript_root_name(tgt)) is not None
                            and root not in local
                        ):
                            mutated.add(root)
                elif (
                    isinstance(node, (ast.AnnAssign, ast.AugAssign))
                    and isinstance(node.target, ast.Subscript)
                    and (root := subscript_root_name(node.target)) is not None
                    and root not in local
                ):
                    mutated.add(root)
    return mutated


def _obj_dict_target(node: ast.AST) -> ast.expr | None:
    """Return `<obj>` when `node` is `<obj>.__dict__` or `vars(<obj>)`."""
    if isinstance(node, ast.Attribute) and node.attr == "__dict__":
        return node.value
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "vars"
        and node.args
    ):
        return node.args[0]
    return None


def _reroot_attr_aliases(aliases: dict[str, str], src_name: str, dst_name: str) -> None:
    """Copy attribute sink bindings from `src_name` to `dst_name` on alias rebind."""
    for old_p, new_p in zip(
        _attr_prefixes(src_name), _attr_prefixes(dst_name), strict=True
    ):
        for key, val in list(aliases.items()):
            if key.startswith(old_p):
                merge_aliases(aliases, {new_p + key[len(old_p) :]: val})
    if (any_val := aliases.get(f"{ANY_ATTR_PREFIX}{src_name}")) is not None:
        merge_aliases(aliases, {f"{ANY_ATTR_PREFIX}{dst_name}": any_val})


def assign_leaf_target(
    target: ast.AST,
    alias: str | None,
    key_alias: str | None,
    aliases: dict[str, str],
    src_aliases: dict[str, str],
    clear: bool,
    rhs: ast.AST | None = None,
) -> None:
    """Update sink and provenance bindings for one non-sequence assignment target."""
    if isinstance(target, ast.Name):
        if clear:
            rhs_loads = (
                {
                    sub.id
                    for sub in ast.walk(rhs)
                    if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load)
                }
                if rhs is not None
                else set()
            )
            if target.id in rhs_loads:
                clear_sa_aliases(aliases, (target.id,))
            else:
                aliases.pop(f"{ANY_ATTR_PREFIX}{target.id}", None)
                clear_attr_and_sa(aliases, target.id)
            for src_name in rhs_loads - {target.id}:
                _reroot_attr_aliases(aliases, src_name, target.id)
        set_name_alias(aliases, target.id, alias, clear)
        set_name_alias(aliases, f"{KEY_ALIAS_PREFIX}{target.id}", key_alias, clear)
    elif clear:
        if isinstance(target, ast.Attribute):
            drop_sa_target_attr(target, aliases)
            if attr_root_name(target) is None:
                if alias is not None:
                    merge_aliases(aliases, {attr_alias_key(target): alias})
            else:
                set_name_alias(aliases, attr_alias_key(target), alias, clear=True)
        elif isinstance(target, ast.Subscript):
            if (dict_obj := _obj_dict_target(target.value)) is not None:
                if isinstance(dict_obj, ast.Name):
                    aliases.pop(f"{FRESH_PREFIX}{dict_obj.id}", None)
                if alias is not None:
                    if isinstance(target.slice, ast.Constant) and isinstance(
                        target.slice.value, str
                    ):
                        synth = ast.Attribute(
                            value=dict_obj, attr=target.slice.value, ctx=ast.Store()
                        )
                        merge_aliases(aliases, {attr_alias_key(synth): alias})
                    else:
                        any_key = (
                            f"{ANY_ATTR_PREFIX}{dict_obj.id}"
                            if isinstance(dict_obj, ast.Name)
                            else f"{ANY_ATTR_PREFIX}."
                        )
                        merge_aliases(aliases, {any_key: alias})
            elif (root_name := subscript_root_name(target)) is not None:
                clear_attr_prefix(aliases, ast.unparse(target))
                if alias is not None:
                    merge_aliases(aliases, {root_name: alias})
                if (key_m := exec_alias_method(target.slice, src_aliases)) is not None:
                    merge_aliases(aliases, {f"{KEY_ALIAS_PREFIX}{root_name}": key_m})


def assign_leaf_into_aliases(
    target: ast.AST,
    alias: str | None,
    key_alias: str | None,
    aliases: dict[str, str],
    src_aliases: dict[str, str],
    rhs: ast.AST | None = None,
) -> None:
    """Walk nested unpack targets, merging subscript roots rather than clearing."""
    stack: list[ast.AST] = [target]
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.Tuple, ast.List)):
            stack.extend(cur.elts)
        elif isinstance(cur, ast.Starred):
            stack.append(cur.value)
        else:
            assign_leaf_target(
                cur, alias, key_alias, aliases, src_aliases, clear=True, rhs=rhs
            )


_LamScope = tuple[frozenset[str], tuple[tuple[str, ast.AST], ...]]
INTROSPECT_CALLS = frozenset(
    {"hasattr", "isinstance", "issubclass", "callable", "repr", "str", "id", "type"}
)


def arg_names(args: ast.arguments) -> set[str]:
    """Return every parameter name declared on a function signature."""
    extra = {s.arg for s in (args.vararg, args.kwarg) if s is not None}
    return extra | {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}


def param_default_pairs(args: ast.arguments) -> Iterator[tuple[str, ast.AST]]:
    """Yield `(param_name, default_expr)` pairs declared on `args`."""
    pos = [*args.posonlyargs, *args.args]
    if args.defaults:
        for arg, default in zip(pos[-len(args.defaults) :], args.defaults, strict=True):
            yield arg.arg, default
    for arg, kw_default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        if kw_default is not None:
            yield arg.arg, kw_default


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
            for name in imported_local_names(sub):
                clear_sa_aliases(imported, (name,))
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


def stmt_nodes_scoped(
    node: ast.AST,
) -> Iterator[tuple[ast.AST, frozenset[str], tuple[_LamScope, ...]]]:
    """Yield `(node, shadowed_names, lambda_scopes)` within `node`."""
    stack: list[tuple[ast.AST, frozenset[str], tuple[_LamScope, ...]]] = [
        (node, frozenset(), ())
    ]
    while stack:
        current, shadows, lam_scopes = stack.pop()
        yield current, shadows, lam_scopes
        if isinstance(current, (ast.Name, ast.Constant, ast.expr_context)):
            continue
        if isinstance(current, ast.Lambda):
            for d in [*current.args.defaults, *current.args.kw_defaults]:
                if d is not None:
                    stack.append((d, shadows, lam_scopes))
            params = frozenset(arg_names(current.args))
            new_scope: _LamScope = (params, tuple(param_default_pairs(current.args)))
            stack.append((current.body, shadows | params, (*lam_scopes, new_scope)))
            continue
        if isinstance(
            current, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
        ):
            comp_shadows = set(shadows)
            for gen_idx, gen in enumerate(current.generators):
                gen_shadows = shadows if gen_idx == 0 else frozenset(comp_shadows)
                stack.append((gen.iter, gen_shadows, lam_scopes))
                comp_shadows.update(target_names(gen.target))
                for cond in gen.ifs:
                    stack.append((cond, frozenset(comp_shadows), lam_scopes))
            body_shadows = frozenset(comp_shadows)
            for child in ast.iter_child_nodes(current):
                if not isinstance(child, ast.comprehension):
                    stack.append((child, body_shadows, lam_scopes))
            continue
        for child in ast.iter_child_nodes(current):
            if isinstance(child, (ast.stmt, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            stack.append((child, shadows, lam_scopes))


def stmt_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Yield AST nodes owned directly by `node`, stopping at nested definitions."""
    return (child for child, _, _ in stmt_nodes_scoped(node))
