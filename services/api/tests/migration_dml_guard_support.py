"""AST and SQL static analyzer backing `test_migration_dml_guard.py`."""

from __future__ import annotations

import ast
import re
import warnings
from collections.abc import Collection, Iterable, Mapping, Sequence

import migration_dml_guard_aliases as _al
import migration_dml_guard_ast as _ast
import migration_dml_guard_patch as _patch
import migration_dml_guard_sa as _sa
import migration_dml_guard_sql as _sql


def _assign_targets(
    targets: list[ast.expr],
    value: ast.AST | None,
    env: _sql.SqlEnv,
    aliases: dict[str, str],
    dict_vars: set[str] | None = None,
    eval_env: _sql.SqlEnv | None = None,
    eval_aliases: dict[str, str] | None = None,
    scope_vars: set[str] | None = None,
    *,
    allow_fresh: bool = True,
    call_overrides: Mapping[int, _sql.SqlVal | None] | None = None,
) -> None:
    """Bind or invalidate target names from an assignment RHS expression."""
    need_copy = eval_env is None and (
        len(targets) > 1 or bool(targets and _sql.is_plain_seq_pair(targets[0], value))
    )
    src_env = dict(env) if need_copy else env if eval_env is None else eval_env
    src_aliases = (
        dict(aliases)
        if need_copy
        else aliases
        if eval_aliases is None
        else eval_aliases
    )
    known_vars = set(src_env) if scope_vars is None else scope_vars
    for target in targets:
        if (
            _sql.is_plain_seq_pair(target, value)
            and isinstance(target, (ast.Tuple, ast.List))
            and isinstance(value, (ast.Tuple, ast.List))
        ):
            for sub_t, sub_v in zip(target.elts, value.elts, strict=True):
                _assign_targets(
                    [sub_t],
                    sub_v,
                    env,
                    aliases,
                    dict_vars,
                    src_env,
                    src_aliases,
                    known_vars,
                    allow_fresh=allow_fresh,
                    call_overrides=call_overrides,
                )
            continue
        if (
            dict_vars is not None
            and isinstance(value, ast.Name)
            and value.id in dict_vars
        ):
            env.pop(value.id, None)
            src_env.pop(value.id, None)
            dict_vars.discard(value.id)
            sql: _sql.SqlVal | None = None
            alias = _al.exec_alias_method(value, src_aliases)
            key_alias = _al.dict_key_alias_method(value, src_aliases)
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
                value, src_env, _sa.sa_refs(src_aliases), call_overrides
            )
            alias = _al.exec_alias_method(value, src_aliases)
            key_alias = _al.dict_key_alias_method(value, src_aliases)
            is_fresh = allow_fresh and _patch.is_isolated_fresh_call(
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


def _bind_assignment(
    stmt: ast.stmt,
    env: _sql.SqlEnv,
    aliases: dict[str, str],
    dict_vars: set[str] | None = None,
    scope_vars: set[str] | None = None,
    call_overrides: Mapping[int, _sql.SqlVal | None] | None = None,
) -> None:
    """Update or invalidate SQL bindings, preserving sink alias tracking."""
    if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
        tgts = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        _assign_targets(
            tgts,
            stmt.value,
            env,
            aliases,
            dict_vars,
            scope_vars=scope_vars,
            allow_fresh=len(tgts) == 1,
            call_overrides=call_overrides,
        )
    elif isinstance(stmt, ast.AugAssign):
        _al.bind_aug_assign(stmt, env, aliases)
    elif isinstance(stmt, ast.Delete | ast.Import | ast.ImportFrom):
        _sa.bind_delete_or_import(stmt, env, aliases)


def _merge_fn_side_effects(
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
            and _al.apply_call_side_effects(
                cur,
                fn_aliases,
                scope_effects,
                fn_env,
                replay=(written_keys, sub_mutated_roots, dropped_out),
            )
        )
        if isinstance(cur, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            _ast.record_effect_assign(cur, local_roots, sub_mutated_roots, written_keys)
            _bind_assignment(cur, fn_env, fn_aliases)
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


def _collect_global_sinks(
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
        touched = _merge_fn_side_effects(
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


_DYN_NS_RE = re.compile(r"\b(?:globals|vars|locals|exec|eval|modules)\b")
_FRESH_CTOR_RE = re.compile(r"\b(?:SimpleNamespace|dict|list|set|tuple)\b")


def migration_dml_violations(source: str, filename: str) -> list[str]:
    """Return violations: `while` loops or unmarked/unresolvable DB DML calls."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        tree = ast.parse(source)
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
    mod_shadows = (
        _sa.scope_introspect_shadows(tree.body)
        | frozenset(mod_decls)
        | _patch.builtin_namespace_shadows(tree)
    )
    line_counts: dict[int, int] = {}
    pending_checks: list[tuple[ast.Call, int, int, str]] = []
    violations: list[str] = []
    mod_effects: dict[str, dict[str, str]] = {}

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
        for root in _merge_fn_side_effects(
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
    ) -> dict[int, _sql.SqlVal | None] | None:
        """Record checked calls and queue unmarked/dynamic calls for marker checks."""
        checked: list[
            tuple[ast.Call, str, frozenset[str], dict[str, str], _sql.SqlEnv, bool]
        ] = []
        arg_sqls: dict[int, _sql.SqlVal | None] = {}
        out_calls: dict[int, _sql.SqlVal | None] = {}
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
            func_snaps: dict[int, tuple[str | None, bool, bool]] = {}
            call_sqls = out_calls
            pending_args: list[
                tuple[int, int, ast.AST, frozenset[str], tuple[_ast.ExprScope, ...]]
            ] = []
            for ev_rank, kind, node, shadows, expr_scopes in events:
                if kind == "ne":
                    _al.flush_arg_snaps(
                        pending_args,
                        eff_env,
                        eff_aliases,
                        arg_sqls,
                        call_sqls,
                        scope_shadows,
                        ev_rank,
                    )
                    assert isinstance(node, ast.NamedExpr)
                    _al.apply_one_named_expr(
                        node,
                        eff_env,
                        eff_aliases,
                        uncond=walrus_uncond[id(node)],
                        eval_aliases=_al.scope_call_aliases(eff_aliases, expr_scopes),
                    )
                    continue
                assert isinstance(node, ast.Call)
                call_a = _al.scope_call_aliases(eff_aliases, expr_scopes)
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
                        eff_env,
                        eff_aliases,
                        arg_sqls,
                        call_sqls,
                        scope_shadows,
                        only_id=id(node),
                    )
                    snap_a = dict(call_a) if not expr_scopes else call_a
                    checked.append(
                        (node, method, shadows, snap_a, dict(eff_env), has_exec)
                    )
                    _ast.bump_line_counts(line_counts, node)
                else:
                    call_sqls[id(node)] = _sa.eval_scoped_sql(
                        node,
                        eff_env,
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
                    _al.apply_call_side_effects(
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
        return out_calls or None

    def check_stmt_calls(
        stmt: ast.stmt,
        env: _sql.SqlEnv,
        aliases: dict[str, str],
        scope_shadows: frozenset[str] = mod_shadows,
        effects: dict[str, dict[str, str]] | None = None,
        seen_aliases: dict[str, str] | None = None,
    ) -> dict[int, _sql.SqlVal | None] | None:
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
        calls = check_expr_calls(
            [root], stmt.lineno, env, aliases, scope_shadows, effects
        )
        _al.apply_named_exprs(
            stmt, env, aliases, scan=has_walrus_or_setattr, apply_calls=False
        )
        if seen_aliases is not None:
            _sql.merge_aliases(seen_aliases, aliases)
        return calls

    def walk_stmts(
        stmts: list[ast.stmt],
        env: _sql.SqlEnv,
        aliases: dict[str, str],
        enclosing_env: _sql.SqlEnv | None = None,
        dict_vars: set[str] | None = None,
        enclosing_dicts: set[str] | None = None,
        *,
        enclosing_aliases: dict[str, str] | None = None,
        enclosing_trailing: Sequence[ast.stmt] = (),
        check_def_calls: bool = True,
        scope_shadows: frozenset[str] = mod_shadows,
        closure_shadows: frozenset[str] = mod_shadows,
        enclosing_vars: Iterable[str] = (),
        scope_effects: dict[str, dict[str, str]] | None = None,
    ) -> dict[str, str]:
        """Walk statements sequentially; return union of DB aliases seen in blocks."""
        local_env = dict(env)
        local_aliases = dict(aliases)
        seen_aliases = dict(aliases)
        local_dicts = set(dict_vars or ())
        local_effects = mod_effects if scope_effects is None else scope_effects
        scope_vars = (
            set(enclosing_vars)
            | set(local_env)
            | _sa.mutated_names(stmts, include_calls=False)
        )

        def walk_block(
            block: list[ast.stmt],
            block_env: _sql.SqlEnv,
            block_aliases: dict[str, str],
            rebound: set[str] | None = None,
            trailing: Sequence[ast.stmt] = (),
        ) -> dict[str, str]:
            """Walk a nested block inheriting dict bindings and merge aliases."""
            block_dicts = local_dicts - rebound if rebound else local_dicts
            block_seen = walk_stmts(
                block,
                block_env,
                block_aliases,
                enclosing_env=enclosing_env,
                dict_vars=block_dicts,
                enclosing_dicts=enclosing_dicts,
                enclosing_aliases=enclosing_aliases,
                enclosing_trailing=trailing,
                scope_shadows=scope_shadows,
                closure_shadows=closure_shadows,
                enclosing_vars=scope_vars,
                scope_effects=local_effects,
            )
            _sql.merge_aliases(local_aliases, block_seen)
            if rebound:
                local_dicts.intersection_update(block_dicts | rebound)
            return block_seen

        def check_header(stmt: ast.stmt) -> None:
            """Check definition-time decorators and defaults when enabled."""
            if check_def_calls:
                check_stmt_calls(
                    stmt,
                    local_env,
                    local_aliases,
                    scope_shadows,
                    seen_aliases=seen_aliases,
                )

        for idx, stmt in enumerate(stmts):
            later_stmts = [*stmts[idx + 1 :], *enclosing_trailing]
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                check_header(stmt)
                _patch.invalidate_fresh_loads(stmt, local_aliases, scope_vars)
                fn_env = dict(enclosing_env if enclosing_env is not None else local_env)
                fn_aliases = dict(local_aliases)
                if enclosing_aliases is not None:
                    _sql.clear_sa_aliases(fn_aliases)
                    for k, v in enclosing_aliases.items():
                        if k.startswith((_sql.SA_MOD_PREFIX, _sql.SA_TEXT_PREFIX)):
                            fn_aliases[k] = v
                later_found = _al.later_aliases(
                    later_stmts, local_aliases, include_sa_imports=True
                )
                _sql.merge_aliases(fn_aliases, later_found)
                nonlocals = _sql.decl_names(stmt, ast.Nonlocal, enabled=has_nonlocal)
                global_names = _sql.decl_names(stmt, ast.Global, enabled=has_global)
                later_nonlocals = (
                    set().union(
                        *(
                            _sql.decl_names(s, ast.Nonlocal, enabled=True)
                            for s in later_stmts
                        )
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
                    fn_aliases,
                    later_found,
                    later_stmts,
                    fn_shared | fn_globals_mutated,
                )
                _ast.copy_global_aliases(fn_aliases, mod_aliases, global_names)
                _ast.clear_alias_names(fn_aliases, fn_args)
                for name, default in _sql.param_default_pairs(stmt.args):
                    if method := _al.exec_alias_method(default, local_aliases):
                        fn_aliases[name] = method
                    if km := _al.dict_key_alias_method(default, local_aliases):
                        fn_aliases[f"{_sql.KEY_ALIAS_PREFIX}{name}"] = km
                fn_shadows = closure_shadows | _sa.scope_introspect_shadows(
                    stmt.body, stmt.args
                )
                fn_dicts = (
                    enclosing_dicts if enclosing_dicts is not None else local_dicts
                ) - fn_rebound
                fn_effects_copy = dict(local_effects)
                fn_seen = walk_stmts(
                    stmt.body,
                    fn_env,
                    fn_aliases,
                    dict_vars=fn_dicts,
                    scope_shadows=fn_shadows,
                    closure_shadows=fn_shadows,
                    enclosing_vars=scope_vars | _sql.arg_names(stmt.args),
                    scope_effects=fn_effects_copy,
                )
                summarize_fn_effects(
                    stmt,
                    fn_aliases,
                    local_aliases,
                    global_names,
                    nonlocals,
                    local_effects,
                )
                if check_def_calls:
                    _sql.drop_names(local_env, nonlocals | global_names | {stmt.name})
                    _sql.clear_sa_aliases(local_aliases, nonlocals | fn_globals_mutated)
                    _sql.clear_alias_name(local_aliases, stmt.name)
                    if ret_sink := _al.fn_sink_return(stmt, fn_seen):
                        local_aliases[f"{_sql.SINK_RET_PREFIX}{stmt.name}"] = ret_sink
                continue
            if isinstance(stmt, ast.ClassDef):
                check_header(stmt)
                _patch.invalidate_fresh_loads(stmt, local_aliases, scope_vars)
                cls_env = dict(local_env)
                cls_mutated = _sa.mutated_names(later_stmts)
                cls_sa_mutated = _sa.mutated_names(later_stmts, include_calls=False)
                _sql.drop_names(cls_env, cls_mutated)
                cls_aliases = _sa.copy_aliases_dropping_sa(
                    local_aliases, cls_sa_mutated, later_stmts
                )
                cls_dicts = local_dicts - cls_mutated
                body_enclosing = enclosing_env if enclosing_env is not None else cls_env
                body_dicts = (
                    enclosing_dicts if enclosing_dicts is not None else cls_dicts
                )
                body_enc_aliases = (
                    enclosing_aliases if enclosing_aliases is not None else cls_aliases
                )
                cls_shadows = closure_shadows | _sa.scope_introspect_shadows(stmt.body)
                _al.bind_class_attrs(stmt, cls_aliases, cls_aliases)
                _sql.merge_aliases(
                    local_aliases,
                    walk_stmts(
                        stmt.body,
                        cls_env,
                        cls_aliases,
                        enclosing_env=body_enclosing,
                        dict_vars=cls_dicts,
                        enclosing_dicts=body_dicts,
                        enclosing_aliases=body_enc_aliases,
                        enclosing_trailing=later_stmts,
                        scope_shadows=cls_shadows,
                        closure_shadows=closure_shadows,
                        enclosing_vars=scope_vars,
                        scope_effects=dict(local_effects),
                    ),
                )
                _al.bind_class_attrs(stmt, cls_aliases, local_aliases)
                _sql.drop_names(
                    local_env,
                    _sql.decl_names(
                        stmt,
                        ast.Nonlocal,
                        ast.Global,
                        enabled=has_global or has_nonlocal,
                    ),
                )
                _sql.merge_aliases(seen_aliases, local_aliases)
                continue
            calls = check_stmt_calls(
                stmt,
                local_env,
                local_aliases,
                scope_shadows,
                local_effects,
                seen_aliases,
            )
            _al.apply_call_side_effects(stmt, local_aliases, local_effects, local_env)
            if has_dyn_ns and _patch.has_dynamic_namespace_write(stmt, ns_roots):
                local_env.clear()
                _sql.clear_sa_aliases(local_aliases)
            _bind_assignment(
                stmt, local_env, local_aliases, local_dicts, scope_vars, calls
            )
            _patch.invalidate_fresh_loads(stmt, local_aliases, scope_vars)
            _sql.merge_aliases(seen_aliases, local_aliases)
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                iter_sql = _sql.eval_sql_expr(
                    stmt.iter, local_env, _sa.sa_refs(local_aliases)
                )
                loop_targets = _sql.target_names(stmt.target)
                body_mutated = _sa.mutated_names(stmt.body)
                body_sa_mutated = _sa.mutated_names(stmt.body, include_calls=False)
                for_env = dict(local_env)
                _sql.drop_names(for_env, body_mutated - loop_targets)
                _ast.invalidate_sql_target(stmt.target, for_env)
                if iter_sql is not None:
                    _sql.bind_target_names(stmt.target, iter_sql, for_env, id(stmt))
                for_aliases = _sa.copy_aliases_dropping_sa(
                    local_aliases, body_sa_mutated, stmt.body
                )
                _ast.clear_alias_names(for_aliases, loop_targets)
                _al.bind_for_aliases(stmt.target, stmt.iter, for_aliases, local_aliases)
                _sql.merge_aliases(
                    for_aliases, _al.later_aliases(stmt.body, for_aliases)
                )
                walk_block(stmt.body, for_env, for_aliases, loop_targets, later_stmts)
                orelse_env = dict(local_env)
                _ast.invalidate_sql_target(stmt.target, orelse_env)
                _sql.drop_names(orelse_env, body_mutated)
                orelse_aliases = _sa.copy_aliases_dropping_sa(
                    local_aliases, body_sa_mutated | loop_targets, stmt.body
                )
                walk_block(
                    stmt.orelse, orelse_env, orelse_aliases, trailing=later_stmts
                )
                _al.invalidate_after_compound(stmt, local_env, local_aliases)
                _sql.merge_aliases(seen_aliases, local_aliases)
            elif isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    case_names = _sql.pattern_bound_names(case.pattern)
                    case_env = dict(local_env)
                    _sql.drop_names(case_env, case_names)
                    case_aliases = dict(local_aliases)
                    _ast.clear_alias_names(case_aliases, case_names)
                    if case.guard is not None:
                        check_expr_calls(
                            [case.guard],
                            getattr(case.guard, "lineno", stmt.lineno),
                            case_env,
                            case_aliases,
                            scope_shadows,
                        )
                        _al.apply_named_exprs(
                            case.guard,
                            case_env,
                            case_aliases,
                            scan=has_walrus_or_setattr,
                            apply_calls=False,
                        )
                    walk_block(
                        case.body, case_env, case_aliases, case_names, later_stmts
                    )
                _al.invalidate_after_compound(stmt, local_env, local_aliases)
                _sql.merge_aliases(seen_aliases, local_aliases)
            elif isinstance(stmt, (ast.Try, ast.TryStar)):

                def walk_try_branch(
                    block: list[ast.stmt],
                    drop_env: set[str],
                    drop_sa: set[str],
                    src_nodes: list[ast.stmt],
                    rebound: set[str] | None = None,
                    trailing_stmts: Sequence[ast.stmt] = later_stmts,
                ) -> None:
                    """Walk try handler/orelse/finally with SA/SQL drops."""
                    if not block:
                        return
                    b_env = dict(local_env)
                    _sql.drop_names(b_env, drop_env)
                    b_aliases = _sa.copy_aliases_dropping_sa(
                        local_aliases, drop_sa, src_nodes, drop_fresh=rebound or ()
                    )
                    walk_block(block, b_env, b_aliases, rebound, trailing_stmts)

                walk_block(stmt.body, local_env, local_aliases, trailing=later_stmts)
                try_mut = _sa.mutated_names(stmt.body)
                try_sa = _sa.mutated_names(stmt.body, include_calls=False)
                handlers: list[ast.stmt] = []
                for handler in stmt.handlers:
                    h_names = {handler.name} if handler.name else set()
                    walk_try_branch(
                        handler.body,
                        try_mut | h_names,
                        try_sa | h_names,
                        stmt.body,
                        h_names,
                    )
                    handlers.extend(handler.body)
                walk_try_branch(stmt.orelse, try_mut, try_sa, stmt.body)
                pre_fin = [*stmt.body, *handlers, *stmt.orelse]
                walk_try_branch(
                    stmt.finalbody,
                    _sa.mutated_names(pre_fin),
                    _sa.mutated_names(pre_fin, include_calls=False),
                    pre_fin,
                )
                _al.invalidate_after_compound(stmt, local_env, local_aliases)
                _sql.merge_aliases(seen_aliases, local_aliases)
            elif child_blocks := list(_sql.child_stmt_blocks(stmt)):
                block_seens: list[dict[str, str]] = []
                for block in child_blocks:
                    child_env, child_aliases = dict(local_env), dict(local_aliases)
                    if isinstance(stmt, (ast.With, ast.AsyncWith)):
                        for item in stmt.items:
                            if item.optional_vars is not None:
                                _ast.invalidate_sql_target(
                                    item.optional_vars, child_env
                                )
                                wnames = _sql.target_names(item.optional_vars)
                                child_aliases = _sa.copy_aliases_dropping_sa(
                                    child_aliases, wnames, drop_fresh=wnames
                                )
                                _al.merge_target_method(
                                    child_aliases,
                                    item.optional_vars,
                                    _al.exec_alias_method(
                                        item.context_expr, local_aliases
                                    ),
                                )
                    if isinstance(stmt, ast.While):
                        _sql.drop_names(child_env, _sa.mutated_names(stmt.body))
                        _sql.clear_sa_aliases(
                            child_aliases,
                            _sa.mutated_names(stmt.body, include_calls=False),
                        )
                        _sa.drop_sa_attr_and_star(stmt.body, child_aliases)
                    block_seens.append(
                        walk_block(
                            block, child_env, child_aliases, trailing=later_stmts
                        )
                    )
                _al.invalidate_after_compound(stmt, local_env, local_aliases)
                _sa.merge_branch_sa_aliases(stmt, block_seens, local_aliases)
                _sql.merge_aliases(seen_aliases, local_aliases)
        _sql.clear_sa_aliases(seen_aliases)
        seen_aliases.update(_ast.sa_only(local_aliases))
        return seen_aliases

    # Pass 1: evaluate top-level statements and definition headers in order.
    mod_env: _sql.SqlEnv = {}
    mod_aliases: dict[str, str] = (
        {_sql.SA_DISABLED_KEY: "1"}
        if has_dyn_ns or ("sqlalchemy" in source and _patch.is_sa_monkeypatched(tree))
        else {}
    )
    if _FRESH_CTOR_RE.search(source):
        for cname in _patch.collect_fresh_shadows(
            tree, _patch.ISOLATED_CTOR_NAMES | _ast.SAFE_FRESH_NAMES | {"types"}
        ):
            mod_aliases[f"{_sql.FRESH_SHADOW_PREFIX}{cname}"] = "1"
    mod_dicts: set[str] = set()
    mod_vars = _sa.mutated_names(tree.body, include_calls=False)
    top_defs: list[tuple[int, ast.stmt, dict[str, str]]] = []
    for top_idx, top in enumerate(tree.body):
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            check_stmt_calls(top, mod_env, mod_aliases, effects=mod_effects)
            _patch.invalidate_fresh_loads(top, mod_aliases, mod_vars)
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
            top_seen = walk_stmts(
                [top],
                mod_env,
                mod_aliases,
                dict_vars=mod_dicts,
                enclosing_trailing=tree.body[top_idx + 1 :],
                enclosing_vars=mod_vars,
            )
            _sql.merge_aliases(mod_aliases, top_seen)
            _al.invalidate_after_compound(top, mod_env, mod_aliases)
            if isinstance(top, ast.Try) and _sql.SA_DISABLED_KEY not in mod_aliases:
                mod_aliases.update(_sa.guaranteed_try_imports(top))
            elif isinstance(top, ast.If) and _sql.SA_DISABLED_KEY not in mod_aliases:
                mod_aliases.update(_ast.sa_only(top_seen))
        else:
            calls = check_stmt_calls(top, mod_env, mod_aliases, effects=mod_effects)
            _al.apply_call_side_effects(top, mod_aliases, mod_effects, mod_env)
            _bind_assignment(top, mod_env, mod_aliases, mod_dicts, mod_vars, calls)
            _patch.invalidate_fresh_loads(top, mod_aliases, mod_vars)
    global_rebound = _sa.assigned_global_names(tree, has_global, include_calls=True)
    _sql.drop_names(
        mod_env,
        global_rebound | _sa.mutated_container_globals(tree, has_global=has_global),
    )
    _sql.clear_sa_aliases(
        mod_aliases, _sa.assigned_global_names(tree, has_global, include_calls=False)
    )
    _sql.merge_aliases(
        mod_aliases,
        _collect_global_sinks(tree, mod_aliases, has_global, scan_exprs=has_walrus),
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
        walk_stmts(
            [top],
            mod_env,
            top_aliases,
            dict_vars=mod_dicts,
            check_def_calls=False,
            enclosing_trailing=tree.body[top_idx + 1 :],
            enclosing_vars=mod_vars,
        )
    for call, stmt_line, stmt_calls_count, method in pending_checks:
        if not _sql.call_has_bounded_marker(
            call, stmt_line, stmt_calls_count, line_counts, bounded_lines, source_lines
        ):
            violations.append(
                f"{filename}:{call.lineno}: "
                f"DML or dynamic SQL in {method}() needs `# bounded: <why>`"
            )
    return violations
