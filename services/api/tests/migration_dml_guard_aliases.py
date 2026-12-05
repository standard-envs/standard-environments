"""Sink, attribute, dict-key, and SQLAlchemy `text` alias tracking for DML guard."""

from __future__ import annotations

import ast
from collections.abc import Iterable, Sequence

from migration_dml_guard_sql import ALWAYS_BOUNDED_METHODS, CHECKED_METHODS

KEY_ALIAS_PREFIX = "keys:"
FRESH_PREFIX = "fresh:"
SA_MOD_PREFIX = "sa_mod:"
SA_TEXT_PREFIX = "sa_text:"
SA_DISABLED_KEY = "meta:sa_disabled"
DEFAULT_SA_ROOTS = frozenset({"sqlalchemy", "sql", "expression"})
_SA_PATCH_ATTRS = frozenset({"text", "sql", "expression"})


def target_names(target: ast.AST) -> set[str]:
    """Return variable names written directly or via subscript by `target`."""
    names: set[str] = set()
    stack = [target]
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.Name):
            names.add(cur.id)
        elif isinstance(cur, ast.Subscript) and (root := subscript_root_name(cur)):
            names.add(root)
        elif isinstance(cur, ast.Starred):
            stack.append(cur.value)
        elif isinstance(cur, (ast.Tuple, ast.List)):
            stack.extend(cur.elts)
    return names


def subscript_root_name(node: ast.AST) -> str | None:
    """Return base variable name for nested `obj[k]` subscript targets."""
    cur = node
    while isinstance(cur, ast.Subscript):
        cur = cur.value
    return cur.id if isinstance(cur, ast.Name) else None


def is_plain_seq_pair(lhs: ast.AST | None, rhs: ast.AST | None) -> bool:
    """True when `lhs` and `rhs` are equal-length non-starred tuple/list nodes."""
    return (
        isinstance(lhs, (ast.Tuple, ast.List))
        and isinstance(rhs, (ast.Tuple, ast.List))
        and len(lhs.elts) == len(rhs.elts)
        and not any(isinstance(e, ast.Starred) for e in (*lhs.elts, *rhs.elts))
    )


def imported_local_names(stmt: ast.Import | ast.ImportFrom) -> list[str]:
    """Return local names bound by an `import` or `from ... import ...` statement."""
    if isinstance(stmt, ast.Import):
        return [alias.asname or alias.name.split(".")[0] for alias in stmt.names]
    if any(alias.name == "*" for alias in stmt.names):
        return [*CHECKED_METHODS] if (stmt.module or "") == "alembic.op" else []
    return [alias.asname or alias.name for alias in stmt.names]


def import_aliases(stmt: ast.Import | ast.ImportFrom) -> dict[str, str]:
    """Return tracked `alembic.op` sinks and `sqlalchemy` text bindings from imports."""
    if isinstance(stmt, ast.Import):
        return {
            f"{SA_MOD_PREFIX}{a.asname or a.name.split('.')[0]}": "sqlalchemy"
            for a in stmt.names
            if a.name == "sqlalchemy" or a.name.startswith("sqlalchemy.")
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


def attr_root_name(node: ast.Attribute) -> str | None:
    """Return root `Name.id` of an attribute/subscript path, else None."""
    cur: ast.AST = node
    while isinstance(cur, (ast.Attribute, ast.Subscript)):
        cur = cur.value
    return cur.id if isinstance(cur, ast.Name) else None


def _attr_key_root(key: str) -> str | None:
    """Return base receiver variable name from an `attr:` or `attr*:` key."""
    body = key.split(":", 1)[1]
    if body.startswith("."):
        return None
    return body.split("[", 1)[0].split(".", 1)[0]


def _attr_lookup_method(node: ast.Attribute, aliases: dict[str, str]) -> str | None:
    """Resolve exact, opaque, subscript-wildcard, and non-fresh attr aliases."""
    exact_key = attr_alias_key(node)
    root = attr_root_name(node)
    combined = combine_sink_methods(
        aliases.get(exact_key), aliases.get(f"attr:.{node.attr}")
    )
    if root is None:
        attr_suffix = f".{node.attr}"
        for key, method in aliases.items():
            if key.startswith(("attr:", "attr*:")) and key.endswith(attr_suffix):
                combined = combine_sink_methods(combined, method)
        return combined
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
                stored_root = _attr_key_root(key)
                if (
                    stored_root is not None
                    and f"{FRESH_PREFIX}{stored_root}" not in aliases
                ):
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


def clear_sa_aliases(
    aliases: dict[str, str], names: Iterable[str] | None = None
) -> None:
    """Drop SQLAlchemy `sa_mod:`/`sa_text:` provenance for `names` or all keys."""
    if names is None:
        for key in [
            k for k in aliases if k.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX))
        ]:
            aliases.pop(key, None)
        return
    for name in names:
        aliases.pop(f"{SA_MOD_PREFIX}{name}", None)
        aliases.pop(f"{SA_TEXT_PREFIX}{name}", None)


def clear_attr_and_sa(aliases: dict[str, str], name: str) -> None:
    """Drop attribute and SQLAlchemy text bindings anchored on receiver `name`."""
    clear_sa_aliases(aliases, (name,))
    clear_attr_prefix(aliases, name)


def clear_alias_name(aliases: dict[str, str], name: str) -> None:
    """Drop value, dict-key, fresh, attribute, and SA text bindings for `name`."""
    aliases.pop(name, None)
    aliases.pop(f"{KEY_ALIAS_PREFIX}{name}", None)
    aliases.pop(f"{FRESH_PREFIX}{name}", None)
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
    """Bind `method` across all names in `target` when non-None."""
    if method is not None:
        merge_aliases(aliases, dict.fromkeys(target_names(target), method))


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
        for name in target_names(target):
            merge_aliases(out, {name: method})
            merge_aliases(aliases, {name: method})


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


def _sa_dict_expr(node: ast.AST, sa_mod_roots: set[str]) -> bool:
    """True for `<sa>.__dict__`, `vars(<sa>)`, or `sys.modules[...]`."""
    if _is_sys_modules_access(node):
        return True
    if (
        isinstance(node, ast.Attribute)
        and node.attr == "__dict__"
        and attr_root_name(node) in sa_mod_roots
    ):
        return True
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "vars"
        and bool(node.args)
        and _sa_target_obj_patched(node.args[0], sa_mod_roots)
    )


def setattr_sa_root(node: ast.AST) -> str | None:
    """Return `root` when `node` calls `setattr` or `__setattr__` on module/attr."""
    if not isinstance(node, ast.Call):
        return None
    target: ast.AST | None = None
    if isinstance(node.func, ast.Name) and node.func.id == "setattr" and node.args:
        target = node.args[0]
    elif (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "__setattr__"
        and node.args
    ):
        target = node.func.value
    if target is None:
        return None
    if _is_sys_modules_access(target):
        return "sqlalchemy"
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return attr_root_name(target)
    return None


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


def drop_sa_attr_and_star(nodes: Sequence[ast.stmt], aliases: dict[str, str]) -> None:
    """Drop SQLAlchemy text provenance on `sa.text=`/`setattr` and `*` imports."""
    sa_mod_roots = _sa_mod_roots(aliases)
    sa_text_roots = _sa_text_roots(aliases)
    stack: list[ast.AST] = list(nodes)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if (
            isinstance(cur, ast.ImportFrom)
            and any(a.name == "*" for a in cur.names)
            and (cur.module or "") != "alembic.op"
        ):
            clear_sa_aliases(aliases)
            return
        if isinstance(cur, (ast.Assign, ast.Delete)):
            for target in cur.targets:
                drop_sa_target_attr(target, aliases)
        elif isinstance(cur, (ast.AnnAssign, ast.AugAssign)):
            drop_sa_target_attr(cur.target, aliases)
        elif (
            (sa_root := setattr_sa_root(cur)) is not None
            and (sa_root in sa_mod_roots or sa_root in sa_text_roots)
            or (
                isinstance(cur, ast.Call)
                and isinstance(cur.func, ast.Attribute)
                and _sa_dict_expr(cur.func.value, sa_mod_roots)
            )
        ):
            clear_sa_aliases(aliases)
        stack.extend(ast.iter_child_nodes(cur))


def is_sa_monkeypatched(tree: ast.Module) -> bool:
    """True when `sqlalchemy` mod/submod/`text`/dict/`sys.modules` is patched."""
    sa_roots = set(DEFAULT_SA_ROOTS)
    sa_text_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for key in import_aliases(node):
                if key.startswith(SA_MOD_PREFIX):
                    sa_roots.add(key.split(":", 1)[1])
                elif key.startswith(SA_TEXT_PREFIX):
                    sa_text_roots.add(key.split(":", 1)[1])
    for node in ast.walk(tree):
        if (sa_root := setattr_sa_root(node)) is not None and (
            sa_root in sa_roots or sa_root in sa_text_roots
        ):
            return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and _sa_dict_expr(node.func.value, sa_roots)
        ):
            return True
        if isinstance(node, (ast.Assign, ast.Delete, ast.AnnAssign, ast.AugAssign)):
            targets = (
                node.targets
                if isinstance(node, (ast.Assign, ast.Delete))
                else [node.target]
            )
            for tgt in targets:
                if isinstance(tgt, ast.Attribute) and _sa_attr_chain_patched(
                    tgt, sa_roots, sa_text_roots
                ):
                    return True
                if isinstance(tgt, ast.Subscript) and (
                    _is_sys_modules_access(tgt) or _sa_dict_expr(tgt.value, sa_roots)
                ):
                    return True
    return False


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
    """True when `node` constructs fresh containers via known constructors only."""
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


def copy_global_aliases(
    fn_aliases: dict[str, str], mod_aliases: dict[str, str], global_names: Iterable[str]
) -> None:
    """Restore module-level sink and attribute aliases for `global` declarations."""
    for gname in global_names:
        fn_aliases.pop(gname, None)
        fn_aliases.pop(f"{KEY_ALIAS_PREFIX}{gname}", None)
        fn_aliases.pop(f"{FRESH_PREFIX}{gname}", None)
        clear_attr_prefix(fn_aliases, gname)
        for direct in (gname, f"{KEY_ALIAS_PREFIX}{gname}", f"{FRESH_PREFIX}{gname}"):
            if direct in mod_aliases:
                fn_aliases[direct] = mod_aliases[direct]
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


def mutated_names(nodes: Sequence[ast.stmt], *, include_calls: bool = True) -> set[str]:
    """Collect variable names rebound anywhere inside `nodes` in current scope."""
    mutated: set[str] = set()
    stack: list[ast.AST] = list(nodes)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            mutated.add(cur.name)
            continue
        if isinstance(cur, (ast.Assign, ast.Delete)):
            for target in cur.targets:
                mutated.update(target_names(target))
        elif isinstance(cur, (ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor)):
            mutated.update(target_names(cur.target))
        elif isinstance(cur, (ast.With, ast.AsyncWith)):
            for item in cur.items:
                if item.optional_vars is not None:
                    mutated.update(target_names(item.optional_vars))
        elif isinstance(cur, (ast.Import, ast.ImportFrom)):
            mutated.update(imported_local_names(cur))
        elif isinstance(cur, ast.ExceptHandler) and cur.name:
            mutated.add(cur.name)
        elif isinstance(cur, ast.NamedExpr):
            mutated.add(cur.target.id)
        elif isinstance(cur, (ast.MatchAs, ast.MatchStar)) and cur.name:
            mutated.add(cur.name)
        elif isinstance(cur, ast.MatchMapping) and cur.rest:
            mutated.add(cur.rest)
        elif include_calls and (mut_target := mutating_call_target(cur)) is not None:
            mutated.add(mut_target)
        stack.extend(ast.iter_child_nodes(cur))
    return mutated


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


def later_aliases(nodes: list[ast.stmt], base: dict[str, str]) -> dict[str, str]:
    """Collect DB sink aliases assigned after a closure in the same block."""
    out: dict[str, str] = {}
    aliases = dict(base)
    stack: list[ast.AST] = list(reversed(nodes))
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(cur, (ast.Assign, ast.AnnAssign)) and cur.value is not None:
            for target in cur.targets if isinstance(cur, ast.Assign) else [cur.target]:
                merge_unpacked_later(target, cur.value, aliases, out)
        elif isinstance(cur, ast.NamedExpr):
            if method := exec_alias_method(cur.value, aliases):
                merge_aliases(out, {cur.target.id: method})
                merge_aliases(aliases, {cur.target.id: method})
        elif isinstance(cur, (ast.Import, ast.ImportFrom)):
            imported = import_aliases(cur)
            merge_aliases(out, imported)
            merge_aliases(aliases, imported)
        for child in reversed(list(ast.iter_child_nodes(cur))):
            stack.append(child)
    return out


def decl_names(
    tree: ast.AST, *kinds: type[ast.Global | ast.Nonlocal], enabled: bool = True
) -> set[str]:
    """Return variable names declared via `global` / `nonlocal` inside `tree`."""
    if not enabled:
        return set()
    return {
        name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Global, ast.Nonlocal)) and isinstance(node, kinds)
        for name in node.names
    }


def assigned_global_names(
    tree: ast.AST, enabled: bool, *, include_calls: bool = True
) -> set[str]:
    """Return `global`-declared names mutated in their declaring function."""
    if not enabled:
        return set()
    assigned: set[str] = set()
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_globals = decl_names(fn, ast.Global, enabled=True)
            if fn_globals:
                assigned |= fn_globals & mutated_names(
                    fn.body, include_calls=include_calls
                )
    return assigned


def assign_leaf_target(
    target: ast.AST,
    alias: str | None,
    key_alias: str | None,
    aliases: dict[str, str],
    src_aliases: dict[str, str],
    clear: bool,
) -> None:
    """Update sink and provenance bindings for one non-sequence assignment target."""
    if isinstance(target, ast.Name):
        if clear:
            clear_attr_and_sa(aliases, target.id)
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
        elif isinstance(target, ast.Subscript) and (
            root_name := subscript_root_name(target)
        ):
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
            assign_leaf_target(cur, alias, key_alias, aliases, src_aliases, clear=True)
