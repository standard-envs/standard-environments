"""Shared AST traversal, introspection, and container-mutation helpers for DML guard."""

from __future__ import annotations

import ast
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from typing import Literal

from migration_dml_guard_sql import (
    ANY_ATTR_PREFIX,
    FRESH_PREFIX,
    FRESH_SHADOW_PREFIX,
    KEY_ALIAS_PREFIX,
    SA_DISABLED_KEY,
    SA_MOD_PREFIX,
    SA_TEXT_PREFIX,
    SqlEnv,
    arg_names,
    attr_alias_key,
    attr_key_root,
    attr_prefixes,
    child_stmt_blocks,
    clear_alias_name,
    clear_attr_prefix,
    drop_names,
    obj_dict_target,
    param_default_pairs,
    pattern_bound_names,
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
        "__ior__",
        "__iadd__",
        "__imul__",
        "__isub__",
        "__iand__",
        "__ixor__",
        "__setitem__",
        "__delitem__",
        "__setattr__",
        "__delattr__",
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

_LamScope = tuple[Literal["lam"], int, frozenset[str], tuple[tuple[str, ast.AST], ...]]
_CompScope = tuple[Literal["comp"], ast.expr, ast.expr]
ExprScope = _LamScope | _CompScope
_ExprScope = ExprScope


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
    node: ast.AST,
    target_type: type[ast.AST] | tuple[type[ast.AST], ...] | None = None,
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
                id(current),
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


def invalidate_sql_target(target: ast.AST, env: SqlEnv) -> None:
    """Drop stale SQL bindings for variables written by `target`."""
    drop_names(env, target_names(target))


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


def stmt_named_exprs(
    stmt: ast.AST, *, enter_lambdas: bool = False
) -> Iterator[tuple[ast.NamedExpr, bool]]:
    """Yield `(named_expr, unconditional)` pairs in Python evaluation order."""
    stack: list[tuple[ast.AST, bool, bool]] = []
    if isinstance(stmt, ast.expr):
        stack.append((stmt, True, False))
    else:
        for child in reversed(list(_iter_eval_children(stmt))):
            if not isinstance(child, _SKIP_STMT_EXPR):
                stack.append((child, True, False))
    while stack:
        cur, uncond, ready = stack.pop()
        if isinstance(cur, ast.NamedExpr):
            if ready:
                yield cur, uncond
            else:
                stack.append((cur, uncond, True))
                if not isinstance(cur.value, _SKIP_STMT_EXPR):
                    stack.append((cur.value, uncond, False))
            continue
        if isinstance(cur, ast.Lambda):
            if enter_lambdas and not isinstance(cur.body, _SKIP_STMT_EXPR):
                stack.append((cur.body, uncond, False))
            for d in reversed((*cur.args.defaults, *cur.args.kw_defaults)):
                if d is not None and not isinstance(d, _SKIP_STMT_EXPR):
                    stack.append((d, uncond, False))
            continue
        if isinstance(cur, ast.BoolOp) and cur.values:
            for val in reversed(cur.values[1:]):
                stack.append((val, False, False))
            stack.append((cur.values[0], uncond, False))
            continue
        if isinstance(cur, ast.IfExp):
            stack.extend(
                (
                    (cur.orelse, False, False),
                    (cur.body, False, False),
                    (cur.test, uncond, False),
                )
            )
            continue
        if isinstance(cur, ast.Compare):
            for idx in range(len(cur.comparators) - 1, -1, -1):
                stack.append(
                    (cur.comparators[idx], uncond if idx == 0 else False, False)
                )
            stack.append((cur.left, uncond, False))
            continue
        if isinstance(cur, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            elts = (cur.key, cur.value) if isinstance(cur, ast.DictComp) else (cur.elt,)
            for elt in reversed(elts):
                stack.append((elt, False, False))
            if cur.generators:
                for idx in range(len(cur.generators) - 1, -1, -1):
                    gen = cur.generators[idx]
                    for cond in reversed(gen.ifs):
                        stack.append((cond, False, False))
                    stack.append((gen.iter, uncond if idx == 0 else False, False))
            continue
        for child in reversed(list(_iter_eval_children(cur))):
            if not isinstance(child, _SKIP_STMT_EXPR):
                stack.append((child, uncond, False))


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
    """Map actual call arguments (expanding literal `*`/`**`) onto parameter `Name`s."""
    pos_names = [a.arg for a in (*fn_args.posonlyargs, *fn_args.args)]
    kw_names = pos_names[len(fn_args.posonlyargs) :] + [
        a.arg for a in fn_args.kwonlyargs
    ]
    all_names = [*pos_names, *(a.arg for a in fn_args.kwonlyargs)]
    binds: list[tuple[ast.expr, list[ast.expr]]] = []
    pos_idx, dyn_star = 0, False

    def bind_pos_val(val: ast.expr) -> None:
        """Bind one expanded positional expression or fall back after dynamic `*`."""
        nonlocal pos_idx, dyn_star
        if dyn_star:
            tgts: list[ast.expr] = [ast.Name(id=n) for n in all_names[pos_idx:]]
            if fn_args.vararg is not None:
                tgts.append(ast.Name(id=fn_args.vararg.arg))
            if tgts:
                binds.append((val, tgts))
        elif pos_idx < len(pos_names):
            binds.append((val, [ast.Name(id=pos_names[pos_idx])]))
            pos_idx += 1
        elif fn_args.vararg is not None:
            binds.append((val, [ast.Name(id=fn_args.vararg.arg)]))

    def kw_all_targets() -> list[ast.expr]:
        """Return parameter targets for dynamic keyword mapping."""
        tgts: list[ast.expr] = [ast.Name(id=n) for n in kw_names]
        if fn_args.kwarg is not None:
            tgts.append(ast.Name(id=fn_args.kwarg.arg))
        return tgts

    for arg in call.args:
        if isinstance(arg, ast.Starred):
            if not dyn_star and isinstance(arg.value, (ast.Tuple, ast.List)):
                for elt in arg.value.elts:
                    if isinstance(elt, ast.Starred):
                        dyn_star = True
                        bind_pos_val(elt.value)
                    else:
                        bind_pos_val(elt)
            else:
                dyn_star = True
                bind_pos_val(arg.value)
        else:
            bind_pos_val(arg)
    for kw in call.keywords:
        if kw.arg is None:
            if isinstance(kw.value, ast.Dict):
                for key, val in zip(kw.value.keys, kw.value.values, strict=False):
                    if isinstance(key, ast.Constant) and isinstance(key.value, str):
                        if key.value in kw_names:
                            binds.append((val, [ast.Name(id=key.value)]))
                        elif fn_args.kwarg is not None:
                            binds.append((val, [ast.Name(id=fn_args.kwarg.arg)]))
                    elif tgts := kw_all_targets():
                        binds.append((val, tgts))
            elif tgts := kw_all_targets():
                binds.append((kw.value, tgts))
        elif kw.arg in kw_names:
            binds.append((kw.value, [ast.Name(id=kw.arg)]))
        elif fn_args.kwarg is not None:
            binds.append((kw.value, [ast.Name(id=fn_args.kwarg.arg)]))
    return binds


def _unwrap_escaped_names(expr: ast.AST, out: set[str]) -> None:
    """Collect bare `Name.id` values propagated through wrapper value expressions."""
    stack: list[ast.AST] = [expr]
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.Name):
            out.add(cur.id)
        elif isinstance(cur, (ast.Tuple, ast.List, ast.Set)):
            stack.extend(cur.elts)
        elif isinstance(cur, ast.Dict):
            stack.extend(v for v in cur.values if v is not None)
        elif isinstance(cur, ast.BoolOp):
            stack.extend(cur.values)
        elif isinstance(cur, ast.IfExp):
            stack.extend((cur.body, cur.orelse))
        elif isinstance(cur, (ast.NamedExpr, ast.Starred)):
            stack.append(cur.value)


def escaped_names_in(tree: ast.Module) -> set[str]:
    """Return variable names passed into calls or stored in container literals."""
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            for elt in node.elts:
                _unwrap_escaped_names(elt, out)
        elif isinstance(node, ast.Dict):
            for val in node.values:
                if val is not None:
                    _unwrap_escaped_names(val, out)
        elif isinstance(node, ast.Call):
            for val in (*node.args, *(kw.value for kw in node.keywords)):
                _unwrap_escaped_names(val, out)
    return out


def compound_entry_bound_names(stmt: ast.stmt) -> set[str]:
    """Return target/pattern/except/walrus names bound entering `stmt` blocks."""
    out: set[str] = {w.target.id for w, _ in stmt_named_exprs(stmt)}
    if isinstance(stmt, (ast.For, ast.AsyncFor)):
        out.update(target_names(stmt.target))
    elif isinstance(stmt, (ast.With, ast.AsyncWith)):
        for item in stmt.items:
            if item.optional_vars is not None:
                out.update(target_names(item.optional_vars))
    elif isinstance(stmt, (ast.Try, ast.TryStar)):
        for handler in stmt.handlers:
            if handler.name:
                out.add(handler.name)
    elif isinstance(stmt, ast.Match):
        for case in stmt.cases:
            out.update(pattern_bound_names(case.pattern))
    return out


def record_target_names(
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


def add_target_names(
    targets: Iterable[ast.expr], dest: set[str], also: set[str] | None = None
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


def class_property_names(cls_stmt: ast.ClassDef) -> set[str]:
    """Return method names decorated with `@property` in a class body."""
    return {
        s.name
        for s in cls_stmt.body
        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(
            (isinstance(d, ast.Name) and d.id == "property")
            or (isinstance(d, ast.Attribute) and d.attr == "property")
            for d in s.decorator_list
        )
    }


def uniform_tuple_columns(
    iter_node: ast.Tuple | ast.List | ast.Set, width: int
) -> list[list[ast.expr]] | None:
    """Return transposed column expressions when all elements match `width`."""
    if not iter_node.elts or not all(
        isinstance(row, (ast.Tuple, ast.List))
        and not any(isinstance(e, ast.Starred) for e in row.elts)
        and len(row.elts) == width
        for row in iter_node.elts
    ):
        return None
    return [
        [
            row.elts[col]
            for row in iter_node.elts
            if isinstance(row, (ast.Tuple, ast.List))
        ]
        for col in range(width)
    ]


def _iter_eval_children(node: ast.AST) -> Iterator[ast.AST]:
    """Yield direct AST children in Python runtime evaluation order."""
    if isinstance(node, ast.IfExp):
        yield from (node.test, node.body, node.orelse)
    elif isinstance(node, ast.Lambda):
        for d in (*node.args.defaults, *node.args.kw_defaults):
            if d is not None:
                yield d
        yield node.body
    elif isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
        for gen in node.generators:
            yield from (gen.iter, gen.target, *gen.ifs)
        yield from (
            (node.key, node.value) if isinstance(node, ast.DictComp) else (node.elt,)
        )
    elif isinstance(node, ast.Dict):
        for k, v in zip(node.keys, node.values, strict=False):
            if k is not None:
                yield k
            yield v
    elif isinstance(node, ast.AugAssign):
        yield node.target
        yield node.value
    elif isinstance(node, (ast.Assign, ast.AnnAssign)):
        if node.value is not None:
            yield node.value
        yield from (node.targets if isinstance(node, ast.Assign) else (node.target,))
        if isinstance(node, ast.AnnAssign):
            yield node.annotation
    elif isinstance(node, (ast.For, ast.AsyncFor)):
        yield from (node.iter, node.target)
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        yield from node.decorator_list
        yield node.args
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            if arg.annotation is not None:
                yield arg.annotation
        if node.returns is not None:
            yield node.returns
    elif isinstance(node, ast.ClassDef):
        yield from node.decorator_list
        yield from node.bases
        for kw in node.keywords:
            yield kw.value
    elif isinstance(node, ast.Call):
        if isinstance(node.func, ast.Lambda):
            for d in (*node.func.args.defaults, *node.func.args.kw_defaults):
                if d is not None:
                    yield d
            yield from node.args
            for kw in node.keywords:
                yield kw.value
            yield node.func.body
        else:
            yield node.func
            yield from node.args
            for kw in node.keywords:
                yield kw.value
    else:
        for field in node._fields:
            val = getattr(node, field)
            if isinstance(val, ast.AST):
                yield val
            elif isinstance(val, list):
                for item in val:
                    if isinstance(item, ast.AST):
                        yield item


def expr_eval_ranks(root: ast.AST) -> dict[int | tuple[str, int], int]:
    """Return monotonic evaluation-order sequence ranks for nodes inside `root`."""
    ranks: dict[int | tuple[str, int], int] = {}
    seq = 0

    def visit(node: ast.AST) -> None:
        """Assign monotonic evaluation ranks to descendants of `node`."""
        nonlocal seq
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Lambda):
                for d in (*node.func.args.defaults, *node.func.args.kw_defaults):
                    if d is not None:
                        visit(d)
                for arg in node.args:
                    visit(arg)
                for kw in node.keywords:
                    visit(kw.value)
                ranks[("func", id(node))] = seq
                seq += 1
                visit(node.func.body)
            else:
                visit(node.func)
                ranks[("func", id(node))] = seq
                seq += 1
                for arg in node.args:
                    visit(arg)
                for kw in node.keywords:
                    visit(kw.value)
            ranks[id(node)] = seq
            seq += 1
            return
        for child in _iter_eval_children(node):
            if not isinstance(child, (ast.stmt, ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child)
        ranks[id(node)] = seq
        seq += 1

    visit(root)
    return ranks


def scoped_call_plan(
    root: ast.AST, has_walrus: bool, effect_names: Collection[str]
) -> tuple[
    list[tuple[ast.AST, frozenset[str], tuple[ExprScope, ...]]] | None,
    list[tuple[int, str, ast.AST, frozenset[str], tuple[ExprScope, ...]]] | None,
    dict[int, bool],
    dict[int | tuple[str, int], int],
]:
    """Return fast-path calls or eval-ordered `(Call, func, NamedExpr)` events."""
    target_types: type[ast.AST] | tuple[type[ast.AST], ...] = (
        (ast.Call, ast.NamedExpr) if has_walrus else ast.Call
    )
    scoped = list(stmt_nodes_scoped(root, target_types))
    walrus_uncond = (
        {id(w): u for w, u in stmt_named_exprs(root, enter_lambdas=True)}
        if has_walrus and any(isinstance(c, ast.NamedExpr) for c, _, _ in scoped)
        else {}
    )
    has_fx = bool(effect_names) and any(
        isinstance(c, ast.Call)
        and isinstance(c.func, ast.Name)
        and c.func.id in effect_names
        for c, _, _ in scoped
    )
    if not has_fx and not walrus_uncond:
        calls_only = (
            [item for item in scoped if isinstance(item[0], ast.Call)]
            if has_walrus
            else scoped
        )
        return calls_only, None, {}, {}
    ranks = expr_eval_ranks(root)
    events: list[tuple[int, str, ast.AST, frozenset[str], tuple[ExprScope, ...]]] = []
    for node, shadows, expr_scopes in scoped:
        if isinstance(node, ast.NamedExpr):
            if id(node) in walrus_uncond:
                events.append(
                    (ranks.get(id(node), 0), "ne", node, shadows, expr_scopes)
                )
        else:
            assert isinstance(node, ast.Call)
            events.append(
                (ranks.get(("func", id(node)), 0), "func", node, shadows, expr_scopes)
            )
            events.append((ranks.get(id(node), 0), "call", node, shadows, expr_scopes))
    events.sort(key=lambda item: item[0])
    return None, events, walrus_uncond, ranks


def clear_alias_names(aliases: dict[str, str], names: Iterable[str]) -> None:
    """Clear sink and provenance entries for every name in `names`."""
    for name in names:
        clear_alias_name(aliases, name)


def sa_only(aliases: dict[str, str]) -> dict[str, str]:
    """Return active SQLAlchemy module/text provenance entries from `aliases`."""
    return {
        k: v
        for k, v in aliases.items()
        if k.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX))
    }


COMPOUND_STMT_TYPES = (
    ast.If,
    ast.Try,
    ast.TryStar,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.With,
    ast.AsyncWith,
    ast.Match,
)


def effect_target_names(
    aliases: dict[str, str], effects: dict[str, dict[str, str]] | None, fx_prefix: str
) -> set[str] | tuple[()]:
    """Return function and alias names with recorded side effects."""
    if not effects:
        return ()
    return set(effects) | {
        k.split(":", 2)[1]
        for k in aliases
        if k.startswith(fx_prefix) and k.split(":", 2)[2] in effects
    }


def is_builtin_dict_expr(
    expr: ast.AST, ns_roots: Collection[str], dict_roots: Collection[str]
) -> bool:
    """True when `expr` references `__builtins__` or `builtins.__dict__`/`vars`."""
    if isinstance(expr, ast.Name):
        return expr.id in dict_roots
    if (
        isinstance(expr, ast.Attribute)
        and isinstance(expr.value, ast.Name)
        and expr.value.id in ns_roots
    ):
        return expr.attr in {"__dict__", "__builtins__"}
    return (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "vars"
        and len(expr.args) == 1
        and isinstance(expr.args[0], ast.Name)
        and expr.args[0].id in ns_roots
    )


def resolve_getattr_expr(node: ast.AST) -> ast.Attribute | None:
    """Resolve `getattr(obj, 'attr')` to a synthetic `Attribute`, else None."""
    if (
        isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == "getattr")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "getattr")
        )
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and isinstance(node.args[1].value, str)
    ):
        return ast.Attribute(value=node.args[0], attr=node.args[1].value)
    return None


def copy_global_aliases(
    fn_aliases: dict[str, str], mod_aliases: dict[str, str], global_names: Iterable[str]
) -> None:
    """Restore module-level sink, attr, and SA aliases for `global` declarations."""
    for gname in global_names:
        for direct in (
            gname,
            f"{KEY_ALIAS_PREFIX}{gname}",
            f"{FRESH_PREFIX}{gname}",
            f"{SA_MOD_PREFIX}{gname}",
            f"{SA_TEXT_PREFIX}{gname}",
        ):
            fn_aliases.pop(direct, None)
            if direct in mod_aliases:
                fn_aliases[direct] = mod_aliases[direct]
        clear_attr_prefix(fn_aliases, gname)
        prefixes = attr_prefixes(gname)
        for key, val in mod_aliases.items():
            if key.startswith(prefixes):
                fn_aliases[key] = val


def record_effect_assign(
    cur: ast.Assign | ast.AnnAssign | ast.AugAssign,
    local_roots: dict[str, set[str]],
    sub_mutated_roots: set[str],
    written_keys: set[str],
) -> None:
    """Record side-effect write keys and local root lineage for an assignment stmt."""
    tgts = cur.targets if isinstance(cur, ast.Assign) else [cur.target]
    src_root = assign_src_root(cur)
    src_roots = local_roots.get(src_root, {src_root}) if src_root else None
    for tgt in tgts:
        if isinstance(tgt, ast.Attribute):
            written_keys.add(attr_alias_key(tgt))
        elif isinstance(tgt, ast.Subscript):
            if obj_dict_target(tgt.value) is not None:
                written_keys.add(ANY_ATTR_PREFIX)
            elif s_root := subscript_root_name(tgt):
                sub_mutated_roots.add(s_root)
                written_keys.add(s_root)
        elif isinstance(tgt, ast.Name):
            written_keys.add(tgt.id)
            if isinstance(cur, (ast.Assign, ast.AnnAssign)) and cur.value is not None:
                if src_roots is not None:
                    local_roots[tgt.id] = set(src_roots)
                else:
                    local_roots.pop(tgt.id, None)


def effect_attr_targets(
    key: str, local_roots: dict[str, set[str]], local_bound: Collection[str]
) -> tuple[str | None, Iterable[str | None], str]:
    """Return `(root, orig_roots, wildcard_key)` for a side-effect attr alias key."""
    is_any = key.startswith(ANY_ATTR_PREFIX)
    root = key.split(":", 1)[1] if is_any else attr_key_root(key)
    orig_roots: Iterable[str | None] = (
        local_roots[root]
        if root is not None and root in local_bound and root in local_roots
        else (root,)
    )
    wild = f"{ANY_ATTR_PREFIX}." if is_any else f"attr:.{key.rsplit('.', 1)[-1]}"
    return root, orig_roots, wild


def bump_line_counts(line_counts: dict[int, int], call: ast.Call) -> None:
    """Increment checked-call coverage counts across `call`'s spanned source lines."""
    for line in range(call.lineno, (call.end_lineno or call.lineno) + 1):
        line_counts[line] = line_counts.get(line, 0) + 1


def top_callable_defs(
    stmts: Sequence[ast.stmt],
) -> set[ast.FunctionDef | ast.AsyncFunctionDef]:
    """Return functions/class methods reachable without entering function bodies."""
    found: set[ast.FunctionDef | ast.AsyncFunctionDef] = set()
    stack: list[ast.stmt] = list(stmts)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found.add(cur)
        elif isinstance(cur, ast.ClassDef):
            stack.extend(cur.body)
        else:
            for block in child_stmt_blocks(cur):
                stack.extend(block)
    return found


ISOLATED_CTOR_NAMES = frozenset({"SimpleNamespace", "dict", "list", "set", "tuple"})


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
                cur.id in SAFE_FRESH_NAMES
                and cur.id not in mutated
                and cur.id not in aliases
                and f"{FRESH_SHADOW_PREFIX}{cur.id}" not in aliases
            ):
                continue
            return False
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
        for name in def_scope_ref_names(stmt):
            aliases.pop(f"{FRESH_PREFIX}{name}", None)
        return
    discard_call = stmt_discard_attr_call(stmt)
    if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None:
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        if not (
            isinstance(stmt.value, ast.Constant)
            or is_isolated_fresh_call(stmt.value, aliases, mutated)
        ):
            for tgt in iter_write_leaf_targets(targets):
                if isinstance(tgt, (ast.Attribute, ast.Subscript)):
                    cur: ast.AST = tgt
                    while isinstance(cur, (ast.Attribute, ast.Subscript)):
                        cur = cur.value
                    if isinstance(cur, ast.Name):
                        aliases.pop(f"{FRESH_PREFIX}{cur.id}", None)
        exprs: list[ast.AST] = [stmt.value]
        exprs.extend(
            sub for t in targets for sub in ast.walk(t) if isinstance(sub, ast.Call)
        )
    else:
        exprs = [stmt]
    for root_expr in exprs:
        for name in escaped_load_roots(root_expr, discard_call, obj_dict_target):
            aliases.pop(f"{FRESH_PREFIX}{name}", None)
