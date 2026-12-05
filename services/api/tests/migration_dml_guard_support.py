"""AST and SQL static analyzer backing `test_migration_dml_guard.py`."""

from __future__ import annotations

import ast
import warnings
from collections.abc import Iterable, Sequence

from migration_dml_guard_aliases import (
    ANY_ATTR_PREFIX,
    FRESH_PREFIX,
    KEY_ALIAS_PREFIX,
    assign_leaf_into_aliases,
    assign_leaf_target,
    attr_key_root,
    bind_for_aliases,
    clear_alias_name,
    copy_global_aliases,
    dict_key_alias_method,
    exec_alias_method,
    invalidate_fresh_loads,
    is_isolated_fresh_call,
    is_plain_seq_pair,
    merge_aliases,
    merge_target_method,
)
from migration_dml_guard_aliases import (
    INTROSPECT_CALLS as _INTROSPECT_CALLS,
)
from migration_dml_guard_aliases import (
    arg_names as _arg_names,
)
from migration_dml_guard_aliases import (
    assigned_global_names as _assigned_global_names,
)
from migration_dml_guard_aliases import (
    child_stmt_blocks as _child_stmt_blocks,
)
from migration_dml_guard_aliases import (
    decl_names as _decl_names,
)
from migration_dml_guard_aliases import (
    guaranteed_try_imports as _guaranteed_try_imports,
)
from migration_dml_guard_aliases import (
    iter_def_scopes as _iter_def_scopes,
)
from migration_dml_guard_aliases import (
    later_aliases as _later_aliases,
)
from migration_dml_guard_aliases import (
    mutated_container_globals as _mutated_container_globals,
)
from migration_dml_guard_aliases import (
    mutated_names as _mutated_names,
)
from migration_dml_guard_aliases import (
    mutating_call_target as _mutating_call_target,
)
from migration_dml_guard_aliases import (
    param_default_pairs as _param_default_pairs,
)
from migration_dml_guard_aliases import (
    pattern_bound_names as _pattern_bound_names,
)
from migration_dml_guard_aliases import (
    scope_introspect_shadows as _scope_introspect_shadows,
)
from migration_dml_guard_aliases import (
    stmt_nodes as _stmt_nodes,
)
from migration_dml_guard_aliases import (
    stmt_nodes_scoped as _stmt_nodes_scoped,
)
from migration_dml_guard_sa import (
    SA_DISABLED_KEY,
    SA_MOD_PREFIX,
    SA_TEXT_PREFIX,
    clear_sa_aliases,
    drop_sa_attr_and_star,
    drop_sa_target_attr,
    import_aliases,
    imported_local_names,
    is_sa_monkeypatched,
    setattr_sa_root,
    target_names,
)
from migration_dml_guard_sa import (
    sa_refs as _sa_refs,
)
from migration_dml_guard_sql import (
    ALWAYS_BOUNDED_METHODS,
    LoopAlts,
    LoopRows,
    SqlEnv,
    SqlVal,
    add_sql_vals,
    bounded_comment_lines,
    call_has_bounded_marker,
    eval_sql_expr,
    flatten_sql_vals,
    has_val_top_level_dml,
)

_LamScope = tuple[frozenset[str], tuple[tuple[str, ast.AST], ...]]


def _drop_names(env: SqlEnv, names: Iterable[str]) -> None:
    """Drop stale SQL bindings for every name in `names`."""
    for name in names:
        env.pop(name, None)


def _copy_aliases_dropping_sa(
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


def _invalidate_after_compound(
    stmt: ast.stmt, env: SqlEnv, aliases: dict[str, str]
) -> None:
    """Drop stale SQL values and conditional SQLAlchemy provenance after a block."""
    _drop_names(env, _mutated_names([stmt]))
    sa_mutated = _mutated_names([stmt], include_calls=False)
    clear_sa_aliases(aliases, sa_mutated)
    for name in sa_mutated:
        aliases.pop(f"{FRESH_PREFIX}{name}", None)
    drop_sa_attr_and_star([stmt], aliases)


def _invalidate_sql_target(target: ast.AST, env: SqlEnv) -> None:
    """Drop stale SQL bindings for variables written by `target`."""
    _drop_names(env, target_names(target))


def _checked_call_method(
    call: ast.Call,
    aliases: dict[str, str],
    shadowed_introspect: frozenset[str] = frozenset(),
) -> str | None:
    """Return checked DB method called directly, aliased, or escaped as an arg."""
    method = exec_alias_method(call.func, aliases)
    if method in {"scalar", "scalars"} and not call.args and not call.keywords:
        return None
    if method is not None:
        return method
    if (
        isinstance(call.func, ast.Name)
        and call.func.id in _INTROSPECT_CALLS
        and call.func.id not in shadowed_introspect
    ):
        return None
    for arg in (*call.args, *(kw.value for kw in call.keywords)):
        if escaped := exec_alias_method(arg, aliases):
            return escaped
    return None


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
        prev = env.get(stmt.target.id) if isinstance(stmt.target, ast.Name) else None
        is_add = isinstance(stmt.op, ast.Add)
        keep_container = isinstance(stmt.op, (ast.Add, ast.BitOr, ast.Mult))
        merge_rhs = isinstance(stmt.op, (ast.Add, ast.BitOr))
        prev_method = (
            aliases.get(stmt.target.id)
            if isinstance(stmt.target, ast.Name) and keep_container
            else None
        )
        prev_key = (
            aliases.get(f"{KEY_ALIAS_PREFIX}{stmt.target.id}")
            if isinstance(stmt.target, ast.Name) and keep_container
            else None
        )
        rhs = eval_sql_expr(stmt.value, env, _sa_refs(aliases)) if is_add else None
        rhs_method = exec_alias_method(stmt.value, aliases) if merge_rhs else None
        rhs_key = dict_key_alias_method(stmt.value, aliases) if merge_rhs else None
        _invalidate_sql_target(stmt.target, env)
        drop_sa_target_attr(stmt.target, aliases)
        if isinstance(stmt.target, ast.Name):
            if (combined := add_sql_vals(prev, rhs)) is not None:
                env[stmt.target.id] = combined
            clear_alias_name(aliases, stmt.target.id)
            for method in (prev_method, rhs_method):
                if method is not None:
                    merge_aliases(aliases, {stmt.target.id: method})
            for km in (prev_key, rhs_key):
                if km is not None:
                    merge_aliases(aliases, {f"{KEY_ALIAS_PREFIX}{stmt.target.id}": km})
        elif rhs_method is not None and merge_rhs:
            merge_target_method(aliases, stmt.target, rhs_method)
    elif isinstance(stmt, ast.Delete):
        for target in stmt.targets:
            _invalidate_sql_target(target, env)
            drop_sa_target_attr(target, aliases)
            for name in target_names(target):
                clear_alias_name(aliases, name)
    elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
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
        aliases.update(import_aliases(stmt))


def _apply_named_exprs(
    stmt: ast.stmt, env: SqlEnv, aliases: dict[str, str], *, scan: bool = True
) -> None:
    """Invalidate `:=`, `setattr`, and mutating calls before checking calls."""
    if not env and not scan:
        return
    for node in _stmt_nodes(stmt):
        if isinstance(node, ast.NamedExpr):
            env.pop(node.target.id, None)
            clear_alias_name(aliases, node.target.id)
            if alias := exec_alias_method(node.value, aliases):
                aliases[node.target.id] = alias
        elif (sa_root := setattr_sa_root(node)) is not None:
            clear_sa_aliases(aliases, (sa_root,))
        elif (mut_target := _mutating_call_target(node)) is not None:
            env.pop(mut_target, None)


def _bind_target_names(
    target: ast.AST, sql: SqlVal, env: SqlEnv, loop_id: int | None = None
) -> None:
    """Bind a variable or unpacked tuple of loop variables to resolved SQL value."""
    if (
        isinstance(target, (ast.Tuple, ast.List))
        and isinstance(sql, LoopRows)
        and sql.rows
        and len(sql.rows[0]) == len(target.elts)
        and not any(isinstance(elt, ast.Starred) for elt in target.elts)
    ):
        for col_idx, elt in enumerate(target.elts):
            col_vals = LoopAlts((row[col_idx] for row in sql.rows), loop_id)
            _bind_target_names(elt, col_vals, env, loop_id)
        return
    loop_sql: SqlVal = (
        sql
        if isinstance(sql, LoopAlts)
        else LoopAlts(sql, loop_id if isinstance(target, ast.Name) else None)
        if isinstance(sql, tuple)
        else sql
    )
    if isinstance(target, ast.Name):
        env[target.id] = loop_sql
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _bind_target_names(elt, loop_sql, env, None)


def _helper_direct_returns(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[ast.Return]:
    """Return `Return` nodes owned directly by `fn`, skipping nested definitions."""
    returns: list[ast.Return] = []
    stack: list[ast.AST] = list(fn.body)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(cur, ast.Return):
            returns.append(cur)
        stack.extend(ast.iter_child_nodes(cur))
    return returns


def _helper_sa_refs(
    stmt: ast.FunctionDef | ast.AsyncFunctionDef,
    base_aliases: dict[str, str],
    args: frozenset[str],
) -> frozenset[str]:
    """Return SQLAlchemy `text` helper keys active inside `stmt`."""
    if SA_DISABLED_KEY in base_aliases:
        return frozenset()
    scoped = {
        k: v
        for k, v in base_aliases.items()
        if k.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX))
        and k.split(":", 1)[1] not in args
    }
    for sub in stmt.body:
        if isinstance(sub, (ast.Import, ast.ImportFrom)):
            for name in imported_local_names(sub):
                clear_sa_aliases(scoped, (name,))
            if (
                isinstance(sub, ast.ImportFrom)
                and any(a.name == "*" for a in sub.names)
                and (sub.module or "") != "alembic.op"
            ):
                clear_sa_aliases(scoped)
            scoped.update(import_aliases(sub))
        else:
            clear_sa_aliases(scoped, _mutated_names([sub], include_calls=False))
            drop_sa_attr_and_star([sub], scoped)
    return _sa_refs(scoped)


def _collect_helper_returns(
    tree: ast.Module, base_env: SqlEnv, base_aliases: dict[str, str] | None = None
) -> SqlEnv:
    """Collect helper functions whose every `return` expression resolves statically."""
    out: SqlEnv = {}
    aliases = base_aliases or {}
    for idx, stmt in enumerate(tree.body):
        if isinstance(
            stmt, (ast.FunctionDef, ast.AsyncFunctionDef)
        ) and stmt.name not in {
            "upgrade",
            "downgrade",
        }:
            if stmt.name in _mutated_names(tree.body[idx + 1 :]):
                continue
            fn_env = dict(base_env)
            args = _arg_names(stmt.args)
            shadowed = args | _mutated_names(stmt.body)
            for name in shadowed:
                fn_env.pop(name, None)
            sa_refs = _helper_sa_refs(stmt, aliases, frozenset(args))
            returns = _helper_direct_returns(stmt)
            if not returns:
                continue
            evals = [
                None if ret.value is None else eval_sql_expr(ret.value, fn_env, sa_refs)
                for ret in returns
            ]
            if len(evals) == 1 and evals[0] is not None:
                out[stmt.name] = evals[0]
            elif (flat := flatten_sql_vals(evals)) is not None:
                out[stmt.name] = flat
    return out


def _execute_sql_arg(call: ast.Call) -> ast.AST | None:
    """Return statement argument of execute/exec_driver_sql/scalar calls."""
    if call.args:
        return call.args[0]
    return next((kw.value for kw in call.keywords if kw.arg == "statement"), None)


def _merge_fn_side_effects(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    base_aliases: dict[str, str],
    out: dict[str, str],
    global_names: set[str],
    local_bound: set[str],
    param_roots: set[str] = frozenset(),  # type: ignore[assignment]
) -> set[str]:
    """Propagate `global` sinks and non-local/param attr sinks across `fn.body`."""
    fn_aliases = dict(base_aliases)
    fn_env: SqlEnv = {}
    touched_fresh: set[str] = set()
    stack: list[ast.AST] = list(reversed(fn.body))
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.Assign, ast.AnnAssign)):
            _bind_assignment(cur, fn_env, fn_aliases)
        elif isinstance(cur, ast.NamedExpr):
            if alias := exec_alias_method(cur.value, fn_aliases):
                fn_aliases[cur.target.id] = alias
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
            stack.extend(reversed(list(ast.iter_child_nodes(cur))))
            continue
        if global_names:
            scratch: dict[str, str] = {}
            copy_global_aliases(scratch, fn_aliases, global_names)
            merge_aliases(out, scratch)
        for key, val in fn_aliases.items():
            if base_aliases.get(key) != val and key.startswith(
                ("attr:", "attr*:", ANY_ATTR_PREFIX)
            ):
                root = (
                    key.split(":", 1)[1]
                    if key.startswith(ANY_ATTR_PREFIX)
                    else attr_key_root(key)
                )
                if root is not None and root in param_roots:
                    wild = (
                        f"{ANY_ATTR_PREFIX}."
                        if key.startswith(ANY_ATTR_PREFIX)
                        else f"attr:.{key.rsplit('.', 1)[-1]}"
                    )
                    merge_aliases(out, {wild: val})
                elif root is None or root not in local_bound:
                    merge_aliases(out, {key: val})
                    if root is not None:
                        touched_fresh.add(root)
    return touched_fresh


def _collect_global_sinks(
    tree: ast.Module, base_aliases: dict[str, str], has_global: bool
) -> dict[str, str]:
    """Propagate DB sink aliases from module helper `global` and attr writes."""
    out: dict[str, str] = {}
    for fn in _iter_def_scopes(tree.body):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        fn_globals = _decl_names(fn, ast.Global, enabled=has_global)
        fn_nonlocals = _decl_names(fn, ast.Nonlocal, enabled=True)
        body_mut = _mutated_names(fn.body)
        local_only = body_mut - (fn_globals | fn_nonlocals)
        param_roots = _arg_names(fn.args) - _mutated_names(fn.body, include_calls=False)
        for root in _merge_fn_side_effects(
            fn, base_aliases, out, fn_globals, local_only, param_roots
        ):
            base_aliases.pop(f"{FRESH_PREFIX}{root}", None)
    return out


def migration_dml_violations(source: str, filename: str) -> list[str]:
    """Return violations: `while` loops or unmarked/unresolvable DB DML calls."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        tree = ast.parse(source)
    source_lines = source.splitlines()
    bounded_lines = bounded_comment_lines(source)
    has_global, has_nonlocal = "global" in source, "nonlocal" in source
    has_walrus_or_setattr = ":=" in source or "setattr" in source
    mod_decls = _decl_names(tree, ast.Global, enabled=has_global) & _INTROSPECT_CALLS
    mod_shadows = _scope_introspect_shadows(tree.body) | frozenset(mod_decls)
    line_counts: dict[int, int] = {}
    pending_checks: list[tuple[ast.Call, int, int, str]] = []
    violations: list[str] = []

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
            for node, shadows, lam_scopes in _stmt_nodes_scoped(root):
                if not isinstance(node, ast.Call):
                    continue
                call_aliases = aliases
                if lam_scopes:
                    call_aliases = dict(aliases)
                    for param_names, defs in lam_scopes:
                        bound = {
                            name: m
                            for name, d in defs
                            if (m := exec_alias_method(d, call_aliases)) is not None
                        }
                        for param in param_names:
                            call_aliases.pop(param, None)
                        call_aliases.update(bound)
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
            | _mutated_names(stmts, include_calls=False)
        )

        def walk_block(
            block: list[ast.stmt],
            block_env: SqlEnv,
            block_aliases: dict[str, str],
            rebound: set[str] | None = None,
            trailing: Sequence[ast.stmt] = (),
        ) -> None:
            """Walk a nested block inheriting dict bindings and merge aliases."""
            block_dicts = local_dicts - rebound if rebound else local_dicts
            merge_aliases(
                local_aliases,
                walk_stmts(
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
                ),
            )
            if rebound:
                local_dicts.intersection_update(block_dicts | rebound)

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
                merge_aliases(fn_aliases, _later_aliases(later_stmts, local_aliases))
                nonlocals = _decl_names(stmt, ast.Nonlocal, enabled=has_nonlocal)
                global_names = _decl_names(stmt, ast.Global, enabled=has_global)
                later_nonlocals = (
                    set().union(
                        *(
                            _decl_names(s, ast.Nonlocal, enabled=True)
                            for s in later_stmts
                        )
                    )
                    if has_nonlocal
                    else set()
                )
                fn_globals_mutated = global_names & _mutated_names(
                    stmt.body, include_calls=False
                )
                fn_rebound = (
                    _arg_names(stmt.args)
                    | nonlocals
                    | later_nonlocals
                    | global_names
                    | _mutated_names(later_stmts)
                )
                fn_sa_rebound = (
                    _arg_names(stmt.args)
                    | nonlocals
                    | later_nonlocals
                    | fn_globals_mutated
                    | _mutated_names(later_stmts, include_calls=False)
                )
                _drop_names(fn_env, fn_rebound)
                clear_sa_aliases(fn_aliases, fn_sa_rebound)
                drop_sa_attr_and_star(later_stmts, fn_aliases)
                copy_global_aliases(fn_aliases, mod_aliases, global_names)
                for name in _arg_names(stmt.args):
                    clear_alias_name(fn_aliases, name)
                for name, default in _param_default_pairs(stmt.args):
                    if method := exec_alias_method(default, local_aliases):
                        fn_aliases[name] = method
                    if km := dict_key_alias_method(default, local_aliases):
                        fn_aliases[f"{KEY_ALIAS_PREFIX}{name}"] = km
                fn_shadows = closure_shadows | _scope_introspect_shadows(
                    stmt.body, stmt.args
                )
                fn_dicts = (
                    enclosing_dicts if enclosing_dicts is not None else local_dicts
                ) - fn_rebound
                walk_stmts(
                    stmt.body,
                    fn_env,
                    fn_aliases,
                    dict_vars=fn_dicts,
                    scope_shadows=fn_shadows,
                    closure_shadows=fn_shadows,
                    enclosing_vars=scope_vars | _arg_names(stmt.args),
                )
                body_mut = _mutated_names(stmt.body)
                local_only = body_mut - (global_names | nonlocals)
                param_roots = _arg_names(stmt.args) - _mutated_names(
                    stmt.body, include_calls=False
                )
                touched = _merge_fn_side_effects(
                    stmt, fn_aliases, local_aliases, set(), local_only, param_roots
                )
                for root in touched:
                    local_aliases.pop(f"{FRESH_PREFIX}{root}", None)
                if check_def_calls:
                    decls = _decl_names(
                        stmt,
                        ast.Nonlocal,
                        ast.Global,
                        enabled=has_global or has_nonlocal,
                    )
                    _drop_names(local_env, decls | {stmt.name})
                    clear_sa_aliases(local_aliases, nonlocals | fn_globals_mutated)
                    clear_alias_name(local_aliases, stmt.name)
                continue
            if isinstance(stmt, ast.ClassDef):
                check_header(stmt)
                invalidate_fresh_loads(stmt, local_aliases, scope_vars)
                cls_env = dict(local_env)
                cls_mutated = _mutated_names(later_stmts)
                cls_sa_mutated = _mutated_names(later_stmts, include_calls=False)
                _drop_names(cls_env, cls_mutated)
                cls_aliases = _copy_aliases_dropping_sa(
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
                cls_shadows = closure_shadows | _scope_introspect_shadows(stmt.body)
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
            _bind_assignment(stmt, local_env, local_aliases, local_dicts, scope_vars)
            invalidate_fresh_loads(stmt, local_aliases, scope_vars)
            merge_aliases(seen_aliases, local_aliases)
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                iter_sql = eval_sql_expr(stmt.iter, local_env, _sa_refs(local_aliases))
                loop_targets = target_names(stmt.target)
                body_mutated = _mutated_names(stmt.body)
                body_sa_mutated = _mutated_names(stmt.body, include_calls=False)
                for_env = dict(local_env)
                _drop_names(for_env, body_mutated - loop_targets)
                _invalidate_sql_target(stmt.target, for_env)
                if iter_sql is not None:
                    _bind_target_names(stmt.target, iter_sql, for_env, id(stmt))
                for_aliases = _copy_aliases_dropping_sa(
                    local_aliases, body_sa_mutated, stmt.body
                )
                for name in loop_targets:
                    clear_alias_name(for_aliases, name)
                bind_for_aliases(stmt.target, stmt.iter, for_aliases, local_aliases)
                walk_block(stmt.body, for_env, for_aliases, loop_targets, later_stmts)
                orelse_env = dict(local_env)
                _invalidate_sql_target(stmt.target, orelse_env)
                _drop_names(orelse_env, body_mutated)
                orelse_aliases = _copy_aliases_dropping_sa(
                    local_aliases, body_sa_mutated | loop_targets, stmt.body
                )
                walk_block(
                    stmt.orelse, orelse_env, orelse_aliases, trailing=later_stmts
                )
                _invalidate_after_compound(stmt, local_env, local_aliases)
                merge_aliases(seen_aliases, local_aliases)
            elif isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    case_names = _pattern_bound_names(case.pattern)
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
                try_mutated = _mutated_names(stmt.body)
                try_sa_mutated = _mutated_names(stmt.body, include_calls=False)
                handler_stmts: list[ast.stmt] = []
                for handler in stmt.handlers:
                    h_names = {handler.name} if handler.name else set()
                    h_env = dict(local_env)
                    _drop_names(h_env, try_mutated | h_names)
                    h_aliases = _copy_aliases_dropping_sa(
                        local_aliases,
                        try_sa_mutated | h_names,
                        stmt.body,
                        drop_fresh=h_names,
                    )
                    walk_block(handler.body, h_env, h_aliases, h_names, later_stmts)
                    handler_stmts.extend(handler.body)
                else_env = dict(local_env)
                _drop_names(else_env, try_mutated)
                else_aliases = _copy_aliases_dropping_sa(
                    local_aliases, try_sa_mutated, stmt.body
                )
                walk_block(stmt.orelse, else_env, else_aliases, trailing=later_stmts)
                fin_env = dict(local_env)
                pre_fin = [*stmt.body, *handler_stmts, *stmt.orelse]
                _drop_names(fin_env, _mutated_names(pre_fin))
                fin_sa_mutated = _mutated_names(pre_fin, include_calls=False)
                fin_aliases = _copy_aliases_dropping_sa(
                    local_aliases, fin_sa_mutated, pre_fin
                )
                walk_block(stmt.finalbody, fin_env, fin_aliases, trailing=later_stmts)
                _invalidate_after_compound(stmt, local_env, local_aliases)
                merge_aliases(seen_aliases, local_aliases)
            elif child_blocks := list(_child_stmt_blocks(stmt)):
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
                    if isinstance(stmt, ast.While):
                        _drop_names(child_env, _mutated_names(stmt.body))
                        clear_sa_aliases(
                            child_aliases,
                            _mutated_names(stmt.body, include_calls=False),
                        )
                        drop_sa_attr_and_star(stmt.body, child_aliases)
                    walk_block(block, child_env, child_aliases, trailing=later_stmts)
                _invalidate_after_compound(stmt, local_env, local_aliases)
                merge_aliases(seen_aliases, local_aliases)
        return seen_aliases

    # Pass 1: evaluate top-level statements and definition headers in order.
    mod_env: SqlEnv = {}
    mod_aliases: dict[str, str] = (
        {SA_DISABLED_KEY: "1"} if is_sa_monkeypatched(tree) else {}
    )
    mod_dicts: set[str] = set()
    mod_vars = _mutated_names(tree.body, include_calls=False)
    top_defs: list[ast.stmt] = []
    for top_idx, top in enumerate(tree.body):
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            _apply_named_exprs(top, mod_env, mod_aliases, scan=has_walrus_or_setattr)
            check_stmt_calls(top, mod_env, mod_aliases)
            invalidate_fresh_loads(top, mod_aliases, mod_vars)
            mod_env.pop(top.name, None)
            clear_alias_name(mod_aliases, top.name)
            top_defs.append(top)
        elif list(_child_stmt_blocks(top)):
            merge_aliases(
                mod_aliases,
                walk_stmts(
                    [top],
                    mod_env,
                    mod_aliases,
                    dict_vars=mod_dicts,
                    enclosing_trailing=tree.body[top_idx + 1 :],
                    enclosing_vars=mod_vars,
                ),
            )
            _invalidate_after_compound(top, mod_env, mod_aliases)
            if isinstance(top, ast.Try) and SA_DISABLED_KEY not in mod_aliases:
                mod_aliases.update(_guaranteed_try_imports(top))
        else:
            _apply_named_exprs(top, mod_env, mod_aliases, scan=has_walrus_or_setattr)
            check_stmt_calls(top, mod_env, mod_aliases)
            _bind_assignment(top, mod_env, mod_aliases, mod_dicts, mod_vars)
            invalidate_fresh_loads(top, mod_aliases, mod_vars)
    _drop_names(
        mod_env,
        _assigned_global_names(tree, has_global, include_calls=True)
        | _mutated_container_globals(tree),
    )
    clear_sa_aliases(
        mod_aliases, _assigned_global_names(tree, has_global, include_calls=False)
    )
    merge_aliases(mod_aliases, _collect_global_sinks(tree, mod_aliases, has_global))
    mod_env.update(_collect_helper_returns(tree, mod_env, mod_aliases))

    # Pass 2: walk every function and class entrypoint with finalized bindings.
    walk_stmts(
        top_defs,
        mod_env,
        mod_aliases,
        dict_vars=mod_dicts,
        check_def_calls=False,
        enclosing_vars=mod_vars,
    )
    marker_ctx = (line_counts, bounded_lines, source_lines)
    for call, stmt_line, stmt_calls_count, method in pending_checks:
        if not call_has_bounded_marker(call, stmt_line, stmt_calls_count, *marker_ctx):
            msg = f"DML or dynamic SQL in {method}() needs `# bounded: <why>`"
            violations.append(f"{filename}:{call.lineno}: {msg}")
    return violations
