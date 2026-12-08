"""AST and SQL static analyzer backing `test_migration_dml_guard.py`."""

from __future__ import annotations

import ast
import re
import warnings
from collections.abc import Sequence
from dataclasses import replace

import migration_dml_guard_aliases as _al
import migration_dml_guard_ast as _ast
import migration_dml_guard_patch as _patch
import migration_dml_guard_sa as _sa
import migration_dml_guard_sql as _sql
from migration_dml_guard_fresh import collect_fresh_shadows
from migration_dml_guard_walk import (
    CONTAINER_BUILTINS,
    AssignCtx,
    BlockState,
    WalkCtx,
    apply_call_side_effects,
    bind_assignment,
    collect_global_sinks,
    escaped_container_names,
    flush_bind_snaps,
    invalidate_container_escapes,
    invalidate_prior_closures,
    merge_fn_side_effects,
    scope_state,
    sink_only_names,
)

_DYN_NS_RE = re.compile(r"\b(?:globals|vars|locals|exec|eval|modules)\b")
_FRESH_CTOR_RE = re.compile(r"\b(?:SimpleNamespace|dict|list|set|tuple)\b")


def migration_dml_violations(source: str, filename: str) -> list[str]:
    """Return violations: `while` loops or unmarked/unresolvable DB DML calls."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        tree = ast.parse(source)
    token = _sql.SINK_ONLY_NAMES.set(sink_only_names(tree))
    try:
        return _tree_violations(source, filename, tree)
    finally:
        _sql.SINK_ONLY_NAMES.reset(token)


def _tree_violations(source: str, filename: str, tree: ast.Module) -> list[str]:
    """Walk one parsed migration and return its violations."""
    source_lines = source.splitlines()
    bounded_lines = _sql.bounded_comment_lines(source)
    has_global, has_nonlocal = "global" in source, "nonlocal" in source
    has_walrus = ":=" in source
    has_walrus_or_setattr = has_walrus or "setattr" in source
    has_dyn_ns = bool(_DYN_NS_RE.search(source)) and _patch.has_dynamic_namespace_write(
        tree
    )
    ns_roots = _patch.dynamic_namespace_roots(tree) if has_dyn_ns else ()
    mod_decls = (
        _sql.decl_names(tree, ast.Global, enabled=has_global) & _ast.INTROSPECT_CALLS
    )
    has_builtins = "builtins" in source or "setattr" in source
    has_sys = "sys" in source or "modules" in source
    mod_shadows = (
        _sa.scope_introspect_shadows(tree.body)
        | frozenset(mod_decls)
        | (_patch.builtin_namespace_shadows(tree) if has_builtins else frozenset())
    )
    line_counts: dict[int, int] = {}
    pending_checks: list[tuple[ast.Call, int, int, str]] = []
    violations: list[str] = []
    mod_effects: dict[str, dict[str, str]] = {}

    container_shadows_cache: frozenset[str] | None = None

    def get_container_shadows() -> frozenset[str]:
        """Lazily collect shadowed container builtins when tracked containers exist."""
        nonlocal container_shadows_cache
        if container_shadows_cache is None:
            container_shadows_cache = collect_fresh_shadows(
                tree,
                CONTAINER_BUILTINS,
                has_builtins=has_builtins,
                builtin_shadow_fn=_patch.builtin_namespace_shadows,
            )
        return container_shadows_cache

    def summarize_fn_effects(
        fn: ast.FunctionDef | ast.AsyncFunctionDef,
        fn_aliases: dict[str, str],
        out_aliases: dict[str, str],
        global_names: set[str],
        nonlocal_names: set[str],
        scope_effects: dict[str, dict[str, str]],
    ) -> None:
        """Collect helper side effects into `out_aliases` and `scope_effects`."""
        local_only, param_roots, direct_only = _sa.fn_scope_sets(
            fn, global_names, nonlocal_names
        )
        fx: dict[str, str] = {}
        dropped: set[str] = set()
        for root in merge_fn_side_effects(
            fn,
            fn_aliases,
            fx,
            global_names | nonlocal_names,
            local_only,
            param_roots,
            direct_only,
            scan_exprs=has_walrus,
            scope_effects=scope_effects,
            dropped_out=dropped,
        ):
            out_aliases.pop(f"{_sql.FRESH_PREFIX}{root}", None)
        mut_or_dropped = _sa.mutated_names(fn.body) | dropped
        for g_mut in (global_names | nonlocal_names) & mut_or_dropped:
            fx[f"drop:{g_mut}"] = "1"
        if not fx:
            scope_effects.pop(fn.name, None)
            return
        scope_effects[fn.name] = fx
        out_aliases[f"{_sql.FN_FX_PREFIX}{fn.name}:{fn.name}"] = "1"
        sink_fx = {
            k: v
            for k, v in fx.items()
            if not k.startswith((_sql.SUB_PARAM_PREFIX, "drop:"))
        }
        _sql.merge_aliases(out_aliases, sink_fx)

    def check_expr_calls(
        roots: Sequence[ast.AST],
        stmt_line: int,
        env: _sql.SqlEnv,
        aliases: dict[str, str],
        scope_shadows: frozenset[str] = mod_shadows,
        effects: dict[str, dict[str, str]] | None = None,
    ) -> tuple[
        dict[int, _sql.SqlVal | None] | None,
        dict[int, tuple[str | None, str | None]] | None,
    ]:
        """Record checked calls and queue unmarked/dynamic calls for marker checks."""
        checked: list[
            tuple[ast.Call, str, frozenset[str], dict[str, str], _sql.SqlEnv, bool]
        ] = []
        arg_sqls: dict[int, _sql.SqlVal | None] = {}
        out_calls: dict[int, _sql.SqlVal | None] = {}
        out_binds: dict[int, tuple[str | None, str | None]] = {}
        effect_names = _ast.effect_target_names(aliases, effects, _sql.FN_FX_PREFIX)
        for root in roots:
            fast_calls, events, walrus_uncond, ranks = _ast.scoped_call_plan(
                root, has_walrus, effect_names
            )
            if fast_calls is not None:
                for node, shadows, expr_scopes in fast_calls:
                    assert isinstance(node, ast.Call)
                    call_a = _al.scope_call_aliases(aliases, expr_scopes)
                    if (
                        method := _al.checked_call_method(
                            node, call_a, scope_shadows | shadows
                        )
                    ) is not None:
                        has_exec = _al.exec_alias_method(node.func, call_a) is not None
                        checked.append((node, method, shadows, call_a, env, has_exec))
                        _ast.bump_line_counts(line_counts, node)
                continue
            assert events is not None
            eff_env, eff_aliases = dict(env), dict(aliases)
            lam_envs: dict[int, _sql.SqlEnv] = {}
            lam_aliases: dict[int, dict[str, str]] = {}
            lam_drops: dict[int, set[str]] = {}
            func_snaps: dict[int, tuple[str | None, bool, bool]] = {}
            call_sqls = out_calls
            pending_args: list[
                tuple[int, int, ast.AST, frozenset[str], tuple[_ast.ExprScope, ...]]
            ] = []
            pending_binds: list[tuple[int, ast.expr]] = []
            if isinstance(root, (ast.Assign, ast.AnnAssign)) and root.value is not None:
                p_stack: list[tuple[ast.expr, ast.expr]] = [
                    (t, root.value)
                    for t in (
                        root.targets if isinstance(root, ast.Assign) else [root.target]
                    )
                ]
                while p_stack:
                    pt, pv = p_stack.pop()
                    if (
                        _sql.is_plain_seq_pair(pt, pv)
                        and isinstance(pt, (ast.Tuple, ast.List))
                        and isinstance(pv, (ast.Tuple, ast.List))
                    ):
                        p_stack.extend(zip(pt.elts, pv.elts, strict=True))
                    elif isinstance(pv, (ast.Tuple, ast.List, ast.Set)):
                        pending_binds.append((ranks.get(id(pv), 0), pv))
                        p_stack.extend(
                            (pt, elt)
                            for elt in pv.elts
                            if not isinstance(elt, ast.Constant)
                        )
                    elif isinstance(pv, ast.Dict):
                        pending_binds.append((ranks.get(id(pv), 0), pv))
                        for k_expr, v_expr in zip(pv.keys, pv.values, strict=True):
                            if k_expr is not None and not isinstance(
                                k_expr, ast.Constant
                            ):
                                p_stack.append((pt, k_expr))
                            if not isinstance(v_expr, ast.Constant):
                                p_stack.append((pt, v_expr))
                    elif not isinstance(pv, ast.Constant):
                        pending_binds.append((ranks.get(id(pv), 0), pv))

            for ev_rank, kind, node, shadows, expr_scopes in events:
                lids = [s[1] for s in expr_scopes if s[0] == "lam"]
                cur_lid = lids[-1] if lids and isinstance(lids[-1], int) else None
                if kind == "ne":
                    if cur_lid is None:
                        _al.flush_arg_snaps(
                            pending_args,
                            eff_env,
                            eff_aliases,
                            arg_sqls,
                            call_sqls,
                            scope_shadows,
                            ev_rank,
                        )
                        flush_bind_snaps(pending_binds, eff_aliases, out_binds, ev_rank)
                        t_env, t_a = eff_env, eff_aliases
                    else:
                        if cur_lid not in lam_aliases:
                            b_env, b_a = scope_state(
                                expr_scopes[:-1],
                                eff_env,
                                eff_aliases,
                                lam_envs,
                                lam_aliases,
                                lam_drops,
                            )
                            lam_envs[cur_lid] = dict(b_env)
                            lam_aliases[cur_lid] = dict(b_a)
                        t_env, t_a = lam_envs[cur_lid], lam_aliases[cur_lid]
                        _al.flush_arg_snaps(
                            pending_args,
                            t_env,
                            t_a,
                            arg_sqls,
                            call_sqls,
                            scope_shadows,
                            ev_rank,
                        )
                    assert isinstance(node, ast.NamedExpr)
                    before_a = set(t_a)
                    _al.apply_one_named_expr(
                        node,
                        t_env,
                        t_a,
                        uncond=walrus_uncond[id(node)],
                        eval_aliases=_al.scope_call_aliases(t_a, expr_scopes),
                    )
                    if cur_lid is not None:
                        after_a = set(t_a)
                        drops = lam_drops.setdefault(cur_lid, set())
                        drops.update(before_a - after_a)
                        drops.difference_update(after_a)
                    continue
                assert isinstance(node, ast.Call)
                s_env, s_a = scope_state(
                    expr_scopes,
                    eff_env,
                    eff_aliases,
                    lam_envs,
                    lam_aliases,
                    lam_drops,
                )
                call_a = _al.scope_call_aliases(s_a, expr_scopes)
                if kind == "func":
                    method = _al.checked_call_method(
                        node, call_a, scope_shadows | shadows
                    )
                    has_exec = (
                        method is not None
                        and _al.exec_alias_method(node.func, call_a) is not None
                    )
                    func_sa = _sql.is_sa_text_call(
                        node.func, _sa.sa_refs(call_a, shadows | scope_shadows)
                    )
                    func_snaps[id(node)] = (method, has_exec, func_sa)
                    if has_exec and (arg := _sql.execute_sql_arg(node)) is not None:
                        pending_args.append(
                            (ranks.get(id(arg), 0), id(node), arg, shadows, expr_scopes)
                        )
                    continue
                method, has_exec, func_sa = func_snaps[id(node)]
                if method is not None:
                    _al.flush_arg_snaps(
                        pending_args,
                        s_env,
                        s_a,
                        arg_sqls,
                        call_sqls,
                        scope_shadows,
                        only_id=id(node),
                    )
                    snap_a = dict(call_a) if not expr_scopes else call_a
                    checked.append(
                        (node, method, shadows, snap_a, dict(s_env), has_exec)
                    )
                    _ast.bump_line_counts(line_counts, node)
                else:
                    call_sqls[id(node)] = _sa.eval_scoped_sql(
                        node,
                        s_env,
                        call_a,
                        shadows,
                        scope_shadows,
                        call_sqls,
                        func_sa,
                    )
                if (
                    effects
                    and isinstance(node.func, ast.Name)
                    and node.func.id in effect_names
                ):
                    _al.flush_arg_snaps(
                        pending_args,
                        eff_env,
                        eff_aliases,
                        arg_sqls,
                        call_sqls,
                        scope_shadows,
                        ev_rank,
                    )
                    flush_bind_snaps(pending_binds, eff_aliases, out_binds, ev_rank)
                    apply_call_side_effects(
                        node,
                        eff_aliases,
                        effects,
                        eff_env,
                    )
        for call, method, shadows, call_aliases, node_env, has_exec in checked:
            if method in _sql.ALWAYS_BOUNDED_METHODS or not has_exec:
                needs_marker = True
            else:
                arg = None if id(call) in arg_sqls else _sql.execute_sql_arg(call)
                sql = (
                    arg_sqls[id(call)]
                    if id(call) in arg_sqls
                    else None
                    if arg is None
                    else _sa.eval_scoped_sql(arg, node_env, call_aliases, shadows)
                )
                needs_marker = sql is None or _sql.has_val_top_level_dml(sql)
            if needs_marker:
                pending_checks.append((call, stmt_line, len(checked), method))
        return (out_calls or None), (out_binds or None)

    def check_stmt_calls(
        stmt: ast.stmt,
        env: _sql.SqlEnv,
        aliases: dict[str, str],
        scope_shadows: frozenset[str] = mod_shadows,
        effects: dict[str, dict[str, str]] | None = None,
        seen_aliases: dict[str, str] | None = None,
    ) -> tuple[
        dict[int, _sql.SqlVal | None] | None,
        dict[int, tuple[str | None, str | None]] | None,
    ]:
        """Apply call/walrus side effects and check calls owned by `stmt`."""
        _al.apply_named_exprs(
            stmt, env, aliases, scan=has_walrus_or_setattr, apply_walrus=False
        )
        if seen_aliases is not None:
            _sql.merge_aliases(seen_aliases, aliases)
        if isinstance(stmt, ast.While):
            violations.append(
                f"{filename}:{stmt.lineno}: while loop is forbidden in migrations"
            )
        root: ast.AST = stmt.subject if isinstance(stmt, ast.Match) else stmt
        res = check_expr_calls(
            [root], stmt.lineno, env, aliases, scope_shadows, effects
        )
        _al.apply_named_exprs(
            stmt, env, aliases, scan=has_walrus_or_setattr, apply_calls=False
        )
        if seen_aliases is not None:
            _sql.merge_aliases(seen_aliases, aliases)
        return res

    def _walk_block(
        st: BlockState,
        block: list[ast.stmt],
        b_env: _sql.SqlEnv,
        b_aliases: dict[str, str],
        rebound: set[str] | None = None,
        trailing: Sequence[ast.stmt] = (),
        escaped_out: set[str] | None = None,
        closure_base: Sequence[ast.AST] | None = None,
    ) -> dict[str, str]:
        """Walk a nested block and join definitions only after its branch."""
        closures = st.closures if closure_base is None else list(closure_base)
        b_dicts = st.dicts - rebound if rebound else st.dicts
        block_esc: set[str] = set()
        ctx = replace(
            st.ctx,
            dict_vars=b_dicts,
            enclosing_trailing=trailing,
            enclosing_vars=st.vars,
            scope_effects=st.effects,
            check_def_calls=True,
            escaped_out=block_esc,
            closure_defs=closures,
        )
        seen = walk_stmts(block, b_env, b_aliases, ctx)
        if closure_base is not None:
            st.closures.extend(closures[len(closure_base) :])
        _sql.merge_aliases(st.aliases, seen)
        if block_esc:
            if st.branch_escaped is not None:
                st.branch_escaped.update(block_esc)
            if escaped_out is not None:
                escaped_out.update(block_esc)
        if rebound:
            st.dicts.intersection_update(b_dicts | rebound)
        return seen

    def _check_def_header(st: BlockState, stmt: ast.stmt) -> None:
        """Check definition-time decorators and defaults when enabled."""
        if st.ctx.check_def_calls:
            check_stmt_calls(
                stmt, st.env, st.aliases, st.ctx.scope_shadows, seen_aliases=st.seen
            )

    def _walk_fn_stmt(
        st: BlockState,
        stmt: ast.FunctionDef | ast.AsyncFunctionDef,
        later_stmts: list[ast.stmt],
    ) -> None:
        """Walk a nested function definition with closure and sink isolation."""
        _check_def_header(st, stmt)
        _ast.invalidate_fresh_loads(stmt, st.aliases, st.vars)
        if st.ctx.check_def_calls:
            esc = invalidate_container_escapes(
                stmt, st.env, st.dicts, get_container_shadows() if st.dicts else ()
            )
            if esc and st.ctx.escaped_out is not None:
                st.ctx.escaped_out.update(esc)
        ctx = st.ctx
        fn_env = dict(ctx.enclosing_env if ctx.enclosing_env is not None else st.env)
        fn_aliases = dict(st.aliases)
        if ctx.enclosing_aliases is not None:
            _sql.clear_sa_aliases(fn_aliases)
            for k, v in ctx.enclosing_aliases.items():
                if k.startswith((_sql.SA_MOD_PREFIX, _sql.SA_TEXT_PREFIX)):
                    fn_aliases[k] = v
        later_found = _al.later_aliases(
            later_stmts, st.aliases, include_sa_imports=True
        )
        _sql.merge_aliases(fn_aliases, later_found)
        nonlocals = _sql.decl_names(stmt, ast.Nonlocal, enabled=has_nonlocal)
        global_names = _sql.decl_names(stmt, ast.Global, enabled=has_global)
        later_nonlocals = (
            set().union(
                *(_sql.decl_names(s, ast.Nonlocal, enabled=True) for s in later_stmts)
            )
            if has_nonlocal
            else set()
        )
        fn_globals_mutated = global_names & _sa.mutated_names(
            stmt.body, include_calls=False
        )
        fn_args = _sql.arg_names(stmt.args)
        fn_shared = fn_args | nonlocals | later_nonlocals
        fn_rebound = fn_shared | global_names | _sa.mutated_names(later_stmts)
        fn_sa_rebound = (
            fn_shared
            | fn_globals_mutated
            | _sa.mutated_names(later_stmts, include_calls=False)
        )
        _sql.drop_names(fn_env, fn_rebound)
        _sql.clear_sa_aliases(fn_aliases, fn_sa_rebound)
        _sa.drop_sa_attr_and_star(later_stmts, fn_aliases)
        _sa.merge_later_sa_aliases(
            fn_aliases, later_found, later_stmts, fn_shared | fn_globals_mutated
        )
        _ast.copy_global_aliases(fn_aliases, mod_aliases, global_names)
        _ast.clear_alias_names(fn_aliases, fn_args)
        for name, default in _sql.param_default_pairs(stmt.args):
            if method := _al.exec_alias_method(default, st.aliases):
                fn_aliases[name] = method
            if km := _al.dict_key_alias_method(default, st.aliases):
                fn_aliases[f"{_sql.KEY_ALIAS_PREFIX}{name}"] = km
        fn_shadows = ctx.closure_shadows | _sa.scope_introspect_shadows(
            stmt.body, stmt.args
        )
        fn_dicts = (
            ctx.enclosing_dicts if ctx.enclosing_dicts is not None else st.dicts
        ) - fn_rebound
        fn_seen = walk_stmts(
            stmt.body,
            fn_env,
            fn_aliases,
            WalkCtx(
                dict_vars=fn_dicts,
                scope_shadows=fn_shadows,
                closure_shadows=fn_shadows,
                enclosing_vars=st.vars | fn_args,
                scope_effects=dict(st.effects),
                closure_defs=None,
            ),
        )
        summarize_fn_effects(
            stmt, fn_aliases, st.aliases, global_names, nonlocals, st.effects
        )
        if ctx.check_def_calls:
            _sql.drop_names(st.env, nonlocals | global_names | {stmt.name})
            _sql.clear_sa_aliases(st.aliases, nonlocals | fn_globals_mutated)
            _sql.clear_alias_name(st.aliases, stmt.name)
            if ret_sink := _al.fn_sink_return(stmt, fn_seen):
                st.aliases[f"{_sql.SINK_RET_PREFIX}{stmt.name}"] = ret_sink

    def _walk_cls_stmt(
        st: BlockState, stmt: ast.ClassDef, later_stmts: list[ast.stmt]
    ) -> None:
        """Walk a class definition body while keeping enclosing bindings separate."""
        _check_def_header(st, stmt)
        _ast.invalidate_fresh_loads(stmt, st.aliases, st.vars)
        if st.ctx.check_def_calls:
            esc = invalidate_container_escapes(
                stmt, st.env, st.dicts, get_container_shadows() if st.dicts else ()
            )
            if esc and st.ctx.escaped_out is not None:
                st.ctx.escaped_out.update(esc)
        ctx = st.ctx
        cls_env = dict(st.env)
        cls_mutated = _sa.mutated_names(later_stmts)
        cls_sa_mutated = _sa.mutated_names(later_stmts, include_calls=False)
        _sql.drop_names(cls_env, cls_mutated)
        cls_aliases = _sa.copy_aliases_dropping_sa(
            st.aliases, cls_sa_mutated, later_stmts
        )
        cls_dicts = st.dicts - cls_mutated
        _al.bind_class_attrs(stmt, cls_aliases, cls_aliases)
        cls_ctx = replace(
            ctx,
            enclosing_env=cls_env if ctx.enclosing_env is None else ctx.enclosing_env,
            dict_vars=cls_dicts,
            enclosing_dicts=(
                cls_dicts if ctx.enclosing_dicts is None else ctx.enclosing_dicts
            ),
            enclosing_aliases=(
                cls_aliases if ctx.enclosing_aliases is None else ctx.enclosing_aliases
            ),
            enclosing_trailing=later_stmts,
            check_def_calls=True,
            scope_shadows=ctx.closure_shadows | _sa.scope_introspect_shadows(stmt.body),
            enclosing_vars=st.vars,
            scope_effects=dict(st.effects),
            closure_defs=None,
        )
        _sql.merge_aliases(
            st.aliases, walk_stmts(stmt.body, cls_env, cls_aliases, cls_ctx)
        )
        _al.bind_class_attrs(stmt, cls_aliases, st.aliases)
        _sql.drop_names(
            st.env,
            _sql.decl_names(
                stmt, ast.Nonlocal, ast.Global, enabled=has_global or has_nonlocal
            ),
        )
        _sql.merge_aliases(st.seen, st.aliases)

    def _walk_for_stmt(
        st: BlockState, stmt: ast.For | ast.AsyncFor, later_stmts: list[ast.stmt]
    ) -> None:
        """Walk `for`/`async for` body and `orelse` branches cleanly."""
        iter_sql = _sql.eval_sql_expr(stmt.iter, st.env, _sa.sa_refs(st.aliases))
        loop_targets = _sql.target_names(stmt.target)
        body_mutated = _sa.mutated_names(stmt.body)
        iter_mutated = body_mutated | escaped_container_names(
            stmt.body, st.dicts, st.env, get_container_shadows() if st.dicts else ()
        )
        iter_refs = {n.id for n in ast.walk(stmt.iter) if isinstance(n, ast.Name)}
        if iter_refs & iter_mutated:
            iter_sql = None
            _sql.drop_names(st.env, iter_refs & iter_mutated)
            st.dicts.difference_update(iter_mutated)
        body_sa_mutated = _sa.mutated_names(stmt.body, include_calls=False)
        for_env = dict(st.env)
        _sql.drop_names(for_env, body_mutated - loop_targets)
        _ast.invalidate_sql_target(stmt.target, for_env)
        if iter_sql is not None:
            _sql.bind_target_names(stmt.target, iter_sql, for_env, id(stmt))
        for_aliases = _sa.copy_aliases_dropping_sa(
            st.aliases, body_sa_mutated, stmt.body
        )
        _ast.clear_alias_names(for_aliases, loop_targets)
        _al.bind_for_aliases(stmt.target, stmt.iter, for_aliases, st.aliases)
        _sql.merge_aliases(for_aliases, _al.later_aliases(stmt.body, for_aliases))
        _walk_block(st, stmt.body, for_env, for_aliases, loop_targets, later_stmts)
        orelse_env = dict(st.env)
        _ast.invalidate_sql_target(stmt.target, orelse_env)
        _sql.drop_names(orelse_env, body_mutated)
        orelse_aliases = _sa.copy_aliases_dropping_sa(
            st.aliases, body_sa_mutated | loop_targets, stmt.body
        )
        _walk_block(st, stmt.orelse, orelse_env, orelse_aliases, trailing=later_stmts)

    def _walk_match_stmt(
        st: BlockState, stmt: ast.Match, later_stmts: list[ast.stmt]
    ) -> None:
        """Walk every `match` case guard and body cleanly."""
        closure_base = tuple(st.closures)
        for case in stmt.cases:
            case_names = _sql.pattern_bound_names(case.pattern)
            case_env = dict(st.env)
            _sql.drop_names(case_env, case_names)
            case_aliases = dict(st.aliases)
            _ast.clear_alias_names(case_aliases, case_names)
            if case.guard is not None:
                check_expr_calls(
                    [case.guard],
                    getattr(case.guard, "lineno", stmt.lineno),
                    case_env,
                    case_aliases,
                    st.ctx.scope_shadows,
                    st.effects,
                )
                apply_call_side_effects(case.guard, case_aliases, st.effects, case_env)
                _al.apply_named_exprs(
                    case.guard,
                    case_env,
                    case_aliases,
                    scan=has_walrus_or_setattr,
                    apply_calls=False,
                )
            _walk_block(
                st,
                case.body,
                case_env,
                case_aliases,
                case_names,
                later_stmts,
                closure_base=closure_base,
            )

    def _walk_try_stmt(
        st: BlockState, stmt: ast.Try | ast.TryStar, later_stmts: list[ast.stmt]
    ) -> None:
        """Walk `try` body, except handlers, `orelse`, and `finalbody`."""

        def walk_try_branch(
            block: list[ast.stmt],
            drop_env: set[str],
            drop_sa: set[str],
            src_nodes: list[ast.stmt],
            rebound: set[str] | None = None,
            escaped_out: set[str] | None = None,
            closure_base: Sequence[ast.AST] | None = None,
        ) -> None:
            """Walk one try branch with dropped SQL and SA bindings."""
            if not block:
                return
            b_env = dict(st.env)
            _sql.drop_names(b_env, drop_env)
            b_aliases = _sa.copy_aliases_dropping_sa(
                st.aliases, drop_sa, src_nodes, drop_fresh=rebound or ()
            )
            _walk_block(
                st,
                block,
                b_env,
                b_aliases,
                rebound,
                later_stmts,
                escaped_out=escaped_out,
                closure_base=closure_base,
            )

        try_esc: set[str] = set()
        _walk_block(
            st, stmt.body, st.env, st.aliases, trailing=later_stmts, escaped_out=try_esc
        )
        try_mut = _sa.mutated_names(stmt.body) | try_esc
        try_sa = _sa.mutated_names(stmt.body, include_calls=False)
        pre_esc = set(try_esc)
        try_closures = tuple(st.closures)
        # Except-star handlers may all execute; ordinary handlers are exclusive.
        handler_closures = try_closures if isinstance(stmt, ast.Try) else None
        handlers: list[ast.stmt] = []
        for handler in stmt.handlers:
            h_names = {handler.name} if handler.name else set()
            walk_try_branch(
                handler.body,
                try_mut | h_names,
                try_sa | h_names,
                stmt.body,
                h_names,
                escaped_out=pre_esc,
                closure_base=handler_closures,
            )
            handlers.extend(handler.body)
        walk_try_branch(
            stmt.orelse,
            try_mut,
            try_sa,
            stmt.body,
            escaped_out=pre_esc,
            closure_base=try_closures,
        )
        pre_fin = [*stmt.body, *handlers, *stmt.orelse]
        walk_try_branch(
            stmt.finalbody,
            _sa.mutated_names(pre_fin) | pre_esc,
            _sa.mutated_names(pre_fin, include_calls=False),
            pre_fin,
        )

    def _walk_other_compound(
        st: BlockState,
        stmt: ast.stmt,
        child_blocks: list[list[ast.stmt]],
        later_stmts: list[ast.stmt],
    ) -> list[dict[str, str]]:
        """Walk `if`, `with`/`async with`, and `while` compound blocks."""
        block_seens: list[dict[str, str]] = []
        closure_base = tuple(st.closures) if isinstance(stmt, ast.If) else None
        for block in child_blocks:
            child_env, child_aliases = dict(st.env), dict(st.aliases)
            if isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    if item.optional_vars is not None:
                        _ast.invalidate_sql_target(item.optional_vars, child_env)
                        wnames = _sql.target_names(item.optional_vars)
                        child_aliases = _sa.copy_aliases_dropping_sa(
                            child_aliases, wnames, drop_fresh=wnames
                        )
                        _al.merge_target_method(
                            child_aliases,
                            item.optional_vars,
                            _al.exec_alias_method(item.context_expr, st.aliases),
                        )
            if isinstance(stmt, ast.While):
                _sql.drop_names(child_env, _sa.mutated_names(stmt.body))
                _sql.clear_sa_aliases(
                    child_aliases, _sa.mutated_names(stmt.body, include_calls=False)
                )
                _sa.drop_sa_attr_and_star(stmt.body, child_aliases)
            block_seens.append(
                _walk_block(
                    st,
                    block,
                    child_env,
                    child_aliases,
                    trailing=later_stmts,
                    closure_base=closure_base,
                )
            )
        return block_seens

    def walk_stmts(
        stmts: list[ast.stmt],
        env: _sql.SqlEnv,
        aliases: dict[str, str],
        ctx: WalkCtx,
    ) -> dict[str, str]:
        """Walk statements sequentially; return union of DB aliases seen in blocks."""
        local_env = dict(env)
        st = BlockState(
            env=local_env,
            aliases=dict(aliases),
            seen=dict(aliases),
            dicts=set(ctx.dict_vars or ()),
            effects=mod_effects if ctx.scope_effects is None else ctx.scope_effects,
            vars=(
                set(ctx.enclosing_vars)
                | set(local_env)
                | _sa.mutated_names(stmts, include_calls=False)
            ),
            ctx=ctx,
            closures=ctx.closure_defs if ctx.closure_defs is not None else [],
        )
        for idx, stmt in enumerate(stmts):
            later_stmts = [*stmts[idx + 1 :], *ctx.enclosing_trailing]
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                st.closures.append(stmt)
                _walk_fn_stmt(st, stmt, later_stmts)
            elif isinstance(stmt, ast.ClassDef):
                st.closures.append(stmt)
                _walk_cls_stmt(st, stmt, later_stmts)
            else:
                calls, bind_snaps = check_stmt_calls(
                    stmt, st.env, st.aliases, ctx.scope_shadows, st.effects, st.seen
                )
                eff_node = stmt.subject if isinstance(stmt, ast.Match) else stmt
                apply_call_side_effects(eff_node, st.aliases, st.effects, st.env)
                if has_dyn_ns and _patch.has_dynamic_namespace_write(stmt, ns_roots):
                    st.env.clear()
                    _sql.clear_sa_aliases(st.aliases)
                esc = invalidate_container_escapes(
                    stmt,
                    st.env,
                    st.dicts,
                    get_container_shadows() if st.dicts else (),
                    shallow_blocks=isinstance(
                        stmt,
                        (
                            ast.If,
                            ast.With,
                            ast.AsyncWith,
                            ast.Try,
                            ast.TryStar,
                            ast.Match,
                        ),
                    ),
                )
                if esc and ctx.escaped_out is not None:
                    ctx.escaped_out.update(esc)
                pre_dicts = set(st.dicts)
                bind_assignment(
                    stmt,
                    st.env,
                    st.aliases,
                    st.dicts,
                    AssignCtx(
                        scope_vars=st.vars,
                        call_overrides=calls,
                        alias_overrides=bind_snaps,
                    ),
                )
                added_dicts = st.dicts - pre_dicts
                invalidate_prior_closures(
                    stmt,
                    st.closures,
                    added_dicts,
                    st.env,
                    st.dicts,
                    ctx.escaped_out,
                    get_container_shadows() if added_dicts else (),
                )
                _ast.invalidate_fresh_loads(stmt, st.aliases, st.vars)
                _sql.merge_aliases(st.seen, st.aliases)
                block_seens: list[dict[str, str]] | None = None
                stmt_esc: set[str] = set()
                st.branch_escaped = stmt_esc
                try:
                    if isinstance(stmt, (ast.For, ast.AsyncFor)):
                        _walk_for_stmt(st, stmt, later_stmts)
                    elif isinstance(stmt, ast.Match):
                        _walk_match_stmt(st, stmt, later_stmts)
                    elif isinstance(stmt, (ast.Try, ast.TryStar)):
                        _walk_try_stmt(st, stmt, later_stmts)
                    elif child_blocks := list(_sql.child_stmt_blocks(stmt)):
                        block_seens = _walk_other_compound(
                            st, stmt, child_blocks, later_stmts
                        )
                    else:
                        continue
                finally:
                    st.branch_escaped = None
                _al.invalidate_after_compound(stmt, st.env, st.aliases)
                if stmt_esc:
                    _sql.drop_names(st.env, stmt_esc)
                    st.dicts.difference_update(stmt_esc)
                    if ctx.escaped_out is not None:
                        ctx.escaped_out.update(stmt_esc)
                if block_seens is not None:
                    _sa.merge_branch_sa_aliases(stmt, block_seens, st.aliases)
                _sql.merge_aliases(st.seen, st.aliases)
        _sql.clear_sa_aliases(st.seen)
        st.seen.update(_ast.sa_only(st.aliases))
        return st.seen

    # Pass 1: evaluate top-level statements and definition headers in order.
    mod_env: _sql.SqlEnv = {}
    mod_aliases: dict[str, str] = (
        {_sql.SA_DISABLED_KEY: "1"}
        if has_dyn_ns
        or (
            "sqlalchemy" in source
            and _patch.is_sa_monkeypatched(
                tree, has_sys=has_sys, has_builtins=has_builtins
            )
        )
        else {}
    )
    if _FRESH_CTOR_RE.search(source):
        for cname in collect_fresh_shadows(
            tree,
            _ast.ISOLATED_CTOR_NAMES | _ast.SAFE_FRESH_NAMES | {"types"},
            has_builtins=has_builtins,
            builtin_shadow_fn=_patch.builtin_namespace_shadows,
        ):
            mod_aliases[f"{_sql.FRESH_SHADOW_PREFIX}{cname}"] = "1"
    mod_dicts: set[str] = set()
    mod_closures: list[ast.AST] = []
    mod_vars = _sa.mutated_names(tree.body, include_calls=False)
    top_defs: list[tuple[int, ast.stmt, dict[str, str]]] = []
    for top_idx, top in enumerate(tree.body):
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            mod_closures.append(top)
            check_stmt_calls(top, mod_env, mod_aliases, effects=mod_effects)
            _ast.invalidate_fresh_loads(top, mod_aliases, mod_vars)
            mod_env.pop(top.name, None)
            _sql.clear_alias_name(mod_aliases, top.name)
            snap_sa = _ast.sa_only(mod_aliases)
            if isinstance(top, ast.ClassDef):
                _al.bind_class_attrs(top, mod_aliases, mod_aliases)
            elif top.name not in {"upgrade", "downgrade"}:
                fn_g = _sql.decl_names(top, ast.Global, enabled=has_global)
                fn_nl = _sql.decl_names(top, ast.Nonlocal, enabled=has_nonlocal)
                summarize_fn_effects(
                    top, mod_aliases, mod_aliases, fn_g, fn_nl, mod_effects
                )
                top_body_a = dict(mod_aliases)
                _sql.merge_aliases(top_body_a, _al.later_aliases(top.body, top_body_a))
                if ret_m := _al.fn_sink_return(top, top_body_a):
                    mod_aliases[f"{_sql.SINK_RET_PREFIX}{top.name}"] = ret_m
            top_defs.append((top_idx, top, snap_sa))
        elif isinstance(top, _ast.COMPOUND_STMT_TYPES):
            top_escaped: set[str] = set()
            mod_ctx = WalkCtx(
                dict_vars=mod_dicts,
                enclosing_trailing=tree.body[top_idx + 1 :],
                scope_shadows=mod_shadows,
                closure_shadows=mod_shadows,
                enclosing_vars=mod_vars,
                escaped_out=top_escaped,
                closure_defs=mod_closures,
            )
            top_seen = walk_stmts([top], mod_env, mod_aliases, mod_ctx)
            _sql.merge_aliases(mod_aliases, top_seen)
            _al.invalidate_after_compound(top, mod_env, mod_aliases)
            if top_escaped:
                _sql.drop_names(mod_env, top_escaped)
                mod_dicts.difference_update(top_escaped)
            if isinstance(top, ast.Try) and _sql.SA_DISABLED_KEY not in mod_aliases:
                mod_aliases.update(_sa.guaranteed_try_imports(top))
            elif isinstance(top, ast.If) and _sql.SA_DISABLED_KEY not in mod_aliases:
                mod_aliases.update(_ast.sa_only(top_seen))
        else:
            calls, bind_snaps = check_stmt_calls(
                top, mod_env, mod_aliases, effects=mod_effects
            )
            eff_node = top.subject if isinstance(top, ast.Match) else top
            apply_call_side_effects(eff_node, mod_aliases, mod_effects, mod_env)
            invalidate_container_escapes(
                top, mod_env, mod_dicts, get_container_shadows() if mod_dicts else ()
            )
            pre_mod_dicts = set(mod_dicts)
            bind_assignment(
                top,
                mod_env,
                mod_aliases,
                mod_dicts,
                AssignCtx(
                    scope_vars=mod_vars,
                    call_overrides=calls,
                    alias_overrides=bind_snaps,
                ),
            )
            added_mod_dicts = mod_dicts - pre_mod_dicts
            invalidate_prior_closures(
                top,
                mod_closures,
                added_mod_dicts,
                mod_env,
                mod_dicts,
                None,
                get_container_shadows() if added_mod_dicts else (),
            )
            _ast.invalidate_fresh_loads(top, mod_aliases, mod_vars)
    global_rebound = _sa.assigned_global_names(tree, has_global, include_calls=True)
    mod_escaped = escaped_container_names(
        [
            top
            for _, top, _ in top_defs
            if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        ],
        mod_dicts,
        mod_env,
        get_container_shadows() if mod_dicts else (),
    )
    _sql.drop_names(
        mod_env,
        global_rebound
        | _sa.mutated_container_globals(tree, has_global=has_global)
        | mod_escaped,
    )
    _sql.clear_sa_aliases(
        mod_aliases, _sa.assigned_global_names(tree, has_global, include_calls=False)
    )
    _sql.merge_aliases(
        mod_aliases,
        collect_global_sinks(tree, mod_aliases, has_global, scan_exprs=has_walrus),
    )
    if has_dyn_ns:
        mod_env.clear()
    else:
        mod_env.update(
            _al.collect_helper_returns(
                tree, mod_env, mod_aliases, skip_names=global_rebound
            )
        )

    # Pass 2: walk every function and class entrypoint with finalized bindings.
    for top_idx, top, snap_sa in top_defs:
        top_aliases = dict(mod_aliases)
        alive_sa = {k: v for k, v in snap_sa.items() if k in top_aliases}
        _sql.clear_sa_aliases(top_aliases)
        top_aliases.update(alive_sa)
        p2_ctx = WalkCtx(
            dict_vars=mod_dicts,
            check_def_calls=False,
            enclosing_trailing=tree.body[top_idx + 1 :],
            scope_shadows=mod_shadows,
            closure_shadows=mod_shadows,
            enclosing_vars=mod_vars,
        )
        walk_stmts([top], mod_env, top_aliases, p2_ctx)
    for call, stmt_line, stmt_calls_count, method in pending_checks:
        if not _sql.call_has_bounded_marker(
            call, stmt_line, stmt_calls_count, line_counts, bounded_lines, source_lines
        ):
            violations.append(
                f"{filename}:{call.lineno}: "
                f"DML or dynamic SQL in {method}() needs `# bounded: <why>`"
            )
    return violations
