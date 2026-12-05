"""AST and SQL static analyzer backing `test_migration_dml_guard.py`."""

from __future__ import annotations

import ast
import warnings
from collections.abc import Iterable, Iterator, Sequence

from migration_dml_guard_aliases import (
    KEY_ALIAS_PREFIX,
    SA_DISABLED_KEY,
    SA_MOD_PREFIX,
    SA_TEXT_PREFIX,
    assign_leaf_into_aliases,
    assign_leaf_target,
    bind_for_aliases,
    clear_alias_name,
    clear_attr_and_sa,
    clear_sa_aliases,
    dict_key_alias_method,
    drop_sa_attr_and_star,
    drop_sa_target_attr,
    exec_alias_method,
    import_aliases,
    imported_local_names,
    is_plain_seq_pair,
    is_sa_monkeypatched,
    merge_aliases,
    merge_unpacked_later,
    setattr_sa_root,
    target_names,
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


def _stmt_nodes_scoped(
    node: ast.AST,
) -> Iterator[tuple[ast.AST, frozenset[str], tuple[_LamScope, ...]]]:
    """Yield `(node, shadowed_names, lambda_scopes)` within `node`."""
    stack: list[tuple[ast.AST, frozenset[str], tuple[_LamScope, ...]]] = [
        (node, frozenset(), ())
    ]
    while stack:
        current, shadows, lam_scopes = stack.pop()
        yield current, shadows, lam_scopes
        if isinstance(current, ast.Lambda):
            for d in [*current.args.defaults, *current.args.kw_defaults]:
                if d is not None:
                    stack.append((d, shadows, lam_scopes))
            params = frozenset(_arg_names(current.args))
            new_scope: _LamScope = (params, tuple(_param_default_pairs(current.args)))
            stack.append((current.body, shadows | params, (*lam_scopes, new_scope)))
            continue
        if isinstance(
            current, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
        ):
            comp_shadows = set(shadows)
            for gen_idx, gen in enumerate(current.generators):
                gen_shadows = shadows if gen_idx == 0 else frozenset(comp_shadows)
                stack.append((gen.iter, gen_shadows, lam_scopes))
                comp_shadows.update(target_names(gen.target))
                for cond in gen.ifs:
                    stack.append((cond, frozenset(comp_shadows), lam_scopes))
            body_shadows = frozenset(comp_shadows)
            for child in ast.iter_child_nodes(current):
                if not isinstance(child, ast.comprehension):
                    stack.append((child, body_shadows, lam_scopes))
            continue
        for child in ast.iter_child_nodes(current):
            if isinstance(child, (ast.stmt, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            stack.append((child, shadows, lam_scopes))


def _stmt_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Yield AST nodes owned directly by `node`, stopping at nested definitions."""
    return (child for child, _, _ in _stmt_nodes_scoped(node))


def _arg_names(args: ast.arguments) -> set[str]:
    """Return every parameter name declared on a function signature."""
    extra = {s.arg for s in (args.vararg, args.kwarg) if s is not None}
    return extra | {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}


_MUTATING_METHODS = frozenset(
    {"append", "extend", "insert", "pop", "clear", "update"}
    | {"setdefault", "remove", "sort", "reverse", "add", "discard"}
)


def _mutating_call_target(node: ast.AST) -> str | None:
    """Return receiver variable name for an in-place mutating method call."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _MUTATING_METHODS
        and isinstance(node.func.value, ast.Name)
    ):
        return node.func.value.id
    return None


def _drop_names(env: SqlEnv, names: Iterable[str]) -> None:
    """Drop stale SQL bindings for every name in `names`."""
    for name in names:
        env.pop(name, None)


def _copy_aliases_dropping_sa(
    aliases: dict[str, str],
    drop_names: Iterable[str],
    nodes: Sequence[ast.stmt] = (),
) -> dict[str, str]:
    """Copy `aliases` and clear SQLAlchemy provenance for mutated/rebound names."""
    copied = dict(aliases)
    clear_sa_aliases(copied, drop_names)
    if nodes:
        drop_sa_attr_and_star(nodes, copied)
    return copied


def _invalidate_after_compound(
    stmt: ast.stmt, env: SqlEnv, aliases: dict[str, str]
) -> None:
    """Drop stale SQL values and conditional SQLAlchemy provenance after a block."""
    mutated = _mutated_names([stmt])
    _drop_names(env, mutated)
    clear_sa_aliases(aliases, mutated)
    drop_sa_attr_and_star([stmt], aliases)


def _invalidate_sql_target(target: ast.AST, env: SqlEnv) -> None:
    """Drop stale SQL bindings for variables written by `target`."""
    _drop_names(env, target_names(target))


def _pattern_bound_names(pattern: ast.pattern) -> set[str]:
    """Return variable names bound by a structural `match` pattern."""
    names: set[str] = set()
    for node in ast.walk(pattern):
        if isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            names.add(node.rest)
    return names


def _mutated_names(nodes: list[ast.stmt]) -> set[str]:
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
        elif (mut_target := _mutating_call_target(cur)) is not None:
            mutated.add(mut_target)
        stack.extend(ast.iter_child_nodes(cur))
    return mutated


_INTROSPECT_CALLS = frozenset(
    {"hasattr", "isinstance", "issubclass", "callable", "repr", "str", "id", "type"}
)


def _scope_introspect_shadows(
    stmts: list[ast.stmt], args: ast.arguments | None = None
) -> frozenset[str]:
    """Return builtin introspection names bound directly within a lexical scope."""
    bound = _mutated_names(stmts)
    if args is not None:
        bound |= _arg_names(args)
    return frozenset(bound & _INTROSPECT_CALLS)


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
) -> None:
    """Bind or invalidate target names from an assignment RHS expression."""
    src_env = dict(env) if eval_env is None else eval_env
    src_aliases = dict(aliases) if eval_aliases is None else eval_aliases
    for target in targets:
        if (
            is_plain_seq_pair(target, value)
            and isinstance(target, (ast.Tuple, ast.List))
            and isinstance(value, (ast.Tuple, ast.List))
        ):
            for sub_t, sub_v in zip(target.elts, value.elts, strict=True):
                _assign_targets(
                    [sub_t], sub_v, env, aliases, dict_vars, src_env, src_aliases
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
                target, alias, key_alias, aliases, src_aliases, value is not None
            )
        elif value is not None:
            assign_leaf_into_aliases(target, alias, key_alias, aliases, src_aliases)


def _bind_assignment(
    stmt: ast.stmt,
    env: SqlEnv,
    aliases: dict[str, str],
    dict_vars: set[str] | None = None,
) -> None:
    """Update or invalidate SQL bindings, preserving sink alias tracking."""
    if isinstance(stmt, ast.Assign):
        _assign_targets(stmt.targets, stmt.value, env, aliases, dict_vars)
    elif isinstance(stmt, ast.AnnAssign):
        _assign_targets([stmt.target], stmt.value, env, aliases, dict_vars)
    elif isinstance(stmt, ast.AugAssign):
        prev = env.get(stmt.target.id) if isinstance(stmt.target, ast.Name) else None
        rhs = (
            eval_sql_expr(stmt.value, env, _sa_refs(aliases))
            if isinstance(stmt.op, ast.Add)
            else None
        )
        _invalidate_sql_target(stmt.target, env)
        if isinstance(stmt.target, ast.Name):
            if (combined := add_sql_vals(prev, rhs)) is not None:
                env[stmt.target.id] = combined
            clear_alias_name(aliases, stmt.target.id)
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


def _apply_named_exprs(stmt: ast.stmt, env: SqlEnv, aliases: dict[str, str]) -> None:
    """Invalidate `:=`, `setattr`, and mutating calls before checking calls."""
    for node in _stmt_nodes(stmt):
        if isinstance(node, ast.NamedExpr):
            env.pop(node.target.id, None)
            clear_attr_and_sa(aliases, node.target.id)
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
            clear_sa_aliases(scoped, _mutated_names([sub]))
            drop_sa_attr_and_star([sub], scoped)
    return _sa_refs(scoped)


def _guaranteed_try_imports(stmt: ast.Try) -> dict[str, str]:
    """Return unconditional `sqlalchemy` imports from `try` whose handlers all raise."""
    if (
        not stmt.handlers
        or stmt.orelse
        or not all(h.body and isinstance(h.body[-1], ast.Raise) for h in stmt.handlers)
    ):
        return {}
    imported: dict[str, str] = {}
    for sub in stmt.body:
        if isinstance(sub, (ast.Import, ast.ImportFrom)):
            for name in imported_local_names(sub):
                clear_sa_aliases(imported, (name,))
            imported.update(import_aliases(sub))
        else:
            clear_sa_aliases(imported, _mutated_names([sub]))
            drop_sa_attr_and_star([sub], imported)
    fin_mutated = _mutated_names(stmt.finalbody)
    clear_sa_aliases(imported, fin_mutated)
    drop_sa_attr_and_star(stmt.finalbody, imported)
    return {
        k: v
        for k, v in imported.items()
        if k.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX))
    }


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


def _child_stmt_blocks(stmt: ast.stmt) -> Iterator[list[ast.stmt]]:
    """Yield every nested statement list owned by any compound statement."""
    for _, field_val in ast.iter_fields(stmt):
        if isinstance(field_val, list):
            if field_val and all(isinstance(item, ast.stmt) for item in field_val):
                yield field_val
            for item in field_val:
                if isinstance(item, ast.AST) and not isinstance(item, ast.stmt):
                    for _, nested in ast.iter_fields(item):
                        if (
                            isinstance(nested, list)
                            and nested
                            and all(isinstance(x, ast.stmt) for x in nested)
                        ):
                            yield nested


def _param_default_pairs(args: ast.arguments) -> Iterator[tuple[str, ast.AST]]:
    """Yield `(param_name, default_expr)` pairs declared on `args`."""
    pos = [*args.posonlyargs, *args.args]
    if args.defaults:
        for arg, default in zip(pos[-len(args.defaults) :], args.defaults, strict=True):
            yield arg.arg, default
    for arg, kw_default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        if kw_default is not None:
            yield arg.arg, kw_default


def _sa_refs(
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


def _later_aliases(nodes: list[ast.stmt], base: dict[str, str]) -> dict[str, str]:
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


def _decl_names(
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


def migration_dml_violations(source: str, filename: str) -> list[str]:
    """Return violations: `while` loops or unmarked/unresolvable DB DML calls."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        tree = ast.parse(source)
    source_lines = source.splitlines()
    bounded_lines = bounded_comment_lines(source)
    has_global, has_nonlocal = "global" in source, "nonlocal" in source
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
        check_def_calls: bool = True,
        scope_shadows: frozenset[str] = mod_shadows,
        closure_shadows: frozenset[str] = mod_shadows,
    ) -> dict[str, str]:
        """Walk statements sequentially; return union of DB aliases seen in blocks."""
        local_env = dict(env)
        local_aliases = dict(aliases)
        seen_aliases = dict(aliases)
        local_dicts = set(dict_vars or ())

        def walk_block(
            block: list[ast.stmt],
            block_env: SqlEnv,
            block_aliases: dict[str, str],
            rebound: set[str] | None = None,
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
                    scope_shadows=scope_shadows,
                    closure_shadows=closure_shadows,
                ),
            )
            if rebound:
                local_dicts.intersection_update(block_dicts | rebound)

        def check_header(stmt: ast.stmt) -> None:
            """Check definition-time decorators and defaults when enabled."""
            if check_def_calls:
                _apply_named_exprs(stmt, local_env, local_aliases)
                merge_aliases(seen_aliases, local_aliases)
                check_stmt_calls(stmt, local_env, local_aliases, scope_shadows)

        for idx, stmt in enumerate(stmts):
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                check_header(stmt)
                fn_env = dict(enclosing_env if enclosing_env is not None else local_env)
                fn_aliases = dict(local_aliases)
                merge_aliases(
                    fn_aliases, _later_aliases(stmts[idx + 1 :], local_aliases)
                )
                nonlocals = _decl_names(stmt, ast.Nonlocal, enabled=has_nonlocal)
                global_names = _decl_names(stmt, ast.Global, enabled=has_global)
                later_nonlocals = (
                    set().union(
                        *(
                            _decl_names(s, ast.Nonlocal, enabled=True)
                            for s in stmts[idx + 1 :]
                        )
                    )
                    if has_nonlocal
                    else set()
                )
                fn_rebound = (
                    _arg_names(stmt.args)
                    | nonlocals
                    | global_names
                    | later_nonlocals
                    | _mutated_names(stmts[idx + 1 :])
                )
                _drop_names(fn_env, fn_rebound)
                clear_sa_aliases(fn_aliases, fn_rebound)
                drop_sa_attr_and_star(stmts[idx + 1 :], fn_aliases)
                for gname in global_names:
                    clear_alias_name(fn_aliases, gname)
                    if gname in mod_aliases:
                        fn_aliases[gname] = mod_aliases[gname]
                    if (km := f"{KEY_ALIAS_PREFIX}{gname}") in mod_aliases:
                        fn_aliases[km] = mod_aliases[km]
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
                )
                if check_def_calls:
                    decls = _decl_names(
                        stmt,
                        ast.Nonlocal,
                        ast.Global,
                        enabled=has_global or has_nonlocal,
                    )
                    _drop_names(local_env, decls | {stmt.name})
                    clear_sa_aliases(local_aliases, decls)
                    clear_alias_name(local_aliases, stmt.name)
                continue
            if isinstance(stmt, ast.ClassDef):
                check_header(stmt)
                cls_env = dict(local_env)
                cls_mutated = _mutated_names(stmts[idx + 1 :])
                _drop_names(cls_env, cls_mutated)
                cls_aliases = _copy_aliases_dropping_sa(
                    local_aliases, cls_mutated, stmts[idx + 1 :]
                )
                cls_dicts = local_dicts - cls_mutated
                body_enclosing = enclosing_env if enclosing_env is not None else cls_env
                body_dicts = (
                    enclosing_dicts if enclosing_dicts is not None else cls_dicts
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
                        scope_shadows=cls_shadows,
                        closure_shadows=closure_shadows,
                    ),
                )
                merge_aliases(seen_aliases, local_aliases)
                continue
            _apply_named_exprs(stmt, local_env, local_aliases)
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
            _bind_assignment(stmt, local_env, local_aliases, local_dicts)
            merge_aliases(seen_aliases, local_aliases)
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                iter_sql = eval_sql_expr(stmt.iter, local_env, _sa_refs(local_aliases))
                loop_targets = target_names(stmt.target)
                body_mutated = _mutated_names(stmt.body)
                for_env = dict(local_env)
                _drop_names(for_env, body_mutated - loop_targets)
                _invalidate_sql_target(stmt.target, for_env)
                if iter_sql is not None:
                    _bind_target_names(stmt.target, iter_sql, for_env, id(stmt))
                for_aliases = _copy_aliases_dropping_sa(
                    local_aliases, body_mutated, stmt.body
                )
                for name in loop_targets:
                    clear_alias_name(for_aliases, name)
                bind_for_aliases(stmt.target, stmt.iter, for_aliases, local_aliases)
                walk_block(stmt.body, for_env, for_aliases, loop_targets)
                orelse_env = dict(local_env)
                _invalidate_sql_target(stmt.target, orelse_env)
                _drop_names(orelse_env, body_mutated)
                orelse_aliases = _copy_aliases_dropping_sa(
                    local_aliases, body_mutated | loop_targets, stmt.body
                )
                walk_block(stmt.orelse, orelse_env, orelse_aliases)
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
                    walk_block(case.body, case_env, case_aliases, case_names)
                _invalidate_after_compound(stmt, local_env, local_aliases)
                merge_aliases(seen_aliases, local_aliases)
            elif isinstance(stmt, (ast.Try, ast.TryStar)):
                walk_block(stmt.body, local_env, local_aliases)
                try_mutated = _mutated_names(stmt.body)
                handler_stmts: list[ast.stmt] = []
                for handler in stmt.handlers:
                    h_names = {handler.name} if handler.name else set()
                    h_env = dict(local_env)
                    _drop_names(h_env, try_mutated | h_names)
                    h_aliases = _copy_aliases_dropping_sa(
                        local_aliases, try_mutated | h_names, stmt.body
                    )
                    walk_block(handler.body, h_env, h_aliases, h_names)
                    handler_stmts.extend(handler.body)
                else_env = dict(local_env)
                _drop_names(else_env, try_mutated)
                else_aliases = _copy_aliases_dropping_sa(
                    local_aliases, try_mutated, stmt.body
                )
                walk_block(stmt.orelse, else_env, else_aliases)
                fin_env = dict(local_env)
                pre_fin = [*stmt.body, *handler_stmts, *stmt.orelse]
                fin_mutated = _mutated_names(pre_fin)
                _drop_names(fin_env, fin_mutated)
                fin_aliases = _copy_aliases_dropping_sa(
                    local_aliases, fin_mutated, pre_fin
                )
                walk_block(stmt.finalbody, fin_env, fin_aliases)
                _invalidate_after_compound(stmt, local_env, local_aliases)
                merge_aliases(seen_aliases, local_aliases)
            elif child_blocks := list(_child_stmt_blocks(stmt)):
                for block in child_blocks:
                    child_env, child_aliases = dict(local_env), dict(local_aliases)
                    if isinstance(stmt, (ast.With, ast.AsyncWith)):
                        for item in stmt.items:
                            if item.optional_vars is not None:
                                _invalidate_sql_target(item.optional_vars, child_env)
                                clear_sa_aliases(
                                    child_aliases, target_names(item.optional_vars)
                                )
                    if isinstance(stmt, ast.While):
                        while_mutated = _mutated_names(stmt.body)
                        _drop_names(child_env, while_mutated)
                        clear_sa_aliases(child_aliases, while_mutated)
                        drop_sa_attr_and_star(stmt.body, child_aliases)
                    walk_block(block, child_env, child_aliases)
                _invalidate_after_compound(stmt, local_env, local_aliases)
                merge_aliases(seen_aliases, local_aliases)
        return seen_aliases

    # Pass 1: evaluate top-level statements and definition headers in order.
    mod_env: SqlEnv = {}
    mod_aliases: dict[str, str] = (
        {SA_DISABLED_KEY: "1"} if is_sa_monkeypatched(tree) else {}
    )
    mod_dicts: set[str] = set()
    top_defs: list[ast.stmt] = []
    for top in tree.body:
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            _apply_named_exprs(top, mod_env, mod_aliases)
            check_stmt_calls(top, mod_env, mod_aliases)
            top_defs.append(top)
        elif list(_child_stmt_blocks(top)):
            merge_aliases(
                mod_aliases,
                walk_stmts([top], mod_env, mod_aliases, dict_vars=mod_dicts),
            )
            _invalidate_after_compound(top, mod_env, mod_aliases)
            if isinstance(top, ast.Try) and SA_DISABLED_KEY not in mod_aliases:
                mod_aliases.update(_guaranteed_try_imports(top))
        else:
            _apply_named_exprs(top, mod_env, mod_aliases)
            check_stmt_calls(top, mod_env, mod_aliases)
            _bind_assignment(top, mod_env, mod_aliases, mod_dicts)
    global_decls = _decl_names(tree, ast.Global, enabled=has_global)
    _drop_names(mod_env, global_decls)
    clear_sa_aliases(mod_aliases, global_decls)
    for def_node in top_defs:
        if hasattr(def_node, "name"):
            mod_env.pop(def_node.name, None)
            clear_alias_name(mod_aliases, def_node.name)
    mod_env.update(_collect_helper_returns(tree, mod_env, mod_aliases))

    # Pass 2: walk every function and class entrypoint with finalized bindings.
    walk_stmts(
        top_defs, mod_env, mod_aliases, dict_vars=mod_dicts, check_def_calls=False
    )
    marker_ctx = (line_counts, bounded_lines, source_lines)
    for call, stmt_line, stmt_calls_count, method in pending_checks:
        if not call_has_bounded_marker(call, stmt_line, stmt_calls_count, *marker_ctx):
            msg = f"DML or dynamic SQL in {method}() needs `# bounded: <why>`"
            violations.append(f"{filename}:{call.lineno}: {msg}")
    return violations
