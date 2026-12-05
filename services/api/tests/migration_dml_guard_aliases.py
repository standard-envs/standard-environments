"""Sink, attribute, dict-key, and SQLAlchemy `text` alias tracking for DML guard."""

from __future__ import annotations

import ast
from collections.abc import Iterable, Sequence

from migration_dml_guard_sql import ALWAYS_BOUNDED_METHODS, CHECKED_METHODS

KEY_ALIAS_PREFIX = "keys:"
SA_MOD_PREFIX = "sa_mod:"
SA_TEXT_PREFIX = "sa_text:"
SA_DISABLED_KEY = "meta:sa_disabled"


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
            elif a.name == "sql":
                out[f"{SA_MOD_PREFIX}{a.asname or 'sql'}"] = "sqlalchemy"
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


def _attr_lookup_method(node: ast.Attribute, aliases: dict[str, str]) -> str | None:
    """Resolve exact, opaque-receiver, and subscript-wildcard attribute aliases."""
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


def clear_attr_prefix(aliases: dict[str, str], target_prefix: str) -> None:
    """Drop attribute bindings anchored on `target_prefix` (name or subscript)."""
    prefixes = (
        f"attr:{target_prefix}.",
        f"attr:{target_prefix}[",
        f"attr*:{target_prefix}.",
        f"attr*:{target_prefix}[",
    )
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
    """Drop value, dict-key, attribute, and SQLAlchemy text bindings for `name`."""
    aliases.pop(name, None)
    aliases.pop(f"{KEY_ALIAS_PREFIX}{name}", None)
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
        if name.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX)):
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


def setattr_sa_root(node: ast.AST) -> str | None:
    """Return `root` when `node` calls `setattr(root[.attr], 'text'|'sql'|dyn, ...)`."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "setattr"
        and len(node.args) >= 2
        and (
            not isinstance(node.args[1], ast.Constant)
            or node.args[1].value in {"text", "sql"}
        )
    ):
        arg0 = node.args[0]
        if isinstance(arg0, ast.Name):
            return arg0.id
        if isinstance(arg0, ast.Attribute):
            return attr_root_name(arg0)
    return None


def drop_sa_target_attr(target: ast.AST, aliases: dict[str, str]) -> None:
    """Drop SQLAlchemy provenance when `sa.text`/`sa.sql` or alias is patched."""
    if (
        isinstance(target, ast.Attribute)
        and target.attr in {"text", "sql"}
        and (root := attr_root_name(target)) is not None
        and (root in {"sqlalchemy", "sql"} or f"{SA_MOD_PREFIX}{root}" in aliases)
    ):
        clear_sa_aliases(aliases)


def drop_sa_attr_and_star(nodes: Sequence[ast.stmt], aliases: dict[str, str]) -> None:
    """Drop SQLAlchemy text provenance on `sa.text=`/`setattr` and `*` imports."""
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
        elif (sa_root := setattr_sa_root(cur)) is not None and (
            sa_root in {"sqlalchemy", "sql"} or f"{SA_MOD_PREFIX}{sa_root}" in aliases
        ):
            clear_sa_aliases(aliases)
        stack.extend(ast.iter_child_nodes(cur))


def is_sa_monkeypatched(tree: ast.Module) -> bool:
    """True when any `sqlalchemy` module/submod/alias has `.text`/`.sql` patched."""
    sa_roots: set[str] = {"sqlalchemy", "sql"}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for key in import_aliases(node):
                if key.startswith(SA_MOD_PREFIX):
                    sa_roots.add(key.split(":", 1)[1])
    for node in ast.walk(tree):
        if (sa_root := setattr_sa_root(node)) is not None and sa_root in sa_roots:
            return True
        if isinstance(node, (ast.Assign, ast.Delete, ast.AnnAssign, ast.AugAssign)):
            targets = (
                node.targets
                if isinstance(node, (ast.Assign, ast.Delete))
                else [node.target]
            )
            for tgt in targets:
                if (
                    isinstance(tgt, ast.Attribute)
                    and tgt.attr in {"text", "sql"}
                    and attr_root_name(tgt) in sa_roots
                ):
                    return True
    return False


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
