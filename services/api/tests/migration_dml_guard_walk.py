"""Scoped walk state and assignment target binders for DML guard."""

from __future__ import annotations

import ast
from collections.abc import Collection, Iterable, Mapping, Sequence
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
    escaped_out: set[str] | None = None
    closure_defs: list[ast.AST] | None = None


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
    closures: list[ast.AST]
    branch_escaped: set[str] | None = None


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
        need_snap = True
        if (
            dict_vars is not None
            and isinstance(value, ast.Name)
            and value.id in dict_vars
        ):
            env.pop(value.id, None)
            src_env.pop(value.id, None)
            dict_vars.discard(value.id)
            sql: _sql.SqlVal | None = None
            is_fresh = False
        elif value is None or isinstance(value, ast.Constant):
            need_snap = False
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
            is_fresh = ctx.allow_fresh and _ast.is_isolated_fresh_call(
                value, src_aliases, known_vars
            )
        if need_snap and value is not None:
            alias, key_alias = snapped or (
                _al.exec_alias_method(value, src_aliases),
                _al.dict_key_alias_method(value, src_aliases),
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
            stack: list[tuple[ast.expr, bool]] = [(value, False)]
            while stack:
                sub, in_key = stack.pop()
                if (
                    sub is not value
                    and (snap := ctx.alias_overrides.get(id(sub))) is not None
                    and (snap[0] is not None or snap[1] is not None)
                ):
                    m_alias = None if in_key else snap[0]
                    m_key = (
                        _sql.combine_sink_methods(snap[0], snap[1])
                        if in_key
                        else snap[1]
                    )
                    for cur_t in _ast.unpack_assign_targets(target):
                        _al.assign_leaf_target(
                            cur_t,
                            m_alias,
                            m_key,
                            aliases,
                            src_aliases,
                            clear=False,
                            rhs=sub,
                        )
                if isinstance(sub, (ast.Tuple, ast.List, ast.Set)):
                    stack.extend((elt, in_key) for elt in sub.elts)
                elif isinstance(sub, ast.Dict):
                    for k_expr, v_expr in zip(sub.keys, sub.values, strict=True):
                        if k_expr is not None:
                            stack.append((k_expr, True))
                        stack.append((v_expr, in_key))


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
CONTAINER_BUILTINS = frozenset(
    _SCALAR_CONTAINER_BUILTINS | _ITER_CONTAINER_BUILTINS | {"set", "frozenset"}
)


def _iter_container_source(
    it: ast.AST,
    tracked: frozenset[str],
    shadowed: frozenset[str],
    *,
    allow_dict_values: bool = True,
) -> str | None:
    """Return tracked container name if `it` is a read-only iteration source."""
    if isinstance(it, ast.Name) and it.id in tracked:
        return it.id
    if (
        isinstance(it, ast.Call)
        and not it.args
        and not it.keywords
        and isinstance(it.func, ast.Attribute)
        and (
            it.func.attr == "keys"
            or (allow_dict_values and it.func.attr in _FOR_ITER_CONTAINER_METHODS)
        )
        and isinstance(it.func.value, ast.Name)
        and it.func.value.id in tracked
    ):
        return it.func.value.id
    if (
        isinstance(it, ast.Call)
        and isinstance(it.func, ast.Name)
        and it.func.id in _ITER_CONTAINER_BUILTINS
        and it.func.id not in shadowed
        and len(it.args) == 1
        and not it.keywords
        and isinstance(it.args[0], ast.Name)
        and it.args[0].id in tracked
    ):
        return it.args[0].id
    return None


def _scan_target_writes(
    target: ast.expr,
    tracked: frozenset[str],
    out: set[str],
    dict_key_only: frozenset[str],
    shadowed: frozenset[str],
) -> None:
    """Flag tracked containers mutated via subscript/attr targets."""
    for leaf in _ast.iter_write_leaf_targets([target]):
        if tracked and isinstance(leaf, (ast.Attribute, ast.Subscript)):
            _scan_container_escapes(leaf, tracked, out, dict_key_only, shadowed)


def _scan_fn_late_escapes(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    tracked: frozenset[str],
    out: set[str],
    dict_key_only: frozenset[str],
    shadowed: frozenset[str],
) -> None:
    """Scan late-bound function body statements while skipping local shadows."""
    rebounds = _sql.arg_names(node.args) | _sa.direct_name_rebounds(node.body)
    local = rebounds - (
        _sql.decl_names(node, ast.Global, enabled=True)
        | _sql.decl_names(node, ast.Nonlocal, enabled=True)
    )
    if sub_t := tracked - local:
        sub_dk, sub_sh = (
            dict_key_only & sub_t,
            shadowed | (rebounds & CONTAINER_BUILTINS),
        )
        for child_stmt in node.body:
            _scan_container_escapes(child_stmt, sub_t, out, sub_dk, sub_sh)


def _scan_container_escapes(
    node: ast.AST,
    tracked: frozenset[str],
    out: set[str],
    dict_key_only: frozenset[str] = frozenset(),
    shadowed: frozenset[str] = frozenset(),
    shallow_blocks: bool = False,
) -> None:
    """Collect tracked container names accessed outside read-only iter/scalar uses."""
    if shallow_blocks and isinstance(
        node, (ast.If, ast.With, ast.AsyncWith, ast.Try, ast.TryStar, ast.Match)
    ):
        if isinstance(node, ast.If):
            headers: Sequence[ast.AST] = (node.test,)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            headers = [
                e
                for i in node.items
                for e in (i.context_expr, i.optional_vars)
                if e is not None
            ]
        elif isinstance(node, (ast.Try, ast.TryStar)):
            headers = [h.type for h in node.handlers if h.type is not None]
        else:
            headers = [node.subject] + [
                e for c in node.cases for e in (c.pattern, c.guard) if e is not None
            ]
        for h in headers:
            _scan_container_escapes(h, tracked, out, dict_key_only, shadowed)
        return
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for dec in node.decorator_list:
            _scan_container_escapes(dec, tracked, out, dict_key_only, shadowed)
        for dflt in node.args.defaults:
            _scan_container_escapes(dflt, tracked, out, dict_key_only, shadowed)
        for kw_dflt in node.args.kw_defaults:
            if kw_dflt is not None:
                _scan_container_escapes(kw_dflt, tracked, out, dict_key_only, shadowed)
        _scan_fn_late_escapes(node, tracked, out, dict_key_only, shadowed)
        return
    if isinstance(node, ast.ClassDef):
        for sub in (*node.bases, *node.keywords, *node.decorator_list, *node.body):
            _scan_container_escapes(sub, tracked, out, dict_key_only, shadowed)
        return
    if isinstance(node, ast.Lambda):
        lam_args = _sql.arg_names(node.args)
        sub_tracked = tracked - lam_args
        if sub_tracked:
            sub_sh = shadowed | (lam_args & CONTAINER_BUILTINS)
            _scan_container_escapes(
                node.body, sub_tracked, out, dict_key_only & sub_tracked, sub_sh
            )
        for sub in ast.iter_child_nodes(node.args):
            _scan_container_escapes(sub, tracked, out, dict_key_only, shadowed)
        return
    if isinstance(node, (ast.For, ast.AsyncFor)):
        iter_name = _iter_container_source(node.iter, tracked, shadowed)
        if iter_name is None:
            _scan_container_escapes(node.iter, tracked, out, dict_key_only, shadowed)
        else:
            loop_tgts = frozenset(_sql.target_names(node.target))
            if loop_tgts & _sa.mutated_names(node.body):
                out.add(iter_name)
        for branch in (node.body, node.orelse):
            for child_stmt in branch:
                _scan_container_escapes(
                    child_stmt, tracked, out, dict_key_only, shadowed
                )
        _scan_target_writes(node.target, tracked, out, dict_key_only, shadowed)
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
                _scan_container_escapes(arg, tracked, out, dict_key_only, shadowed)
            return
        if (
            isinstance(fn, ast.Name)
            and fn.id not in shadowed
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
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
        gens = node.generators
        comp_locals: set[str] = set()
        for idx, gen in enumerate(gens):
            cur_t = tracked if idx == 0 else tracked - comp_locals
            cur_dk = dict_key_only if idx == 0 else dict_key_only & cur_t
            cur_sh = (
                shadowed if idx == 0 else shadowed | (comp_locals & CONTAINER_BUILTINS)
            )
            if cur_t and (
                _iter_container_source(gen.iter, cur_t, cur_sh, allow_dict_values=False)
                is None
            ):
                _scan_container_escapes(gen.iter, cur_t, out, cur_dk, cur_sh)
            _scan_target_writes(gen.target, cur_t, out, cur_dk, cur_sh)
            comp_locals.update(_sql.target_names(gen.target))
            sub_t = tracked - comp_locals
            sub_dk, sub_sh = (
                dict_key_only & sub_t,
                shadowed | (comp_locals & CONTAINER_BUILTINS),
            )
            for cond in gen.ifs if sub_t else ():
                _scan_container_escapes(cond, sub_t, out, sub_dk, sub_sh)
        sub_t = tracked - comp_locals
        sub_dk, sub_sh = (
            dict_key_only & sub_t,
            shadowed | (comp_locals & CONTAINER_BUILTINS),
        )
        elts = (node.key, node.value) if isinstance(node, ast.DictComp) else (node.elt,)
        for elt in elts if sub_t else ():
            _scan_container_escapes(elt, sub_t, out, sub_dk, sub_sh)
        return
    if (
        isinstance(node, ast.Subscript)
        and isinstance(node.ctx, ast.Load)
        and isinstance(node.value, ast.Name)
        and node.value.id in tracked
        and not isinstance(node.slice, ast.Slice)
    ):
        _scan_container_escapes(node.slice, tracked, out, dict_key_only, shadowed)
        return
    if isinstance(node, ast.Name):
        if node.id in tracked and isinstance(node.ctx, ast.Load):
            out.add(node.id)
        return
    child: ast.AST
    for child in ast.iter_child_nodes(node):
        _scan_container_escapes(child, tracked, out, dict_key_only, shadowed)


def _scan_check(
    nodes: Sequence[ast.AST],
    tracked: frozenset[str],
    dict_key_only: frozenset[str],
    shadowed: frozenset[str] = frozenset(),
) -> set[str]:
    """Return names in `tracked` escaped or mutated inside `nodes`."""
    found: set[str] = set()
    for n in nodes:
        _scan_container_escapes(n, tracked, found, dict_key_only, shadowed)
    return found


def escaped_container_names(
    nodes: Sequence[ast.AST],
    container_names: Collection[str],
    env: _sql.SqlEnv | None = None,
    shadowed: Collection[str] = (),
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
    return _scan_check(nodes, tracked, dict_key_only, frozenset(shadowed))


def invalidate_container_escapes(
    stmt: ast.AST,
    env: _sql.SqlEnv,
    dict_vars: set[str] | None,
    shadowed: Collection[str] = (),
    *,
    shallow_blocks: bool = False,
) -> set[str]:
    """Drop resolved mutable container SQL when `stmt` escapes or mutates it."""
    if not dict_vars:
        return set()
    dict_key_only = frozenset(
        k for k in dict_vars if isinstance(env.get(k), _sql.DictKeys)
    )
    escaped: set[str] = set()
    _scan_container_escapes(
        stmt,
        frozenset(dict_vars),
        escaped,
        dict_key_only,
        frozenset(shadowed),
        shallow_blocks=shallow_blocks,
    )
    if escaped:
        _sql.drop_names(env, escaped)
        dict_vars.difference_update(escaped)
    return escaped


def _scan_closure_late_escapes(
    cdef: ast.AST,
    tracked: frozenset[str],
    out: set[str],
    dict_key_only: frozenset[str],
    shadowed: frozenset[str],
) -> None:
    """Scan late-bound closure bodies while skipping eager headers and defaults."""
    if isinstance(cdef, (ast.FunctionDef, ast.AsyncFunctionDef)):
        _scan_fn_late_escapes(cdef, tracked, out, dict_key_only, shadowed)
    elif isinstance(cdef, ast.Lambda):
        lam_args = _sql.arg_names(cdef.args)
        if sub_t := tracked - lam_args:
            _scan_container_escapes(
                cdef.body,
                sub_t,
                out,
                dict_key_only & sub_t,
                shadowed | (lam_args & CONTAINER_BUILTINS),
            )
    elif isinstance(cdef, ast.ClassDef):
        stack: list[ast.AST] = list(cdef.body)
        while stack:
            cur = stack.pop()
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                _scan_closure_late_escapes(cur, tracked, out, dict_key_only, shadowed)
            else:
                stack.extend(ast.iter_child_nodes(cur))


def invalidate_prior_closures(
    stmt: ast.AST,
    closure_defs: list[ast.AST],
    newly_tracked: set[str],
    env: _sql.SqlEnv,
    dicts: set[str],
    escaped_out: set[str] | None,
    shadows: Collection[str],
) -> None:
    """Drop newly tracked containers captured by prior closures and record lambdas."""
    for node in _ast.stmt_nodes(stmt):
        if isinstance(node, ast.Lambda):
            closure_defs.append(node)
    if newly_tracked and closure_defs:
        pending, sh = set(newly_tracked), frozenset(shadows)
        for cdef in closure_defs:
            dk = frozenset(k for k in pending if isinstance(env.get(k), _sql.DictKeys))
            esc: set[str] = set()
            _scan_closure_late_escapes(cdef, frozenset(pending), esc, dk, sh)
            if esc:
                _sql.drop_names(env, esc)
                dicts.difference_update(esc)
                pending.difference_update(esc)
                if escaped_out is not None:
                    escaped_out.update(esc)
                if not pending:
                    break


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


def _is_get_bind(node: ast.AST | None) -> bool:
    """True when `node` is a bare `op.get_bind()` call."""
    return (
        isinstance(node, ast.Call)
        and not node.args
        and not node.keywords
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get_bind"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "op"
    )


_NAMED_BINDERS = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.ExceptHandler,
    ast.MatchAs,
    ast.MatchStar,
)


def _root_name(node: ast.AST) -> str | None:
    """Return the name under an attribute, subscript or call chain."""
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Call)):
        node = node.func if isinstance(node, ast.Call) else node.value
    return node.id if isinstance(node, ast.Name) else None


def _db_handle_names(tree: ast.AST) -> frozenset[str]:
    """Return `op` and names bound only to `op.get_bind()`, used only as `name.attr`."""
    binds: dict[str, list[ast.AST | None]] = {}
    seen: set[int] = set()
    attr_roots: set[int] = set()
    misused: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            tgts = node.targets if isinstance(node, ast.Assign) else [node.target]
            if len(tgts) == 1 and isinstance(tgts[0], ast.Name):
                binds.setdefault(tgts[0].id, []).append(node.value)
                seen.add(id(tgts[0]))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                if a.name == "*":
                    return frozenset()
                is_op = isinstance(node, ast.ImportFrom) and node.module == "alembic"
                binds.setdefault(a.asname or a.name.split(".")[0], []).append(
                    node if is_op and a.name == "op" and not a.asname else None
                )
        elif isinstance(node, ast.Attribute):
            if isinstance(node.ctx, ast.Load):
                attr_roots.add(id(node.value))
            elif (root := _root_name(node)) is not None:
                misused.add(root)
        elif isinstance(node, ast.arg):
            binds.setdefault(node.arg, []).append(None)
        elif isinstance(node, _NAMED_BINDERS) and node.name:
            binds.setdefault(node.name, []).append(None)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            binds.setdefault(node.rest, []).append(None)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            if id(node) not in seen:
                binds.setdefault(node.id, []).append(None)
        elif isinstance(node, ast.Name) and id(node) not in attr_roots:
            misused.add(node.id)
    if "op" in misused or not all(
        isinstance(v, ast.ImportFrom) for v in binds.get("op", [None])
    ):
        return frozenset()
    return frozenset(
        {"op"}
        | {
            n
            for n, vals in binds.items()
            if n not in misused and all(map(_is_get_bind, vals))
        }
    )


def sink_only_names(tree: ast.AST) -> frozenset[str]:
    """Return names whose every load is a positional argument of a DB-handle sink."""
    handles = _db_handle_names(tree)
    sink_args = {
        id(arg)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _sql.CHECKED_METHODS
        and (
            (isinstance(node.func.value, ast.Name) and node.func.value.id in handles)
            or ("op" in handles and _is_get_bind(node.func.value))
        )
        for arg in node.args
    }
    ok: set[str] = set()
    other: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            other.add(node.target.id)
        elif isinstance(node, ast.Assign) and len(node.targets) > 1:
            other.update(n for t in node.targets for n in _sql.target_names(t))
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            (ok if id(node) in sink_args else other).add(node.id)
    return frozenset(ok - other)
