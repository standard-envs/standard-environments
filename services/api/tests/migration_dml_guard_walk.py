"""Scoped walk state and assignment target binders for DML guard."""

from __future__ import annotations

import ast
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

import migration_dml_guard_aliases as _al
import migration_dml_guard_ast as _ast
import migration_dml_guard_sa as _sa
import migration_dml_guard_sql as _sql


@dataclass(frozen=True, slots=True)
class WalkCtx:
    """Inherited scope configuration passed across `walk_stmts` blocks."""

    enclosing_env: _sql.SqlEnv | None = None
    dict_vars: set[str] | None = None
    enclosing_dicts: set[str] | None = None
    enclosing_aliases: dict[str, str] | None = None
    enclosing_trailing: Sequence[ast.stmt] = ()
    check_def_calls: bool = True
    scope_shadows: frozenset[str] = frozenset()
    closure_shadows: frozenset[str] = frozenset()
    enclosing_vars: Iterable[str] = ()
    scope_effects: dict[str, dict[str, str]] | None = None


@dataclass(slots=True)
class BlockState:
    """Mutable statement-block state shared by compound branch handlers."""

    env: _sql.SqlEnv
    aliases: dict[str, str]
    seen: dict[str, str]
    dicts: set[str]
    effects: dict[str, dict[str, str]]
    vars: set[str]
    ctx: WalkCtx


@dataclass(frozen=True, slots=True)
class AssignCtx:
    """Evaluation-time state and snapshot options for `assign_targets`."""

    eval_env: _sql.SqlEnv | None = None
    eval_aliases: dict[str, str] | None = None
    scope_vars: set[str] | None = None
    allow_fresh: bool = True
    call_overrides: Mapping[int, _sql.SqlVal | None] | None = None
    alias_overrides: Mapping[int, tuple[str | None, str | None]] | None = None


_DEFAULT_ASSIGN_CTX = AssignCtx()


def assign_targets(
    targets: list[ast.expr],
    value: ast.AST | None,
    env: _sql.SqlEnv,
    aliases: dict[str, str],
    dict_vars: set[str] | None = None,
    ctx: AssignCtx = _DEFAULT_ASSIGN_CTX,
) -> None:
    """Bind or invalidate target names from an assignment RHS expression."""
    need_copy = ctx.eval_env is None and (
        len(targets) > 1 or bool(targets and _sql.is_plain_seq_pair(targets[0], value))
    )
    src_env = dict(env) if need_copy else env if ctx.eval_env is None else ctx.eval_env
    src_aliases = (
        dict(aliases)
        if need_copy
        else aliases
        if ctx.eval_aliases is None
        else ctx.eval_aliases
    )
    known_vars = set(src_env) if ctx.scope_vars is None else ctx.scope_vars
    sub_ctx = replace(
        ctx, eval_env=src_env, eval_aliases=src_aliases, scope_vars=known_vars
    )
    for target in targets:
        if (
            _sql.is_plain_seq_pair(target, value)
            and isinstance(target, (ast.Tuple, ast.List))
            and isinstance(value, (ast.Tuple, ast.List))
        ):
            for sub_t, sub_v in zip(target.elts, value.elts, strict=True):
                assign_targets([sub_t], sub_v, env, aliases, dict_vars, sub_ctx)
            continue
        snapped = (
            ctx.alias_overrides.get(id(value))
            if ctx.alias_overrides is not None and value is not None
            else None
        )
        if (
            dict_vars is not None
            and isinstance(value, ast.Name)
            and value.id in dict_vars
        ):
            env.pop(value.id, None)
            src_env.pop(value.id, None)
            dict_vars.discard(value.id)
            sql: _sql.SqlVal | None = None
            alias, key_alias = snapped or (
                _al.exec_alias_method(value, src_aliases),
                _al.dict_key_alias_method(value, src_aliases),
            )
            is_fresh = False
        elif value is None or isinstance(value, ast.Constant):
            sql = (
                value.value
                if isinstance(value, ast.Constant) and isinstance(value.value, str)
                else None
            )
            alias = key_alias = None
            is_fresh = False
        else:
            sql = _sql.eval_sql_expr(
                value, src_env, _sa.sa_refs(src_aliases), ctx.call_overrides
            )
            alias, key_alias = snapped or (
                _al.exec_alias_method(value, src_aliases),
                _al.dict_key_alias_method(value, src_aliases),
            )
            is_fresh = ctx.allow_fresh and _ast.is_isolated_fresh_call(
                value, src_aliases, known_vars
            )
        _ast.invalidate_sql_target(target, env)
        if isinstance(target, ast.Name):
            if dict_vars is not None:
                dict_vars.discard(target.id)
                if isinstance(value, (ast.Dict, ast.List)) and sql is not None:
                    dict_vars.add(target.id)
            if sql is not None:
                env[target.id] = sql
            _al.assign_leaf_target(
                target,
                alias,
                key_alias,
                aliases,
                src_aliases,
                value is not None,
                rhs=value,
            )
            if is_fresh:
                aliases[f"{_sql.FRESH_PREFIX}{target.id}"] = "1"
            elif value is not None:
                aliases.pop(f"{_sql.FRESH_PREFIX}{target.id}", None)
        elif value is not None:
            _al.assign_leaf_into_aliases(
                target, alias, key_alias, aliases, src_aliases, rhs=value
            )
        if ctx.alias_overrides is not None and isinstance(
            value, (ast.Tuple, ast.List, ast.Set, ast.Dict)
        ):
            for sub in ast.walk(value):
                if (
                    sub is not value
                    and isinstance(sub, ast.expr)
                    and (snap := ctx.alias_overrides.get(id(sub))) is not None
                    and (snap[0] is not None or snap[1] is not None)
                ):
                    for cur_t in _ast.unpack_assign_targets(target):
                        _al.assign_leaf_target(
                            cur_t,
                            snap[0],
                            snap[1],
                            aliases,
                            src_aliases,
                            clear=False,
                            rhs=sub,
                        )


def bind_assignment(
    stmt: ast.stmt,
    env: _sql.SqlEnv,
    aliases: dict[str, str],
    dict_vars: set[str] | None = None,
    ctx: AssignCtx = _DEFAULT_ASSIGN_CTX,
) -> None:
    """Update or invalidate SQL bindings, preserving sink alias tracking."""
    if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
        tgts = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        assign_targets(
            tgts,
            stmt.value,
            env,
            aliases,
            dict_vars,
            replace(ctx, allow_fresh=len(tgts) == 1),
        )
    elif isinstance(stmt, ast.AugAssign):
        _al.bind_aug_assign(stmt, env, aliases)
    elif isinstance(stmt, ast.Delete | ast.Import | ast.ImportFrom):
        _sa.bind_delete_or_import(stmt, env, aliases)


_FOR_ITER_CONTAINER_METHODS = frozenset({"keys", "values", "items"})
_KEY_OR_SCALAR_CONTAINER_METHODS = frozenset({"keys", "count", "index"})
_SCALAR_CONTAINER_BUILTINS = frozenset({"len", "bool"})
_ITER_CONTAINER_BUILTINS = frozenset({"tuple", "sorted", "reversed", "enumerate"})


def _scan_container_escapes(
    node: ast.AST,
    tracked: frozenset[str],
    out: set[str],
    dict_key_only: frozenset[str] = frozenset(),
) -> None:
    """Collect tracked container names accessed outside read-only iter/scalar uses."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        out.update(tracked.intersection(_ast.def_scope_ref_names(node)))
        return
    if isinstance(node, ast.Lambda):
        lam_args = _sql.arg_names(node.args)
        for sub in ast.walk(node.body):
            if (
                isinstance(sub, ast.Name)
                and sub.id in tracked
                and sub.id not in lam_args
            ):
                out.add(sub.id)
        for sub in ast.iter_child_nodes(node.args):
            _scan_container_escapes(sub, tracked, out, dict_key_only)
        return
    if isinstance(node, (ast.For, ast.AsyncFor)):
        it = node.iter
        iter_name: str | None = None
        if isinstance(it, ast.Name) and it.id in tracked:
            iter_name = it.id
        elif (
            isinstance(it, ast.Call)
            and not it.args
            and not it.keywords
            and isinstance(it.func, ast.Attribute)
            and it.func.attr in _FOR_ITER_CONTAINER_METHODS
            and isinstance(it.func.value, ast.Name)
            and it.func.value.id in tracked
        ):
            iter_name = it.func.value.id
        elif (
            isinstance(it, ast.Call)
            and isinstance(it.func, ast.Name)
            and it.func.id in _ITER_CONTAINER_BUILTINS
            and len(it.args) == 1
            and not it.keywords
            and isinstance(it.args[0], ast.Name)
            and it.args[0].id in tracked
        ):
            iter_name = it.args[0].id
        if iter_name is None:
            _scan_container_escapes(it, tracked, out, dict_key_only)
        else:
            loop_tgts = frozenset(_sql.target_names(node.target))
            if loop_tgts & _sa.mutated_names(node.body):
                out.add(iter_name)
        for branch in (node.body, node.orelse):
            for child_stmt in branch:
                _scan_container_escapes(child_stmt, tracked, out, dict_key_only)
        if isinstance(node.target, (ast.Attribute, ast.Subscript)):
            _scan_container_escapes(node.target, tracked, out, dict_key_only)
        return
    if isinstance(node, ast.Call):
        fn = node.func
        if (
            isinstance(fn, ast.Attribute)
            and fn.attr in _KEY_OR_SCALAR_CONTAINER_METHODS
            and isinstance(fn.value, ast.Name)
            and fn.value.id in tracked
        ):
            for arg in (*node.args, *(kw.value for kw in node.keywords)):
                _scan_container_escapes(arg, tracked, out, dict_key_only)
            return
        if (
            isinstance(fn, ast.Name)
            and len(node.args) == 1
            and not node.keywords
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id in tracked
            and (
                fn.id in _SCALAR_CONTAINER_BUILTINS
                or (
                    fn.id in {"tuple", "set", "frozenset"}
                    and node.args[0].id in dict_key_only
                )
            )
        ):
            return
    if isinstance(node, ast.Name):
        if node.id in tracked and isinstance(node.ctx, ast.Load):
            out.add(node.id)
        return
    child: ast.AST
    for child in ast.iter_child_nodes(node):
        _scan_container_escapes(child, tracked, out, dict_key_only)


def _scan_check(
    nodes: Sequence[ast.AST],
    tracked: frozenset[str],
    dict_key_only: frozenset[str],
) -> set[str]:
    """Return names in `tracked` escaped or mutated inside `nodes`."""
    found: set[str] = set()
    for n in nodes:
        _scan_container_escapes(n, tracked, found, dict_key_only)
    return found


def escaped_container_names(
    nodes: Sequence[ast.AST],
    container_names: Collection[str],
    env: _sql.SqlEnv | None = None,
) -> set[str]:
    """Return tracked container names aliased, passed, closed over, or mutated."""
    if not container_names:
        return set()
    tracked = frozenset(container_names)
    dict_key_only = (
        frozenset(k for k in tracked if isinstance(env.get(k), _sql.DictKeys))
        if env is not None
        else frozenset()
    )
    return _scan_check(nodes, tracked, dict_key_only)


def invalidate_container_escapes(
    stmt: ast.AST, env: _sql.SqlEnv, dict_vars: set[str] | None
) -> None:
    """Drop resolved mutable container SQL when `stmt` escapes or mutates it."""
    if not dict_vars:
        return
    dict_key_only = frozenset(
        k for k in dict_vars if isinstance(env.get(k), _sql.DictKeys)
    )
    escaped: set[str] = set()
    _scan_container_escapes(stmt, frozenset(dict_vars), escaped, dict_key_only)
    if escaped:
        _sql.drop_names(env, escaped)
        dict_vars.difference_update(escaped)


def flush_bind_snaps(
    pending_binds: list[tuple[int, ast.expr]],
    eff_aliases: dict[str, str],
    out_binds: dict[int, tuple[str | None, str | None]],
    limit: int,
) -> None:
    """Snapshot assignment RHS sink aliases before later mutations run."""
    keep_b: list[tuple[int, ast.expr]] = []
    for brank, bnode in pending_binds:
        if brank < limit:
            out_binds[id(bnode)] = (
                _al.exec_alias_method(bnode, eff_aliases),
                _al.dict_key_alias_method(bnode, eff_aliases),
            )
        else:
            keep_b.append((brank, bnode))
    pending_binds[:] = keep_b


def scope_state(
    expr_scopes: tuple[_ast.ExprScope, ...],
    eff_env: _sql.SqlEnv,
    eff_aliases: dict[str, str],
    lam_envs: dict[int, _sql.SqlEnv],
    lam_aliases: dict[int, dict[str, str]],
    lam_drops: dict[int, set[str]] | None = None,
) -> tuple[_sql.SqlEnv, dict[str, str]]:
    """Return active `(env, aliases)` overlaid with lambda-local walruses."""
    lids = [s[1] for s in expr_scopes if s[0] == "lam"]
    if not any(lid in lam_aliases for lid in lids):
        return eff_env, eff_aliases
    s_env, s_a = dict(eff_env), dict(eff_aliases)
    for lid in lids:
        if isinstance(lid, int) and lid in lam_aliases:
            s_env.update(lam_envs[lid])
            for drop_k in set(s_env) - set(lam_envs[lid]):
                s_env.pop(drop_k, None)
            s_a.update(lam_aliases[lid])
            if lam_drops is not None:
                for drop_k in lam_drops.get(lid, ()):
                    s_a.pop(drop_k, None)
    return s_env, s_a


def apply_call_side_effects(
    stmt: ast.AST,
    aliases: dict[str, str],
    fn_effects: dict[str, dict[str, str]],
    env: _sql.SqlEnv | None = None,
    replay: tuple[set[str], set[str], set[str] | None] | None = None,
) -> bool:
    """Replay saved closure/helper side effects at calls inside `stmt`."""
    if not fn_effects:
        return False
    applied = False
    for node in _ast.stmt_nodes(stmt):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            fx_targets: list[str] = [node.func.id] if node.func.id in fn_effects else []
            fn_pfx = f"{_sql.FN_FX_PREFIX}{node.func.id}:"
            for k in list(aliases):
                if (
                    k.startswith(fn_pfx)
                    and (tname := k[len(fn_pfx) :]) in fn_effects
                    and tname not in fx_targets
                ):
                    fx_targets.append(tname)
            for fx_name in fx_targets:
                fx = fn_effects[fx_name]
                applied = True
                for key, val in fx.items():
                    if key.startswith(_sql.SUB_PARAM_PREFIX):
                        idx_s, p_name = key[len(_sql.SUB_PARAM_PREFIX) :].split(":", 1)
                        for arg_expr in _ast.call_effect_targets(
                            node, int(idx_s), p_name
                        ):
                            _al.merge_target_method(aliases, arg_expr, val)
                            names = list(_sql.target_names(arg_expr))
                            if isinstance(arg_expr, ast.Dict):
                                for v in arg_expr.values:
                                    names.extend(_sql.target_names(v))
                            for aname in names:
                                aliases.pop(f"{_sql.FRESH_PREFIX}{aname}", None)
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
                        _sql.merge_aliases(aliases, {key: val})
                        if replay is not None:
                            replay[0].add(key)
                        if ":" not in key:
                            aliases.pop(f"{_sql.FRESH_PREFIX}{key}", None)
                            if env is not None:
                                env.pop(key, None)
                        elif key.startswith(("attr:", "attr*:", _sql.ANY_ATTR_PREFIX)):
                            root = (
                                key.split(":", 1)[1]
                                if key.startswith(_sql.ANY_ATTR_PREFIX)
                                else _sql.attr_key_root(key)
                            )
                            if root is not None:
                                aliases.pop(f"{_sql.FRESH_PREFIX}{root}", None)
    return applied


def merge_fn_side_effects(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    base_aliases: dict[str, str],
    out: dict[str, str],
    global_names: set[str],
    local_bound: set[str],
    param_roots: Collection[str] = frozenset(),
    direct_bound: Collection[str] | None = None,
    *,
    scan_exprs: bool = True,
    scope_effects: dict[str, dict[str, str]] | None = None,
    dropped_out: set[str] | None = None,
) -> set[str]:
    """Propagate `global`, param attr, and non-local container sinks cleanly."""
    fn_aliases = dict(base_aliases)
    fn_env: _sql.SqlEnv = {}
    touched_fresh: set[str] = set()
    non_sub_locals = local_bound if direct_bound is None else direct_bound
    local_roots: dict[str, set[str]] = {}
    sub_mutated_roots: set[str] = set()
    written_keys: set[str] = set()
    pos_by_name = {
        a.arg: idx for idx, a in enumerate([*fn.args.posonlyargs, *fn.args.args])
    }
    stack: list[ast.AST] = list(reversed(fn.body))
    while stack:
        cur = stack.pop()
        replayed = bool(
            scope_effects
            and isinstance(cur, ast.stmt)
            and apply_call_side_effects(
                cur,
                fn_aliases,
                scope_effects,
                fn_env,
                replay=(written_keys, sub_mutated_roots, dropped_out),
            )
        )
        if isinstance(cur, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            _ast.record_effect_assign(cur, local_roots, sub_mutated_roots, written_keys)
            bind_assignment(cur, fn_env, fn_aliases)
        elif isinstance(cur, ast.NamedExpr):
            if alias := _al.exec_alias_method(cur.value, fn_aliases):
                fn_aliases[cur.target.id] = alias
                written_keys.add(cur.target.id)
        elif isinstance(cur, (ast.For, ast.AsyncFor)):
            _al.bind_for_aliases(cur.target, cur.iter, fn_aliases)
            stack.extend(reversed([*cur.body, *cur.orelse]))
        elif isinstance(cur, (ast.With, ast.AsyncWith)):
            for item in cur.items:
                if item.optional_vars is not None:
                    _al.merge_target_method(
                        fn_aliases,
                        item.optional_vars,
                        _al.exec_alias_method(item.context_expr, fn_aliases),
                    )
            stack.extend(reversed(cur.body))
        else:
            if scan_exprs:
                stack.extend(reversed(list(ast.iter_child_nodes(cur))))
            elif isinstance(cur, _ast.COMP_CONTAINER_NODES):
                for block in _sql.child_stmt_blocks(cur):
                    stack.extend(reversed(block))
            if not replayed:
                continue
        if global_names:
            scratch: dict[str, str] = {}
            _ast.copy_global_aliases(scratch, fn_aliases, global_names)
            _sql.merge_aliases(out, scratch)
        for key, val in fn_aliases.items():
            if key in written_keys or base_aliases.get(key) != val:
                if ":" not in key:
                    if key not in non_sub_locals and key not in param_roots:
                        _sql.merge_aliases(out, {key: val})
                    elif key in sub_mutated_roots:
                        for orig in local_roots.get(key, (key,)):
                            if orig in param_roots:
                                idx = _ast.param_effect_slot(fn.args, orig, pos_by_name)
                                _sql.merge_aliases(
                                    out, {f"{_sql.SUB_PARAM_PREFIX}{idx}:{orig}": val}
                                )
                            elif orig not in non_sub_locals and orig not in param_roots:
                                _sql.merge_aliases(out, {orig: val})
                elif key.startswith(("attr:", "attr*:", _sql.ANY_ATTR_PREFIX)):
                    root, orig_roots, wild = _ast.effect_attr_targets(
                        key, local_roots, local_bound
                    )
                    for orig in orig_roots:
                        if orig is not None and orig in param_roots:
                            _sql.merge_aliases(out, {wild: val})
                        elif orig is None or orig not in local_bound:
                            out_key = (
                                key
                                if root is None or orig is None or orig == root
                                else _sa.reroot_attr_key(key, root, orig)
                            )
                            _sql.merge_aliases(out, {out_key: val})
                            if orig is not None:
                                touched_fresh.add(orig)
    return touched_fresh


def collect_global_sinks(
    tree: ast.Module,
    base_aliases: dict[str, str],
    has_global: bool,
    *,
    scan_exprs: bool = True,
) -> dict[str, str]:
    """Propagate DB sink aliases from module helper `global` and attr writes."""
    out: dict[str, str] = {}
    top_fns = _ast.top_callable_defs(tree.body)
    for fn in _sql.iter_def_scopes(tree.body):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        fn_globals = _sql.decl_names(fn, ast.Global, enabled=has_global)
        is_top = fn in top_fns
        if not is_top and not fn_globals:
            continue
        fn_nonlocals = (
            _sql.decl_names(fn, ast.Nonlocal, enabled=True) if is_top else set()
        )
        local_only, param_roots, direct_only = (
            _sa.fn_scope_sets(fn, fn_globals, fn_nonlocals)
            if is_top
            else (set(), frozenset(), None)
        )
        touched = merge_fn_side_effects(
            fn,
            base_aliases if is_top else dict(base_aliases),
            out,
            fn_globals,
            local_only,
            param_roots,
            direct_only,
            scan_exprs=scan_exprs,
        )
        if is_top:
            for root in touched:
                base_aliases.pop(f"{_sql.FRESH_PREFIX}{root}", None)
    return out


def _is_types_or_sys_dict(expr: ast.AST, dict_aliases: Collection[str] = ()) -> bool:
    """True when `expr` references `types.__dict__`, `vars(types)`, or `sys.modules`."""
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
    for node in nodes:
        if (
            isinstance(node, (ast.Assign, ast.AnnAssign))
            and node.value is not None
            and _is_types_or_sys_dict(node.value)
        ):
            tgts = node.targets if isinstance(node, ast.Assign) else [node.target]
            for tgt in tgts:
                dict_aliases.update(_sql.target_names(tgt))
        elif isinstance(node, ast.NamedExpr) and _is_types_or_sys_dict(node.value):
            dict_aliases.add(node.target.id)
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
            if _is_types_or_sys_dict(node.value, dict_aliases):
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
            elif isinstance(fn, ast.Attribute) and (
                (
                    fn.attr in _ast.MUTATING_METHODS
                    and _is_types_or_sys_dict(fn.value, dict_aliases)
                )
                or (
                    fn.attr in {"setitem", "__setitem__", "__setattr__"}
                    and any(
                        _is_types_or_sys_dict(arg, dict_aliases)
                        or (isinstance(arg, ast.Name) and arg.id == "types")
                        for arg in node.args
                    )
                )
            ):
                shadows.update(k for k in ("types", "SimpleNamespace") if k in watched)
        elif isinstance(node, ast.MatchMapping) and node.rest in watched:
            shadows.add(node.rest)
    if has_builtins and saw_builtin and builtin_shadow_fn is not None:
        shadows.update(builtin_shadow_fn(tree, watched))
    return frozenset(shadows)
