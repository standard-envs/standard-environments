"""Sink, attribute, dict-key, and SQLAlchemy `text` alias tracking for DML guard."""

from __future__ import annotations

import ast
from collections.abc import Collection

import migration_dml_guard_ast as _ast
import migration_dml_guard_sa as _sa
from migration_dml_guard_sql import (
    ANY_ATTR_PREFIX,
    CHECKED_METHODS,
    FRESH_PREFIX,
    FRESH_SHADOW_PREFIX,
    KEY_ALIAS_PREFIX,
    SA_DISABLED_KEY,
    SA_MOD_PREFIX,
    SA_TEXT_PREFIX,
    SINK_RET_PREFIX,
    SUB_PARAM_PREFIX,
    SqlEnv,
    add_sql_vals,
    arg_names,
    attr_alias_key,
    attr_key_root,
    attr_prefixes,
    attr_root_name,
    clear_alias_name,
    clear_attr_and_sa,
    clear_attr_prefix,
    clear_sa_aliases,
    combine_sink_methods,
    drop_names,
    eval_sql_expr,
    flatten_sql_vals,
    helper_direct_nodes,
    imported_local_names,
    is_plain_seq_pair,
    merge_aliases,
    norm_attr_expr,
    obj_dict_target,
    param_default_pairs,
    set_name_alias,
    subscript_root_name,
    target_names,
)

ISOLATED_CTOR_NAMES = frozenset({"SimpleNamespace", "dict", "list", "set", "tuple"})
_ATTR_KEY_PREFIXES = ("attr:", "attr*:", ANY_ATTR_PREFIX)


def _attr_lookup_method(node: ast.Attribute, aliases: dict[str, str]) -> str | None:
    """Resolve exact, opaque, subscript-wildcard, anyattr, and non-fresh attrs."""
    if not any(k.startswith(_ATTR_KEY_PREFIXES) for k in aliases):
        return None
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
    pat_suffix = norm_attr_expr(node)
    combined = combine_sink_methods(combined, aliases.get(f"attr*:{pat_suffix}"))
    prefix = f"attr:{root}"
    if any(k.startswith(prefix) and "[" in k for k in aliases) and any(
        isinstance(sub, ast.Subscript) for sub in ast.walk(node)
    ):
        for key, method in aliases.items():
            if key.startswith(prefix) and "[" in key:
                try:
                    parsed = ast.parse(key[5:], mode="eval").body
                except SyntaxError:
                    continue
                if norm_attr_expr(parsed) == pat_suffix:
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


def _getattr_method(
    attr: ast.AST,
    receiver: ast.expr | None = None,
    aliases: dict[str, str] | None = None,
) -> str | None:
    """Resolve `getattr`/`__getattribute__`/dict attr lookup or fail closed."""
    if isinstance(attr, ast.Constant) and isinstance(attr.value, str):
        if attr.value in CHECKED_METHODS:
            return attr.value
        if receiver is not None and aliases is not None:
            synth = ast.Attribute(value=receiver, attr=attr.value, ctx=ast.Load())
            return _attr_lookup_method(synth, aliases)
        return None
    return "execute"


def _ret_lookup_method(node: ast.Attribute, aliases: dict[str, str]) -> str | None:
    """Resolve `C.runner` / `C().runner` / `c.runner` return sinks in `aliases`."""
    if not any(k.startswith(SINK_RET_PREFIX) for k in aliases):
        return None
    exact_ret = f"{SINK_RET_PREFIX}{ast.unparse(node)}"
    combined = combine_sink_methods(
        aliases.get(exact_ret), aliases.get(f"{SINK_RET_PREFIX}.{node.attr}")
    )
    root = attr_root_name(node)
    if root is None or f"{FRESH_PREFIX}{root}" not in aliases:
        suffix = f".{node.attr}"
        prefix_len = len(SINK_RET_PREFIX)
        for key, method in aliases.items():
            if key.startswith(SINK_RET_PREFIX) and key.endswith(suffix):
                stored_root = key[prefix_len:].split(".", 1)[0].split("[", 1)[0]
                if not stored_root or f"{FRESH_PREFIX}{stored_root}" not in aliases:
                    combined = combine_sink_methods(combined, method)
    return combined


def _comp_aliases(
    node: ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp,
    aliases: dict[str, str],
) -> dict[str, str]:
    """Bind comprehension generator targets sequentially onto a copy of `aliases`."""
    comp_a = dict(aliases)
    for gen in node.generators:
        iter_aliases = dict(comp_a)
        for name in target_names(gen.target):
            clear_alias_name(comp_a, name)
        bind_for_aliases(gen.target, gen.iter, comp_a, iter_aliases)
    return comp_a


def exec_alias_method(node: ast.AST, aliases: dict[str, str]) -> str | None:
    """Return checked DB method name when `node` names, aliases, or reflects one."""
    if isinstance(node, ast.Constant):
        return None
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
    if isinstance(node, ast.Subscript):
        if (dict_obj := obj_dict_target(node.value)) is not None:
            return _getattr_method(node.slice, dict_obj, aliases)
        return exec_alias_method(node.value, aliases)
    if isinstance(node, (ast.NamedExpr, ast.Starred)):
        return exec_alias_method(node.value, aliases)
    if isinstance(node, (ast.Tuple, ast.List, ast.Dict, ast.BoolOp)):
        items = node.values if isinstance(node, (ast.Dict, ast.BoolOp)) else node.elts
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
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
        comp_a = _comp_aliases(node, aliases)
        elem = node.value if isinstance(node, ast.DictComp) else node.elt
        return exec_alias_method(elem, comp_a)
    if isinstance(node, ast.BinOp) and isinstance(
        node.op, (ast.Add, ast.BitOr, ast.Mult)
    ):
        return combine_sink_methods(
            exec_alias_method(node.left, aliases),
            exec_alias_method(node.right, aliases),
        )
    if isinstance(node, ast.Call):
        fn = node.func
        if isinstance(fn, ast.Name) and fn.id == "getattr" and len(node.args) >= 2:
            return _getattr_method(node.args[1], node.args[0], aliases)
        if (
            isinstance(fn, ast.Attribute)
            and fn.attr in {"__getattribute__", "__getattr__"}
            and node.args
        ):
            return _getattr_method(node.args[0], fn.value, aliases)
        if isinstance(fn, ast.Name) and f"{SINK_RET_PREFIX}{fn.id}" in aliases:
            return aliases[f"{SINK_RET_PREFIX}{fn.id}"]
        if isinstance(fn, ast.Attribute) and (ret_m := _ret_lookup_method(fn, aliases)):
            return ret_m
        if (
            (isinstance(fn, ast.Name) and fn.id == "methodcaller")
            or (isinstance(fn, ast.Attribute) and fn.attr == "methodcaller")
        ) and node.args:
            return _getattr_method(node.args[0])
        if isinstance(fn, ast.Call):
            inner = fn.func
            if (
                (isinstance(inner, ast.Name) and inner.id == "attrgetter")
                or (isinstance(inner, ast.Attribute) and inner.attr == "attrgetter")
            ) and fn.args:
                recv = node.args[0] if node.args else None
                return _getattr_method(fn.args[0], recv, aliases)
        if isinstance(fn, ast.Lambda):
            return _lambda_sink_return(fn, aliases)
        if (
            isinstance(fn, ast.Name)
            and fn.id in {"list", "tuple", "set", "iter", "next"}
            and node.args
        ):
            nxt = (
                exec_alias_method(node.args[1], aliases)
                if fn.id == "next" and len(node.args) >= 2
                else None
            )
            return combine_sink_methods(exec_alias_method(node.args[0], aliases), nxt)
        if (
            isinstance(fn, ast.Attribute)
            and fn.attr in {"values", "copy"}
            and not node.args
        ):
            return exec_alias_method(fn.value, aliases)
        if isinstance(fn, ast.Attribute) and fn.attr == "keys" and not node.args:
            return dict_key_alias_method(fn.value, aliases)
        if isinstance(fn, ast.Attribute) and fn.attr in {"get", "pop", "setdefault"}:
            dflt = (
                exec_alias_method(node.args[1], aliases)
                if len(node.args) >= 2
                else None
            )
            return combine_sink_methods(exec_alias_method(fn.value, aliases), dflt)
    return None


def _lambda_sink_return(fn: ast.Lambda, aliases: dict[str, str]) -> str | None:
    """Return DB sink method returned by a `lambda` expression body."""
    lam_aliases = dict(aliases)
    for param in arg_names(fn.args):
        clear_alias_name(lam_aliases, param)
    for param, default in param_default_pairs(fn.args):
        if dm := exec_alias_method(default, aliases):
            lam_aliases[param] = dm
    return exec_alias_method(fn.body, lam_aliases)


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
    if isinstance(node, ast.DictComp):
        return exec_alias_method(node.key, _comp_aliases(node, aliases))
    if isinstance(node, ast.IfExp):
        return combine_sink_methods(
            dict_key_alias_method(node.body, aliases),
            dict_key_alias_method(node.orelse, aliases),
        )
    if isinstance(node, ast.BoolOp):
        combined_k: str | None = None
        for val in node.values:
            combined_k = combine_sink_methods(
                combined_k, dict_key_alias_method(val, aliases)
            )
        return combined_k
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return combine_sink_methods(
            dict_key_alias_method(node.left, aliases),
            dict_key_alias_method(node.right, aliases),
        )
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "copy"
        and not node.args
    ):
        return dict_key_alias_method(node.func.value, aliases)
    return None


def merge_target_method(
    aliases: dict[str, str], target: ast.AST, method: str | None
) -> None:
    """Bind `method` across names, attributes, or subscripts in `target`."""
    if method is None:
        return
    stack: list[ast.AST] = [target]
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.Tuple | ast.List):
            stack.extend(cur.elts)
        elif isinstance(cur, ast.Dict):
            stack.extend(cur.values)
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
    if (
        isinstance(rhs, ast.Lambda)
        and isinstance(target, ast.Name)
        and (lam_ret := _lambda_sink_return(rhs, aliases)) is not None
    ):
        merge_aliases(out, {f"{SINK_RET_PREFIX}{target.id}": lam_ret})
        merge_aliases(aliases, {f"{SINK_RET_PREFIX}{target.id}": lam_ret})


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


def _is_known_fresh_ctor(func: ast.AST, aliases: dict[str, str]) -> bool:
    """True only for unshadowed side-effect-free fresh container constructors."""
    if SA_DISABLED_KEY in aliases:
        return False
    if isinstance(func, ast.Name):
        return (
            func.id in ISOLATED_CTOR_NAMES
            and f"{FRESH_SHADOW_PREFIX}{func.id}" not in aliases
        )
    return (
        isinstance(func, ast.Attribute)
        and ast.unparse(func) == "types.SimpleNamespace"
        and f"{FRESH_SHADOW_PREFIX}types" not in aliases
    )


def is_isolated_fresh_call(
    node: ast.AST | None, aliases: dict[str, str], mutated: set[str]
) -> bool:
    """True when `node` constructs fresh containers from constants/fresh calls only."""
    if not isinstance(node, ast.Call) or not _is_known_fresh_ctor(node.func, aliases):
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
        if isinstance(cur, ast.Call) and _is_known_fresh_ctor(cur.func, aliases):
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
    discard_call = _ast.stmt_discard_attr_call(stmt)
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
        exprs.extend(
            sub for t in targets for sub in ast.walk(t) if isinstance(sub, ast.Call)
        )
    else:
        exprs = [stmt]
    for root_expr in exprs:
        for name in _ast.escaped_load_roots(root_expr, discard_call, obj_dict_target):
            aliases.pop(f"{FRESH_PREFIX}{name}", None)


def bind_class_attrs(
    cls_stmt: ast.ClassDef, cls_aliases: dict[str, str], dst: dict[str, str]
) -> None:
    """Record direct class-body attribute, property, and `__getattr__` sinks."""
    prop_names = {
        s.name
        for s in cls_stmt.body
        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(
            (isinstance(d, ast.Name) and d.id == "property")
            or (isinstance(d, ast.Attribute) and d.attr == "property")
            for d in s.decorator_list
        )
    }
    bound = later_aliases(cls_stmt.body, cls_aliases)
    for name, method in bound.items():
        if ":" not in name:
            merge_aliases(dst, {f"attr:{cls_stmt.name}.{name}": method})
        elif name.startswith(SINK_RET_PREFIX):
            attr_name = name.split(":", 1)[1]
            merge_aliases(
                dst, {f"{SINK_RET_PREFIX}{cls_stmt.name}.{attr_name}": method}
            )
            if attr_name in prop_names:
                merge_aliases(dst, {f"attr:{cls_stmt.name}.{attr_name}": method})
            elif attr_name in {"__getattr__", "__getattribute__"}:
                merge_aliases(dst, {f"{ANY_ATTR_PREFIX}{cls_stmt.name}": method})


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
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if is_top and cur.name not in {"upgrade", "downgrade"}:
                body_a = dict(aliases)
                merge_aliases(body_a, later_aliases(cur.body, body_a))
                if ret_m := fn_sink_return(cur, body_a):
                    merge_aliases(out, {f"{SINK_RET_PREFIX}{cur.name}": ret_m})
                    merge_aliases(aliases, {f"{SINK_RET_PREFIX}{cur.name}": ret_m})
            continue
        if isinstance(cur, ast.ClassDef):
            if is_top:
                bind_class_attrs(cur, aliases, out)
                bind_class_attrs(cur, aliases, aliases)
            continue
        if isinstance(cur, (ast.Assign, ast.AnnAssign)) and cur.value is not None:
            for target in cur.targets if isinstance(cur, ast.Assign) else [cur.target]:
                merge_unpacked_later(target, cur.value, aliases, out)
                clear_sa_aliases(sa_out, target_names(target))
                _sa.drop_sa_target_attr(target, sa_out)
        elif isinstance(cur, (ast.For, ast.AsyncFor)):
            bind_for_aliases(cur.target, cur.iter, out, aliases)
            bind_for_aliases(cur.target, cur.iter, aliases, aliases)
            for target in [cur.target]:
                clear_sa_aliases(sa_out, target_names(target))
                _sa.drop_sa_target_attr(target, sa_out)
        elif isinstance(cur, (ast.Delete, ast.AugAssign)):
            targets = cur.targets if isinstance(cur, ast.Delete) else [cur.target]
            for target in targets:
                clear_sa_aliases(sa_out, target_names(target))
                _sa.drop_sa_target_attr(target, sa_out)
        elif isinstance(cur, ast.NamedExpr):
            if method := exec_alias_method(cur.value, aliases):
                merge_aliases(out, {cur.target.id: method})
                merge_aliases(aliases, {cur.target.id: method})
            clear_sa_aliases(sa_out, (cur.target.id,))
        elif isinstance(cur, (ast.Import, ast.ImportFrom)):
            imported = _sa.import_aliases(cur)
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
        if not isinstance(cur, _ast.AST_LEAF_NODES):
            for field in reversed(cur._fields):
                val = getattr(cur, field)
                vals = (
                    (val,)
                    if isinstance(val, ast.AST)
                    else reversed(val)
                    if isinstance(val, list)
                    else ()
                )
                for child in vals:
                    if isinstance(child, ast.AST) and not isinstance(
                        child, _ast.AST_LEAF_NODES
                    ):
                        stack.append((child, False))
    out.update(sa_out)
    return out


def fn_sink_return(
    stmt: ast.FunctionDef | ast.AsyncFunctionDef, aliases: dict[str, str]
) -> str | None:
    """Return combined DB sink method returned or yielded by `stmt`."""
    combined: str | None = None
    for exit_node in helper_direct_nodes(stmt, include_yields=True):
        if exit_node.value is not None and (
            method := exec_alias_method(exit_node.value, aliases)
        ):
            combined = combine_sink_methods(combined, method)
    return combined


def _reroot_attr_aliases(aliases: dict[str, str], src_name: str, dst_name: str) -> None:
    """Copy attribute sink bindings from `src_name` to `dst_name` on alias rebind."""
    for old_p, new_p in zip(
        attr_prefixes(src_name), attr_prefixes(dst_name), strict=True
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
        sa_prov = (
            None
            if SA_DISABLED_KEY in aliases
            else _sa.sa_expr_provenance(rhs, src_aliases)
        )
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
        if sa_prov == SA_MOD_PREFIX:
            aliases[f"{SA_MOD_PREFIX}{target.id}"] = "sqlalchemy"
        elif sa_prov == SA_TEXT_PREFIX:
            aliases[f"{SA_TEXT_PREFIX}{target.id}"] = "text"
        set_name_alias(aliases, target.id, alias, clear)
        set_name_alias(aliases, f"{KEY_ALIAS_PREFIX}{target.id}", key_alias, clear)
        lam_ret = (
            _lambda_sink_return(rhs, src_aliases)
            if isinstance(rhs, ast.Lambda)
            else None
        )
        set_name_alias(aliases, f"{SINK_RET_PREFIX}{target.id}", lam_ret, clear)
    elif clear:
        if isinstance(target, ast.Attribute):
            _sa.drop_sa_target_attr(target, aliases)
            if attr_root_name(target) is None:
                if alias is not None:
                    merge_aliases(aliases, {attr_alias_key(target): alias})
            else:
                set_name_alias(aliases, attr_alias_key(target), alias, clear=True)
        elif isinstance(target, ast.Subscript):
            if (dict_obj := obj_dict_target(target.value)) is not None:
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
        if isinstance(cur, ast.Tuple | ast.List):
            stack.extend(cur.elts)
        elif isinstance(cur, ast.Dict):
            stack.extend(cur.values)
        elif isinstance(cur, ast.Starred):
            stack.append(cur.value)
        else:
            assign_leaf_target(
                cur, alias, key_alias, aliases, src_aliases, clear=True, rhs=rhs
            )


def invalidate_after_compound(
    stmt: ast.stmt, env: SqlEnv, aliases: dict[str, str]
) -> None:
    """Drop stale SQL values and conditional SQLAlchemy provenance after a block."""
    drop_names(env, _sa.mutated_names([stmt]))
    sa_mutated = _sa.mutated_names([stmt], include_calls=False)
    clear_sa_aliases(aliases, sa_mutated)
    for name in sa_mutated:
        aliases.pop(f"{FRESH_PREFIX}{name}", None)
    _sa.drop_sa_attr_and_star([stmt], aliases)


def checked_call_method(
    call: ast.Call,
    aliases: dict[str, str],
    shadowed_introspect: frozenset[str] = frozenset(),
) -> str | None:
    """Return checked DB method called directly, aliased, or escaped as an arg."""
    method = exec_alias_method(call.func, aliases)
    if method is None and isinstance(call.func, ast.Call):
        mc = call.func.func
        if (
            (isinstance(mc, ast.Name) and mc.id == "methodcaller")
            or (isinstance(mc, ast.Attribute) and mc.attr == "methodcaller")
        ) and call.func.args:
            recv = call.args[0] if call.args else None
            method = _getattr_method(call.func.args[0], recv, aliases)
    if method in {"scalar", "scalars"} and not call.args and not call.keywords:
        return None
    if method is not None:
        return method
    if (
        isinstance(call.func, ast.Name)
        and call.func.id in _ast.INTROSPECT_CALLS
        and call.func.id not in shadowed_introspect
    ):
        return None
    for arg in (*call.args, *(kw.value for kw in call.keywords)):
        if not isinstance(arg, ast.Constant) and (
            escaped := exec_alias_method(arg, aliases)
        ):
            return escaped
    return None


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


def collect_helper_returns(
    tree: ast.Module,
    base_env: SqlEnv,
    base_aliases: dict[str, str] | None = None,
    skip_names: Collection[str] = frozenset(),
) -> SqlEnv:
    """Collect helper functions whose every `return` expression resolves statically."""
    out: SqlEnv = {}
    aliases = base_aliases if base_aliases is not None else {}
    for idx, stmt in enumerate(tree.body):
        if isinstance(
            stmt, (ast.FunctionDef, ast.AsyncFunctionDef)
        ) and stmt.name not in {"upgrade", "downgrade"}:
            if (
                stmt.decorator_list
                or stmt.name in _sa.mutated_names(tree.body[idx + 1 :])
                or stmt.name in skip_names
            ):
                continue
            fn_env = dict(base_env)
            args = arg_names(stmt.args)
            shadowed = args | _sa.mutated_names(stmt.body)
            for name in shadowed:
                fn_env.pop(name, None)
            sub_mut = [_sa.mutated_names([s], include_calls=False) for s in stmt.body]
            ret_refs = _sa.helper_return_sa_refs(stmt, aliases, frozenset(args))
            returns = [
                n for n in helper_direct_nodes(stmt) if isinstance(n, ast.Return)
            ]
            fn_aliases = dict(aliases)
            clear_sa_aliases(fn_aliases, args | set().union(*sub_mut))
            for a_name in args:
                clear_alias_name(fn_aliases, a_name)
            for a_name, default in param_default_pairs(stmt.args):
                if method := exec_alias_method(default, aliases):
                    fn_aliases[a_name] = method
                if km := dict_key_alias_method(default, aliases):
                    fn_aliases[f"{KEY_ALIAS_PREFIX}{a_name}"] = km
            body_aliases = dict(fn_aliases)
            merge_aliases(body_aliases, later_aliases(stmt.body, body_aliases))
            if base_aliases is not None and (
                ret_sink := fn_sink_return(stmt, body_aliases)
            ):
                merge_aliases(base_aliases, {f"{SINK_RET_PREFIX}{stmt.name}": ret_sink})
            if not returns:
                continue
            evals = [
                None
                if ret.value is None
                else eval_sql_expr(ret.value, fn_env, ret_refs.get(ret, frozenset()))
                for ret in returns
            ]
            if len(evals) == 1 and evals[0] is not None:
                out[stmt.name] = evals[0]
            elif (flat := flatten_sql_vals(evals)) is not None:
                out[stmt.name] = flat
    return out


def apply_call_side_effects(
    stmt: ast.AST,
    aliases: dict[str, str],
    fn_effects: dict[str, dict[str, str]],
    env: SqlEnv | None = None,
    replay: tuple[set[str], set[str], set[str] | None] | None = None,
) -> bool:
    """Replay saved closure/helper side effects at calls inside `stmt`."""
    if not fn_effects:
        return False
    applied = False
    for node in _ast.stmt_nodes(stmt):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and (fx := fn_effects.get(node.func.id))
        ):
            applied = True
            for key, val in fx.items():
                if key.startswith(SUB_PARAM_PREFIX):
                    idx_s, p_name = key[len(SUB_PARAM_PREFIX) :].split(":", 1)
                    for arg_expr in _ast.call_effect_targets(node, int(idx_s), p_name):
                        merge_target_method(aliases, arg_expr, val)
                        names = list(target_names(arg_expr))
                        if isinstance(arg_expr, ast.Dict):
                            for v in arg_expr.values:
                                names.extend(target_names(v))
                        for aname in names:
                            aliases.pop(f"{FRESH_PREFIX}{aname}", None)
                            if replay is not None:
                                replay[0].add(aname)
                                replay[1].add(aname)
                elif key.startswith("drop:"):
                    gname = key.split(":", 1)[1]
                    if env is not None:
                        env.pop(gname, None)
                    if replay is not None and replay[2] is not None:
                        replay[2].add(gname)
                else:
                    merge_aliases(aliases, {key: val})
                    if replay is not None:
                        replay[0].add(key)
                    if ":" not in key:
                        aliases.pop(f"{FRESH_PREFIX}{key}", None)
                        if env is not None:
                            env.pop(key, None)
                    elif key.startswith(("attr:", "attr*:", ANY_ATTR_PREFIX)):
                        root = (
                            key.split(":", 1)[1]
                            if key.startswith(ANY_ATTR_PREFIX)
                            else attr_key_root(key)
                        )
                        if root is not None:
                            aliases.pop(f"{FRESH_PREFIX}{root}", None)
    return applied


def apply_named_exprs(
    stmt: ast.stmt, env: SqlEnv, aliases: dict[str, str], *, scan: bool = True
) -> None:
    """Invalidate `:=`, `setattr`, and mutating calls before checking calls."""
    if not env and not scan:
        return
    if not scan:
        if calls_only := _sa.stmt_call_mutated_names(stmt):
            drop_names(env, calls_only)
        return
    for node in _ast.stmt_nodes(stmt):
        if isinstance(node, ast.NamedExpr):
            alias = exec_alias_method(node.value, aliases)
            env.pop(node.target.id, None)
            clear_alias_name(aliases, node.target.id)
            if alias:
                aliases[node.target.id] = alias
        elif sa_roots := _sa.setattr_sa_roots(node):
            clear_sa_aliases(aliases, sa_roots)
        elif (mut_target := _ast.mutating_call_target(node)) is not None:
            env.pop(mut_target, None)


def bind_aug_assign(stmt: ast.AugAssign, env: SqlEnv, aliases: dict[str, str]) -> None:
    """Update or invalidate SQL and sink bindings for an `AugAssign` statement."""
    tgt = stmt.target
    tname = tgt.id if isinstance(tgt, ast.Name) else None
    keep = isinstance(stmt.op, (ast.Add, ast.BitOr, ast.Mult))
    merge_rhs = isinstance(stmt.op, (ast.Add, ast.BitOr))
    prev = env.get(tname) if tname else None
    prev_m = aliases.get(tname) if tname and keep else None
    prev_k = aliases.get(f"{KEY_ALIAS_PREFIX}{tname}") if tname and keep else None
    rhs = (
        eval_sql_expr(stmt.value, env, _sa.sa_refs(aliases))
        if isinstance(stmt.op, ast.Add)
        else None
    )
    rhs_m = exec_alias_method(stmt.value, aliases) if merge_rhs else None
    rhs_k = dict_key_alias_method(stmt.value, aliases) if merge_rhs else None
    drop_names(env, target_names(tgt))
    _sa.drop_sa_target_attr(tgt, aliases)
    if tname:
        if (combined := add_sql_vals(prev, rhs)) is not None:
            env[tname] = combined
        clear_alias_name(aliases, tname)
        key_name = f"{KEY_ALIAS_PREFIX}{tname}"
        for k, v in (
            (tname, prev_m),
            (tname, rhs_m),
            (key_name, prev_k),
            (key_name, rhs_k),
        ):
            if v is not None:
                merge_aliases(aliases, {k: v})
    elif rhs_m is not None and merge_rhs:
        merge_target_method(aliases, tgt, rhs_m)


def bind_delete_or_import(
    stmt: ast.Delete | ast.Import | ast.ImportFrom, env: SqlEnv, aliases: dict[str, str]
) -> None:
    """Update SQL and alias bindings for `del` and `import` statements."""
    if isinstance(stmt, ast.Delete):
        for target in stmt.targets:
            drop_names(env, target_names(target))
            _sa.drop_sa_target_attr(target, aliases)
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
        aliases.update(_sa.import_aliases(stmt))
