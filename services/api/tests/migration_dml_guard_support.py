"""AST and SQL static analyzer backing `test_migration_dml_guard.py`."""

from __future__ import annotations

import ast
import re
import warnings
from collections.abc import Collection, Iterable, Sequence

from migration_dml_guard_aliases import (
    ISOLATED_CTOR_NAMES,
    apply_call_side_effects,
    assign_leaf_into_aliases,
    assign_leaf_target,
    bind_class_attrs,
    bind_for_aliases,
    dict_key_alias_method,
    exec_alias_method,
    fn_sink_return,
    invalidate_fresh_loads,
    is_isolated_fresh_call,
    later_aliases,
    merge_target_method,
)
from migration_dml_guard_aliases import (
    apply_named_exprs as _apply_named_exprs,
)
from migration_dml_guard_aliases import (
    bind_aug_assign as _bind_aug_assign,
)
from migration_dml_guard_aliases import (
    bind_delete_or_import as _bind_delete_or_import,
)
from migration_dml_guard_aliases import (
    checked_call_method as _checked_call_method,
)
from migration_dml_guard_aliases import (
    collect_helper_returns as _collect_helper_returns,
)
from migration_dml_guard_aliases import (
    invalidate_after_compound as _invalidate_after_compound,
)
from migration_dml_guard_aliases import (
    reroot_attr_key as _reroot_attr_key,
)
from migration_dml_guard_sa import (
    INTROSPECT_CALLS,
    assigned_global_names,
    collect_fresh_shadows,
    copy_aliases_dropping_sa,
    direct_name_rebounds,
    drop_sa_attr_and_star,
    guaranteed_try_imports,
    has_dynamic_namespace_write,
    is_sa_monkeypatched,
    merge_branch_sa_aliases,
    merge_later_sa_aliases,
    mutated_container_globals,
    mutated_names,
    scope_introspect_shadows,
    stmt_nodes_scoped,
)
from migration_dml_guard_sa import (
    invalidate_sql_target as _invalidate_sql_target,
)
from migration_dml_guard_sa import (
    sa_refs as _sa_refs,
)
from migration_dml_guard_sql import (
    ALWAYS_BOUNDED_METHODS,
    ANY_ATTR_PREFIX,
    FRESH_PREFIX,
    FRESH_SHADOW_PREFIX,
    KEY_ALIAS_PREFIX,
    SA_DISABLED_KEY,
    SA_MOD_PREFIX,
    SA_TEXT_PREFIX,
    SINK_RET_PREFIX,
    SUB_PARAM_PREFIX,
    SqlEnv,
    SqlVal,
    arg_names,
    attr_alias_key,
    attr_key_root,
    bounded_comment_lines,
    call_has_bounded_marker,
    child_stmt_blocks,
    clear_alias_name,
    clear_sa_aliases,
    copy_global_aliases,
    decl_names,
    eval_sql_expr,
    has_val_top_level_dml,
    is_plain_seq_pair,
    iter_def_scopes,
    merge_aliases,
    obj_dict_target,
    param_default_pairs,
    pattern_bound_names,
    subscript_root_name,
    target_names,
    top_callable_defs,
)
from migration_dml_guard_sql import (
    bind_target_names as _bind_target_names,
)
from migration_dml_guard_sql import (
    drop_names as _drop_names,
)
from migration_dml_guard_sql import (
    execute_sql_arg as _execute_sql_arg,
)


def _assign_targets(
    targets: list[ast.expr],
    value: ast.AST | None,
    env: SqlEnv,
    aliases: dict[str, str],
    dict_vars: set[str] | None = None,
    eval_env: SqlEnv | None = None,
    eval_aliases: dict[str, str] | None = None,
    scope_vars: set[str] | None = None,
    *,
    allow_fresh: bool = True,
) -> None:
    """Bind or invalidate target names from an assignment RHS expression."""
    src_env = dict(env) if eval_env is None else eval_env
    src_aliases = dict(aliases) if eval_aliases is None else eval_aliases
    known_vars = set(src_env) if scope_vars is None else scope_vars
    for target in targets:
        if (
            is_plain_seq_pair(target, value)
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
            sql: SqlVal | None = None
        else:
            sql = (
                None
                if value is None
                else eval_sql_expr(value, src_env, _sa_refs(src_aliases))
            )
        alias = None if value is None else exec_alias_method(value, src_aliases)
        key_alias = None if value is None else dict_key_alias_method(value, src_aliases)
        _invalidate_sql_target(target, env)
        if isinstance(target, ast.Name):
            if dict_vars is not None:
                dict_vars.discard(target.id)
                if isinstance(value, ast.Dict) and sql is not None:
                    dict_vars.add(target.id)
            if sql is not None:
                env[target.id] = sql
            assign_leaf_target(
                target,
                alias,
                key_alias,
                aliases,
                src_aliases,
                value is not None,
                rhs=value,
            )
            if (
                allow_fresh
                and value is not None
                and is_isolated_fresh_call(value, src_aliases, known_vars)
            ):
                aliases[f"{FRESH_PREFIX}{target.id}"] = "1"
            elif value is not None:
                aliases.pop(f"{FRESH_PREFIX}{target.id}", None)
        elif value is not None:
            assign_leaf_into_aliases(
                target, alias, key_alias, aliases, src_aliases, rhs=value
            )


def _bind_assignment(
    stmt: ast.stmt,
    env: SqlEnv,
    aliases: dict[str, str],
    dict_vars: set[str] | None = None,
    scope_vars: set[str] | None = None,
) -> None:
    """Update or invalidate SQL bindings, preserving sink alias tracking."""
    if isinstance(stmt, ast.Assign):
        _assign_targets(
            stmt.targets,
            stmt.value,
            env,
            aliases,
            dict_vars,
            scope_vars=scope_vars,
            allow_fresh=len(stmt.targets) == 1,
        )
    elif isinstance(stmt, ast.AnnAssign):
        _assign_targets(
            [stmt.target], stmt.value, env, aliases, dict_vars, scope_vars=scope_vars
        )
    elif isinstance(stmt, ast.AugAssign):
        _bind_aug_assign(stmt, env, aliases)
    elif isinstance(stmt, (ast.Delete, ast.Import, ast.ImportFrom)):
        _bind_delete_or_import(stmt, env, aliases)


_COMP_CONTAINER_NODES = (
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
) -> set[str]:
    """Propagate `global`, param attr, and non-local container sinks cleanly."""
    fn_aliases = dict(base_aliases)
    fn_env: SqlEnv = {}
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
        if isinstance(cur, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            tgts = cur.targets if isinstance(cur, ast.Assign) else [cur.target]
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
                targets = cur.targets if isinstance(cur, ast.Assign) else [cur.target]
                src_roots = (
                    local_roots.get(cur.value.id, {cur.value.id})
                    if isinstance(cur.value, ast.Name)
                    else None
                )
                for tgt in targets:
                    if isinstance(tgt, ast.Name):
                        if src_roots is not None:
                            local_roots[tgt.id] = set(src_roots)
                        else:
                            local_roots.pop(tgt.id, None)
            _bind_assignment(cur, fn_env, fn_aliases)
        elif isinstance(cur, ast.NamedExpr):
            if alias := exec_alias_method(cur.value, fn_aliases):
                fn_aliases[cur.target.id] = alias
                written_keys.add(cur.target.id)
        elif isinstance(cur, (ast.For, ast.AsyncFor)):
            bind_for_aliases(cur.target, cur.iter, fn_aliases)
            stack.extend(reversed([*cur.body, *cur.orelse]))
        elif isinstance(cur, (ast.With, ast.AsyncWith)):
            for item in cur.items:
                if item.optional_vars is not None:
                    merge_target_method(
                        fn_aliases,
                        item.optional_vars,
                        exec_alias_method(item.context_expr, fn_aliases),
                    )
            stack.extend(reversed(cur.body))
        else:
            if scan_exprs or isinstance(cur, _COMP_CONTAINER_NODES):
                stack.extend(reversed(list(ast.iter_child_nodes(cur))))
            continue
        if global_names:
            scratch: dict[str, str] = {}
            copy_global_aliases(scratch, fn_aliases, global_names)
            merge_aliases(out, scratch)
        for key, val in fn_aliases.items():
            if key in written_keys or base_aliases.get(key) != val:
                if ":" not in key:
                    if key not in non_sub_locals and key not in param_roots:
                        merge_aliases(out, {key: val})
                    elif key in sub_mutated_roots:
                        for orig in local_roots.get(key, (key,)):
                            if orig in param_roots:
                                idx = pos_by_name.get(orig, -1)
                                merge_aliases(
                                    out, {f"{SUB_PARAM_PREFIX}{idx}:{orig}": val}
                                )
                            elif orig not in non_sub_locals and orig not in param_roots:
                                merge_aliases(out, {orig: val})
                elif key.startswith(("attr:", "attr*:", ANY_ATTR_PREFIX)):
                    root = (
                        key.split(":", 1)[1]
                        if key.startswith(ANY_ATTR_PREFIX)
                        else attr_key_root(key)
                    )
                    orig_roots = (
                        local_roots[root]
                        if root is not None
                        and root in local_bound
                        and root in local_roots
                        else (root,)
                    )
                    for orig in orig_roots:
                        if orig is not None and orig in param_roots:
                            wild = (
                                f"{ANY_ATTR_PREFIX}."
                                if key.startswith(ANY_ATTR_PREFIX)
                                else f"attr:.{key.rsplit('.', 1)[-1]}"
                            )
                            merge_aliases(out, {wild: val})
                        elif orig is None or orig not in local_bound:
                            out_key = (
                                key
                                if root is None or orig is None or orig == root
                                else _reroot_attr_key(key, root, orig)
                            )
                            merge_aliases(out, {out_key: val})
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
    top_fns = top_callable_defs(tree.body)
    for fn in iter_def_scopes(tree.body):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        fn_globals = decl_names(fn, ast.Global, enabled=has_global)
        if fn not in top_fns:
            if fn_globals:
                scratch_in = dict(base_aliases)
                _merge_fn_side_effects(
                    fn, scratch_in, out, fn_globals, set(), scan_exprs=scan_exprs
                )
            continue
        fn_nonlocals = decl_names(fn, ast.Nonlocal, enabled=True)
        body_mut = mutated_names(fn.body, include_calls=False)
        local_only = body_mut - (fn_globals | fn_nonlocals)
        direct_only = direct_name_rebounds(fn.body) - (fn_globals | fn_nonlocals)
        param_roots = arg_names(fn.args) - direct_only
        for root in _merge_fn_side_effects(
            fn,
            base_aliases,
            out,
            fn_globals,
            local_only,
            param_roots,
            direct_only,
            scan_exprs=scan_exprs,
        ):
            base_aliases.pop(f"{FRESH_PREFIX}{root}", None)
    return out


_DYN_NS_RE = re.compile(r"\b(?:globals|vars|exec)\b|\.modules\b")
_FRESH_CTOR_RE = re.compile(r"\b(?:SimpleNamespace|dict|list|set|tuple)\b")


def migration_dml_violations(source: str, filename: str) -> list[str]:
    """Return violations: `while` loops or unmarked/unresolvable DB DML calls."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        tree = ast.parse(source)
    source_lines = source.splitlines()
    bounded_lines = bounded_comment_lines(source)
    has_global, has_nonlocal = "global" in source, "nonlocal" in source
    has_walrus = ":=" in source
    has_walrus_or_setattr = has_walrus or "setattr" in source
    has_dyn_ns = bool(_DYN_NS_RE.search(source)) and has_dynamic_namespace_write(tree)
    mod_decls = decl_names(tree, ast.Global, enabled=has_global) & INTROSPECT_CALLS
    mod_shadows = scope_introspect_shadows(tree.body) | frozenset(mod_decls)
    line_counts: dict[int, int] = {}
    pending_checks: list[tuple[ast.Call, int, int, str]] = []
    violations: list[str] = []
    fn_effects: dict[str, dict[str, str]] = {}

    def summarize_fn_effects(
        fn: ast.FunctionDef | ast.AsyncFunctionDef,
        fn_aliases: dict[str, str],
        out_aliases: dict[str, str],
        global_names: set[str],
        nonlocal_names: set[str],
    ) -> None:
        """Collect helper side effects into `out_aliases` and save in `fn_effects`."""
        body_mut = mutated_names(fn.body, include_calls=False)
        local_only = body_mut - (global_names | nonlocal_names)
        direct_only = direct_name_rebounds(fn.body) - (global_names | nonlocal_names)
        param_roots = arg_names(fn.args) - direct_only
        fx: dict[str, str] = {}
        for root in _merge_fn_side_effects(
            fn,
            fn_aliases,
            fx,
            global_names | nonlocal_names,
            local_only,
            param_roots,
            direct_only,
            scan_exprs=has_walrus,
        ):
            out_aliases.pop(f"{FRESH_PREFIX}{root}", None)
        for g_mut in (global_names | nonlocal_names) & mutated_names(fn.body):
            fx[f"drop:{g_mut}"] = "1"
        if fx:
            merge_aliases(fn_effects.setdefault(fn.name, {}), fx)
            merge_aliases(
                out_aliases,
                {
                    k: v
                    for k, v in fx.items()
                    if not k.startswith((SUB_PARAM_PREFIX, "drop:"))
                },
            )

    def check_expr_calls(
        roots: list[ast.AST],
        stmt_line: int,
        env: SqlEnv,
        aliases: dict[str, str],
        scope_shadows: frozenset[str] = mod_shadows,
    ) -> None:
        """Record checked calls and queue unmarked/dynamic calls for marker checks."""
        checked: list[tuple[ast.Call, str, frozenset[str], dict[str, str]]] = []
        for root in roots:
            for node, shadows, expr_scopes in stmt_nodes_scoped(root):
                if not isinstance(node, ast.Call):
                    continue
                call_aliases = aliases
                if expr_scopes:
                    call_aliases = dict(aliases)
                    for scope_item in expr_scopes:
                        if scope_item[0] == "lam":
                            _, param_names, defs = scope_item
                            bound = {
                                name: m
                                for name, d in defs
                                if (m := exec_alias_method(d, call_aliases)) is not None
                            }
                            for param in param_names:
                                clear_alias_name(call_aliases, param)
                            call_aliases.update(bound)
                        else:
                            _, comp_tgt, comp_iter = scope_item
                            for name in target_names(comp_tgt):
                                clear_alias_name(call_aliases, name)
                            bind_for_aliases(
                                comp_tgt, comp_iter, call_aliases, call_aliases
                            )
                if (
                    method := _checked_call_method(
                        node, call_aliases, scope_shadows | shadows
                    )
                ) is not None:
                    checked.append((node, method, shadows, call_aliases))
                    end_line = node.end_lineno or node.lineno
                    for line in range(node.lineno, end_line + 1):
                        line_counts[line] = line_counts.get(line, 0) + 1
        for call, method, shadows, call_aliases in checked:
            if (
                method in ALWAYS_BOUNDED_METHODS
                or exec_alias_method(call.func, call_aliases) is None
            ):
                needs_marker = True
            else:
                call_env = (
                    {k: v for k, v in env.items() if k not in shadows}
                    if shadows
                    else env
                )
                sa_refs = _sa_refs(call_aliases, shadows)
                arg = _execute_sql_arg(call)
                sql = None if arg is None else eval_sql_expr(arg, call_env, sa_refs)
                needs_marker = sql is None or has_val_top_level_dml(sql)
            if needs_marker:
                pending_checks.append((call, stmt_line, len(checked), method))

    def check_stmt_calls(
        stmt: ast.stmt,
        env: SqlEnv,
        aliases: dict[str, str],
        scope_shadows: frozenset[str] = mod_shadows,
    ) -> None:
        """Flag forbidden while loops and unmarked or dynamic DB execution calls."""
        if isinstance(stmt, ast.While):
            violations.append(
                f"{filename}:{stmt.lineno}: while loop is forbidden in migrations"
            )
        check_expr_calls([stmt], stmt.lineno, env, aliases, scope_shadows)

    def walk_stmts(
        stmts: list[ast.stmt],
        env: SqlEnv,
        aliases: dict[str, str],
        enclosing_env: SqlEnv | None = None,
        dict_vars: set[str] | None = None,
        enclosing_dicts: set[str] | None = None,
        *,
        enclosing_aliases: dict[str, str] | None = None,
        enclosing_trailing: Sequence[ast.stmt] = (),
        check_def_calls: bool = True,
        scope_shadows: frozenset[str] = mod_shadows,
        closure_shadows: frozenset[str] = mod_shadows,
        enclosing_vars: Iterable[str] = (),
    ) -> dict[str, str]:
        """Walk statements sequentially; return union of DB aliases seen in blocks."""
        local_env = dict(env)
        local_aliases = dict(aliases)
        seen_aliases = dict(aliases)
        local_dicts = set(dict_vars or ())
        scope_vars = (
            set(enclosing_vars)
            | set(local_env)
            | mutated_names(stmts, include_calls=False)
        )

        def walk_block(
            block: list[ast.stmt],
            block_env: SqlEnv,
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
            )
            merge_aliases(local_aliases, block_seen)
            if rebound:
                local_dicts.intersection_update(block_dicts | rebound)
            return block_seen

        def check_header(stmt: ast.stmt) -> None:
            """Check definition-time decorators and defaults when enabled."""
            if check_def_calls:
                _apply_named_exprs(
                    stmt, local_env, local_aliases, scan=has_walrus_or_setattr
                )
                merge_aliases(seen_aliases, local_aliases)
                check_stmt_calls(stmt, local_env, local_aliases, scope_shadows)

        for idx, stmt in enumerate(stmts):
            later_stmts = [*stmts[idx + 1 :], *enclosing_trailing]
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                check_header(stmt)
                invalidate_fresh_loads(stmt, local_aliases, scope_vars)
                fn_env = dict(enclosing_env if enclosing_env is not None else local_env)
                fn_aliases = dict(local_aliases)
                if enclosing_aliases is not None:
                    clear_sa_aliases(fn_aliases)
                    for k, v in enclosing_aliases.items():
                        if k.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX)):
                            fn_aliases[k] = v
                later_found = later_aliases(
                    later_stmts, local_aliases, include_sa_imports=True
                )
                merge_aliases(fn_aliases, later_found)
                nonlocals = decl_names(stmt, ast.Nonlocal, enabled=has_nonlocal)
                global_names = decl_names(stmt, ast.Global, enabled=has_global)
                later_nonlocals = (
                    set().union(
                        *(
                            decl_names(s, ast.Nonlocal, enabled=True)
                            for s in later_stmts
                        )
                    )
                    if has_nonlocal
                    else set()
                )
                fn_globals_mutated = global_names & mutated_names(
                    stmt.body, include_calls=False
                )
                fn_rebound = (
                    arg_names(stmt.args)
                    | nonlocals
                    | later_nonlocals
                    | global_names
                    | mutated_names(later_stmts)
                )
                fn_sa_rebound = (
                    arg_names(stmt.args)
                    | nonlocals
                    | later_nonlocals
                    | fn_globals_mutated
                    | mutated_names(later_stmts, include_calls=False)
                )
                _drop_names(fn_env, fn_rebound)
                clear_sa_aliases(fn_aliases, fn_sa_rebound)
                drop_sa_attr_and_star(later_stmts, fn_aliases)
                merge_later_sa_aliases(
                    fn_aliases,
                    later_found,
                    later_stmts,
                    arg_names(stmt.args)
                    | nonlocals
                    | later_nonlocals
                    | fn_globals_mutated,
                )
                copy_global_aliases(fn_aliases, mod_aliases, global_names)
                for name in arg_names(stmt.args):
                    clear_alias_name(fn_aliases, name)
                for name, default in param_default_pairs(stmt.args):
                    if method := exec_alias_method(default, local_aliases):
                        fn_aliases[name] = method
                    if km := dict_key_alias_method(default, local_aliases):
                        fn_aliases[f"{KEY_ALIAS_PREFIX}{name}"] = km
                fn_shadows = closure_shadows | scope_introspect_shadows(
                    stmt.body, stmt.args
                )
                fn_dicts = (
                    enclosing_dicts if enclosing_dicts is not None else local_dicts
                ) - fn_rebound
                fn_seen = walk_stmts(
                    stmt.body,
                    fn_env,
                    fn_aliases,
                    dict_vars=fn_dicts,
                    scope_shadows=fn_shadows,
                    closure_shadows=fn_shadows,
                    enclosing_vars=scope_vars | arg_names(stmt.args),
                )
                summarize_fn_effects(
                    stmt, fn_aliases, local_aliases, global_names, nonlocals
                )
                if check_def_calls:
                    decls = decl_names(
                        stmt,
                        ast.Nonlocal,
                        ast.Global,
                        enabled=has_global or has_nonlocal,
                    )
                    _drop_names(local_env, decls | {stmt.name})
                    clear_sa_aliases(local_aliases, nonlocals | fn_globals_mutated)
                    clear_alias_name(local_aliases, stmt.name)
                    if ret_sink := fn_sink_return(stmt, fn_seen):
                        local_aliases[f"{SINK_RET_PREFIX}{stmt.name}"] = ret_sink
                continue
            if isinstance(stmt, ast.ClassDef):
                check_header(stmt)
                invalidate_fresh_loads(stmt, local_aliases, scope_vars)
                cls_env = dict(local_env)
                cls_mutated = mutated_names(later_stmts)
                cls_sa_mutated = mutated_names(later_stmts, include_calls=False)
                _drop_names(cls_env, cls_mutated)
                cls_aliases = copy_aliases_dropping_sa(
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
                cls_shadows = closure_shadows | scope_introspect_shadows(stmt.body)
                bind_class_attrs(stmt, cls_aliases, cls_aliases)
                merge_aliases(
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
                    ),
                )
                bind_class_attrs(stmt, cls_aliases, local_aliases)
                _drop_names(
                    local_env,
                    decl_names(
                        stmt,
                        ast.Nonlocal,
                        ast.Global,
                        enabled=has_global or has_nonlocal,
                    ),
                )
                merge_aliases(seen_aliases, local_aliases)
                continue
            _apply_named_exprs(
                stmt, local_env, local_aliases, scan=has_walrus_or_setattr
            )
            merge_aliases(seen_aliases, local_aliases)
            if isinstance(stmt, ast.Match):
                check_expr_calls(
                    [stmt.subject],
                    stmt.lineno,
                    local_env,
                    local_aliases,
                    scope_shadows,
                )
            else:
                check_stmt_calls(stmt, local_env, local_aliases, scope_shadows)
            apply_call_side_effects(stmt, local_aliases, fn_effects, local_env)
            if has_dyn_ns and has_dynamic_namespace_write(stmt):
                local_env.clear()
            _bind_assignment(stmt, local_env, local_aliases, local_dicts, scope_vars)
            invalidate_fresh_loads(stmt, local_aliases, scope_vars)
            merge_aliases(seen_aliases, local_aliases)
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                iter_sql = eval_sql_expr(stmt.iter, local_env, _sa_refs(local_aliases))
                loop_targets = target_names(stmt.target)
                body_mutated = mutated_names(stmt.body)
                body_sa_mutated = mutated_names(stmt.body, include_calls=False)
                for_env = dict(local_env)
                _drop_names(for_env, body_mutated - loop_targets)
                _invalidate_sql_target(stmt.target, for_env)
                if iter_sql is not None:
                    _bind_target_names(stmt.target, iter_sql, for_env, id(stmt))
                for_aliases = copy_aliases_dropping_sa(
                    local_aliases, body_sa_mutated, stmt.body
                )
                for name in loop_targets:
                    clear_alias_name(for_aliases, name)
                bind_for_aliases(stmt.target, stmt.iter, for_aliases, local_aliases)
                merge_aliases(for_aliases, later_aliases(stmt.body, for_aliases))
                walk_block(stmt.body, for_env, for_aliases, loop_targets, later_stmts)
                orelse_env = dict(local_env)
                _invalidate_sql_target(stmt.target, orelse_env)
                _drop_names(orelse_env, body_mutated)
                orelse_aliases = copy_aliases_dropping_sa(
                    local_aliases, body_sa_mutated | loop_targets, stmt.body
                )
                walk_block(
                    stmt.orelse, orelse_env, orelse_aliases, trailing=later_stmts
                )
                _invalidate_after_compound(stmt, local_env, local_aliases)
                merge_aliases(seen_aliases, local_aliases)
            elif isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    case_names = pattern_bound_names(case.pattern)
                    case_env = dict(local_env)
                    _drop_names(case_env, case_names)
                    case_aliases = dict(local_aliases)
                    for cname in case_names:
                        clear_alias_name(case_aliases, cname)
                    if case.guard is not None:
                        check_expr_calls(
                            [case.guard],
                            getattr(case.guard, "lineno", stmt.lineno),
                            case_env,
                            case_aliases,
                            scope_shadows,
                        )
                    walk_block(
                        case.body, case_env, case_aliases, case_names, later_stmts
                    )
                _invalidate_after_compound(stmt, local_env, local_aliases)
                merge_aliases(seen_aliases, local_aliases)
            elif isinstance(stmt, (ast.Try, ast.TryStar)):
                walk_block(stmt.body, local_env, local_aliases, trailing=later_stmts)
                try_mutated = mutated_names(stmt.body)
                try_sa_mutated = mutated_names(stmt.body, include_calls=False)
                handler_stmts: list[ast.stmt] = []
                for handler in stmt.handlers:
                    h_names = {handler.name} if handler.name else set()
                    h_env = dict(local_env)
                    _drop_names(h_env, try_mutated | h_names)
                    h_aliases = copy_aliases_dropping_sa(
                        local_aliases,
                        try_sa_mutated | h_names,
                        stmt.body,
                        drop_fresh=h_names,
                    )
                    walk_block(handler.body, h_env, h_aliases, h_names, later_stmts)
                    handler_stmts.extend(handler.body)
                else_env = dict(local_env)
                _drop_names(else_env, try_mutated)
                else_aliases = copy_aliases_dropping_sa(
                    local_aliases, try_sa_mutated, stmt.body
                )
                walk_block(stmt.orelse, else_env, else_aliases, trailing=later_stmts)
                fin_env = dict(local_env)
                pre_fin = [*stmt.body, *handler_stmts, *stmt.orelse]
                _drop_names(fin_env, mutated_names(pre_fin))
                fin_sa_mutated = mutated_names(pre_fin, include_calls=False)
                fin_aliases = copy_aliases_dropping_sa(
                    local_aliases, fin_sa_mutated, pre_fin
                )
                walk_block(stmt.finalbody, fin_env, fin_aliases, trailing=later_stmts)
                _invalidate_after_compound(stmt, local_env, local_aliases)
                merge_aliases(seen_aliases, local_aliases)
            elif child_blocks := list(child_stmt_blocks(stmt)):
                block_seens: list[dict[str, str]] = []
                for block in child_blocks:
                    child_env, child_aliases = dict(local_env), dict(local_aliases)
                    if isinstance(stmt, (ast.With, ast.AsyncWith)):
                        for item in stmt.items:
                            if item.optional_vars is not None:
                                _invalidate_sql_target(item.optional_vars, child_env)
                                wnames = target_names(item.optional_vars)
                                clear_sa_aliases(child_aliases, wnames)
                                for wname in wnames:
                                    child_aliases.pop(f"{FRESH_PREFIX}{wname}", None)
                                merge_target_method(
                                    child_aliases,
                                    item.optional_vars,
                                    exec_alias_method(item.context_expr, local_aliases),
                                )
                    if isinstance(stmt, ast.While):
                        _drop_names(child_env, mutated_names(stmt.body))
                        clear_sa_aliases(
                            child_aliases,
                            mutated_names(stmt.body, include_calls=False),
                        )
                        drop_sa_attr_and_star(stmt.body, child_aliases)
                    block_seens.append(
                        walk_block(
                            block, child_env, child_aliases, trailing=later_stmts
                        )
                    )
                _invalidate_after_compound(stmt, local_env, local_aliases)
                merge_branch_sa_aliases(stmt, block_seens, local_aliases)
                merge_aliases(seen_aliases, local_aliases)
        for key in [
            k for k in seen_aliases if k.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX))
        ]:
            if key not in local_aliases:
                seen_aliases.pop(key, None)
        for key, val in local_aliases.items():
            if key.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX)):
                seen_aliases[key] = val
        return seen_aliases

    # Pass 1: evaluate top-level statements and definition headers in order.
    mod_env: SqlEnv = {}
    mod_aliases: dict[str, str] = (
        {SA_DISABLED_KEY: "1"}
        if ("sqlalchemy" in source and is_sa_monkeypatched(tree))
        else {}
    )
    if _FRESH_CTOR_RE.search(source):
        for cname in collect_fresh_shadows(tree, ISOLATED_CTOR_NAMES | {"types"}):
            mod_aliases[f"{FRESH_SHADOW_PREFIX}{cname}"] = "1"
    mod_dicts: set[str] = set()
    mod_vars = mutated_names(tree.body, include_calls=False)
    top_defs: list[tuple[int, ast.stmt, dict[str, str]]] = []
    for top_idx, top in enumerate(tree.body):
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            _apply_named_exprs(top, mod_env, mod_aliases, scan=has_walrus_or_setattr)
            check_stmt_calls(top, mod_env, mod_aliases)
            invalidate_fresh_loads(top, mod_aliases, mod_vars)
            mod_env.pop(top.name, None)
            clear_alias_name(mod_aliases, top.name)
            snap_sa = {
                k: v
                for k, v in mod_aliases.items()
                if k.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX))
            }
            if isinstance(top, ast.ClassDef):
                bind_class_attrs(top, mod_aliases, mod_aliases)
            elif top.name not in {"upgrade", "downgrade"}:
                fn_g = decl_names(top, ast.Global, enabled=has_global)
                fn_nl = decl_names(top, ast.Nonlocal, enabled=has_nonlocal)
                summarize_fn_effects(top, mod_aliases, mod_aliases, fn_g, fn_nl)
                top_body_a = dict(mod_aliases)
                merge_aliases(top_body_a, later_aliases(top.body, top_body_a))
                if ret_m := fn_sink_return(top, top_body_a):
                    mod_aliases[f"{SINK_RET_PREFIX}{top.name}"] = ret_m
            top_defs.append((top_idx, top, snap_sa))
        elif list(child_stmt_blocks(top)):
            top_seen = walk_stmts(
                [top],
                mod_env,
                mod_aliases,
                dict_vars=mod_dicts,
                enclosing_trailing=tree.body[top_idx + 1 :],
                enclosing_vars=mod_vars,
            )
            merge_aliases(mod_aliases, top_seen)
            _invalidate_after_compound(top, mod_env, mod_aliases)
            if isinstance(top, ast.Try) and SA_DISABLED_KEY not in mod_aliases:
                mod_aliases.update(guaranteed_try_imports(top))
            elif isinstance(top, ast.If) and SA_DISABLED_KEY not in mod_aliases:
                for k, v in top_seen.items():
                    if k.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX)):
                        mod_aliases[k] = v
        else:
            _apply_named_exprs(top, mod_env, mod_aliases, scan=has_walrus_or_setattr)
            check_stmt_calls(top, mod_env, mod_aliases)
            apply_call_side_effects(top, mod_aliases, fn_effects, mod_env)
            _bind_assignment(top, mod_env, mod_aliases, mod_dicts, mod_vars)
            invalidate_fresh_loads(top, mod_aliases, mod_vars)
    global_rebound = assigned_global_names(tree, has_global, include_calls=True)
    _drop_names(
        mod_env, global_rebound | mutated_container_globals(tree, has_global=has_global)
    )
    clear_sa_aliases(
        mod_aliases, assigned_global_names(tree, has_global, include_calls=False)
    )
    merge_aliases(
        mod_aliases,
        _collect_global_sinks(tree, mod_aliases, has_global, scan_exprs=has_walrus),
    )
    if has_dyn_ns:
        mod_env.clear()
        _collect_helper_returns(tree, mod_env, mod_aliases, skip_names=global_rebound)
    else:
        mod_env.update(
            _collect_helper_returns(
                tree, mod_env, mod_aliases, skip_names=global_rebound
            )
        )

    # Pass 2: walk every function and class entrypoint with finalized bindings.
    for top_idx, top, snap_sa in top_defs:
        top_aliases = dict(mod_aliases)
        alive_sa = {k: v for k, v in snap_sa.items() if k in top_aliases}
        clear_sa_aliases(top_aliases)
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
    marker_ctx = (line_counts, bounded_lines, source_lines)
    for call, stmt_line, stmt_calls_count, method in pending_checks:
        if not call_has_bounded_marker(call, stmt_line, stmt_calls_count, *marker_ctx):
            msg = f"DML or dynamic SQL in {method}() needs `# bounded: <why>`"
            violations.append(f"{filename}:{call.lineno}: {msg}")
    return violations
