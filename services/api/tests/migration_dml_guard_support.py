"""AST and SQL static analyzer backing `test_migration_dml_guard.py`."""

from __future__ import annotations

import ast
import warnings
from collections.abc import Iterator

from migration_dml_guard_sql import (
    ALWAYS_BOUNDED_METHODS,
    CHECKED_METHODS,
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


def _stmt_nodes_scoped(
    node: ast.AST,
) -> Iterator[tuple[ast.AST, frozenset[str], tuple[tuple[str, ast.AST], ...]]]:
    """Yield `(node, shadowed_names, lambda_defaults)` within `node`."""
    stack: list[tuple[ast.AST, frozenset[str], tuple[tuple[str, ast.AST], ...]]] = [
        (node, frozenset(), ())
    ]
    while stack:
        current, shadows, lam_defs = stack.pop()
        yield current, shadows, lam_defs
        if isinstance(current, ast.Lambda):
            for d in [*current.args.defaults, *current.args.kw_defaults]:
                if d is not None:
                    stack.append((d, shadows, lam_defs))
            new_defs = tuple(_param_default_pairs(current.args))
            stack.append(
                (current.body, shadows | _arg_names(current.args), lam_defs + new_defs)
            )
            continue
        if isinstance(
            current, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
        ):
            comp_shadows = set(shadows)
            for gen_idx, gen in enumerate(current.generators):
                gen_shadows = shadows if gen_idx == 0 else frozenset(comp_shadows)
                stack.append((gen.iter, gen_shadows, lam_defs))
                _collect_target_names(gen.target, comp_shadows)
                for cond in gen.ifs:
                    stack.append((cond, frozenset(comp_shadows), lam_defs))
            body_shadows = frozenset(comp_shadows)
            for child in ast.iter_child_nodes(current):
                if not isinstance(child, ast.comprehension):
                    stack.append((child, body_shadows, lam_defs))
            continue
        for child in ast.iter_child_nodes(current):
            if isinstance(child, (ast.stmt, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            stack.append((child, shadows, lam_defs))


def _stmt_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Yield AST nodes owned directly by `node`, stopping at nested definitions."""
    for child, _, _ in _stmt_nodes_scoped(node):
        yield child


def _arg_names(args: ast.arguments) -> set[str]:
    """Return every parameter name declared on a function signature."""
    positional = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    names = {arg.arg for arg in positional}
    for star in (args.vararg, args.kwarg):
        if star is not None:
            names.add(star.arg)
    return names


_MUTATING_METHODS = frozenset(
    {
        "append",
        "extend",
        "insert",
        "pop",
        "clear",
        "update",
        "setdefault",
        "remove",
        "sort",
        "reverse",
        "add",
        "discard",
    }
)


def _subscript_root_name(node: ast.AST) -> str | None:
    """Return base variable name for nested `obj[k]` subscript targets."""
    cur = node
    while isinstance(cur, ast.Subscript):
        cur = cur.value
    return cur.id if isinstance(cur, ast.Name) else None


def _collect_target_names(target: ast.AST, out: set[str]) -> None:
    """Collect variable names written directly or via subscript by `target`."""
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, ast.Subscript):
        if root := _subscript_root_name(target):
            out.add(root)
    elif isinstance(target, ast.Starred):
        _collect_target_names(target.value, out)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _collect_target_names(elt, out)


def _invalidate_sql_target(target: ast.AST, env: SqlEnv) -> None:
    """Drop stale SQL bindings for variables written by `target`."""
    names: set[str] = set()
    _collect_target_names(target, names)
    for name in names:
        env.pop(name, None)


def _pattern_bound_names(pattern: ast.pattern) -> set[str]:
    """Return variable names bound by a structural `match` pattern."""
    names: set[str] = set()
    for node in ast.walk(pattern):
        if isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            names.add(node.rest)
    return names


def _imported_local_names(stmt: ast.Import | ast.ImportFrom) -> list[str]:
    """Return local names bound by an `import` or `from ... import ...` statement."""
    if isinstance(stmt, ast.Import):
        return [alias.asname or alias.name.split(".")[0] for alias in stmt.names]
    if any(alias.name == "*" for alias in stmt.names):
        return [*CHECKED_METHODS] if (stmt.module or "") == "alembic.op" else []
    return [alias.asname or alias.name for alias in stmt.names]


def _import_from_aliases(stmt: ast.ImportFrom) -> dict[str, str]:
    """Return `{local_name: method}` for checked DB calls imported from `alembic.op`."""
    if (stmt.module or "") != "alembic.op":
        return {}
    if any(alias.name == "*" for alias in stmt.names):
        return {name: name for name in CHECKED_METHODS}
    return {
        alias.asname or alias.name: alias.name
        for alias in stmt.names
        if alias.name in CHECKED_METHODS
    }


def _mutated_names(nodes: list[ast.stmt]) -> set[str]:
    """Collect variable names rebound anywhere inside `nodes` in current scope."""
    mutated: set[str] = set()
    stack: list[ast.AST] = list(nodes)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            mutated.add(cur.name)
            continue
        if isinstance(cur, ast.Assign):
            for target in cur.targets:
                _collect_target_names(target, mutated)
        elif isinstance(cur, (ast.AnnAssign, ast.AugAssign)):
            _collect_target_names(cur.target, mutated)
        elif isinstance(cur, ast.Delete):
            for target in cur.targets:
                _collect_target_names(target, mutated)
        elif isinstance(cur, (ast.For, ast.AsyncFor)):
            _collect_target_names(cur.target, mutated)
        elif isinstance(cur, (ast.With, ast.AsyncWith)):
            for item in cur.items:
                if item.optional_vars is not None:
                    _collect_target_names(item.optional_vars, mutated)
        elif isinstance(cur, (ast.Import, ast.ImportFrom)):
            mutated.update(_imported_local_names(cur))
        elif isinstance(cur, ast.ExceptHandler) and cur.name:
            mutated.add(cur.name)
        elif isinstance(cur, ast.NamedExpr):
            mutated.add(cur.target.id)
        elif isinstance(cur, (ast.MatchAs, ast.MatchStar)) and cur.name:
            mutated.add(cur.name)
        elif isinstance(cur, ast.MatchMapping) and cur.rest:
            mutated.add(cur.rest)
        elif (
            isinstance(cur, ast.Call)
            and isinstance(cur.func, ast.Attribute)
            and cur.func.attr in _MUTATING_METHODS
            and isinstance(cur.func.value, ast.Name)
        ):
            mutated.add(cur.func.value.id)
        stack.extend(ast.iter_child_nodes(cur))
    return mutated


def _combine_sink_methods(first: str | None, second: str | None) -> str | None:
    """Preserve strongest DB sink marker requirement across alternatives."""
    if first is None and second is None:
        return None
    if first in ALWAYS_BOUNDED_METHODS or second in ALWAYS_BOUNDED_METHODS:
        return "bulk_insert"
    return first if first == second else "execute"


def _exec_alias_method(node: ast.AST, aliases: dict[str, str]) -> str | None:
    """Return checked DB method name when `node` names, aliases, or getattr's one."""
    if isinstance(node, ast.Attribute) and node.attr in CHECKED_METHODS:
        return node.attr
    if isinstance(node, ast.Name) and node.id in aliases:
        return aliases[node.id]
    if isinstance(node, ast.NamedExpr):
        return _exec_alias_method(node.value, aliases)
    if isinstance(node, ast.Subscript) and isinstance(
        node.value, (ast.Tuple, ast.List, ast.Dict)
    ):
        items = (
            node.value.values if isinstance(node.value, ast.Dict) else node.value.elts
        )
        combined: str | None = None
        for item in items:
            if item is not None:
                combined = _combine_sink_methods(
                    combined, _exec_alias_method(item, aliases)
                )
        return combined
    if isinstance(node, ast.IfExp):
        return _combine_sink_methods(
            _exec_alias_method(node.body, aliases),
            _exec_alias_method(node.orelse, aliases),
        )
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and isinstance(node.args[1].value, str)
        and node.args[1].value in CHECKED_METHODS
    ):
        return node.args[1].value
    return None


_INTROSPECT_CALLS = frozenset(
    {"hasattr", "isinstance", "issubclass", "callable", "repr", "str", "id", "type"}
)


def _shadowed_introspect_names(tree: ast.AST) -> frozenset[str]:
    """Return builtin introspection names bound anywhere in `tree`."""
    bound = _mutated_names(list(getattr(tree, "body", ())))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            bound.add(node.name)
            bound.update(_arg_names(node.args))
            bound.update(_mutated_names(node.body))
        elif isinstance(node, ast.ClassDef):
            bound.add(node.name)
            bound.update(_mutated_names(node.body))
        elif isinstance(node, ast.Lambda):
            bound.update(_arg_names(node.args))
        elif isinstance(node, ast.comprehension):
            _collect_target_names(node.target, bound)
    return frozenset(bound & _INTROSPECT_CALLS)


def _checked_call_method(
    call: ast.Call,
    aliases: dict[str, str],
    shadowed_introspect: frozenset[str] = frozenset(),
) -> str | None:
    """Return checked DB method called directly, aliased, or escaped as an arg."""
    method = _exec_alias_method(call.func, aliases)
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
        if escaped := _exec_alias_method(arg, aliases):
            return escaped
    return None


def _merge_aliases(dst: dict[str, str], src: dict[str, str]) -> None:
    """Keep all possible DB sink aliases across control-flow merges."""
    for name, method in src.items():
        if name not in dst:
            dst[name] = method
        elif (merged := _combine_sink_methods(dst[name], method)) is not None:
            dst[name] = merged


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
            isinstance(target, (ast.Tuple, ast.List))
            and isinstance(value, (ast.Tuple, ast.List))
            and not any(isinstance(e, ast.Starred) for e in (*target.elts, *value.elts))
            and len(target.elts) == len(value.elts)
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
            sql = None if value is None else eval_sql_expr(value, src_env)
        alias = None if value is None else _exec_alias_method(value, src_aliases)
        _invalidate_sql_target(target, env)
        if isinstance(target, ast.Name):
            if dict_vars is not None:
                dict_vars.discard(target.id)
                if isinstance(value, ast.Dict) and sql is not None:
                    dict_vars.add(target.id)
            if sql is not None:
                env[target.id] = sql
            if alias is not None:
                aliases[target.id] = alias
            elif value is not None:
                aliases.pop(target.id, None)
        elif value is not None:
            names: set[str] = set()
            _collect_target_names(target, names)
            seq_alias: str | None = None
            if isinstance(value, (ast.Tuple, ast.List)):
                for elt in value.elts:
                    seq_alias = _combine_sink_methods(
                        seq_alias, _exec_alias_method(elt, src_aliases)
                    )
            for name in names:
                if seq_alias is not None:
                    aliases[name] = seq_alias
                else:
                    aliases.pop(name, None)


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
        rhs = eval_sql_expr(stmt.value, env) if isinstance(stmt.op, ast.Add) else None
        _invalidate_sql_target(stmt.target, env)
        if isinstance(stmt.target, ast.Name):
            if (combined := add_sql_vals(prev, rhs)) is not None:
                env[stmt.target.id] = combined
            aliases.pop(stmt.target.id, None)
    elif isinstance(stmt, ast.Delete):
        for target in stmt.targets:
            _invalidate_sql_target(target, env)
            names: set[str] = set()
            _collect_target_names(target, names)
            for name in names:
                aliases.pop(name, None)
    elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
        for name in _imported_local_names(stmt):
            env.pop(name, None)
            aliases.pop(name, None)
        if isinstance(stmt, ast.ImportFrom):
            if any(alias.name == "*" for alias in stmt.names):
                env.clear()
            aliases.update(_import_from_aliases(stmt))


def _apply_named_exprs(stmt: ast.stmt, env: SqlEnv, aliases: dict[str, str]) -> None:
    """Invalidate `:=` and collection-mutating calls before checking statement calls."""
    for node in _stmt_nodes(stmt):
        if isinstance(node, ast.NamedExpr):
            env.pop(node.target.id, None)
            if alias := _exec_alias_method(node.value, aliases):
                aliases[node.target.id] = alias
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _MUTATING_METHODS
            and isinstance(node.func.value, ast.Name)
        ):
            env.pop(node.func.value.id, None)


def _bind_for_aliases(
    target: ast.AST, iter_node: ast.AST, aliases: dict[str, str]
) -> None:
    """Propagate DB sink aliases from static tuple/list loop iterables to `target`."""
    if not isinstance(iter_node, (ast.Tuple, ast.List)):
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
            _bind_for_aliases(sub_target, ast.Tuple(elts=col_nodes), aliases)
        return
    combined: str | None = None
    for elt in iter_node.elts:
        method = _exec_alias_method(elt, aliases)
        if method is None and isinstance(elt, (ast.Tuple, ast.List)):
            for sub in elt.elts:
                method = _combine_sink_methods(method, _exec_alias_method(sub, aliases))
        combined = _combine_sink_methods(combined, method)
    if combined is not None:
        names: set[str] = set()
        _collect_target_names(target, names)
        for name in names:
            _merge_aliases(aliases, {name: combined})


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


def _collect_helper_returns(tree: ast.Module, base_env: SqlEnv) -> SqlEnv:
    """Collect helper functions whose every `return` expression resolves statically."""
    out: SqlEnv = {}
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
            for name in _arg_names(stmt.args) | _mutated_names(stmt.body):
                fn_env.pop(name, None)
            returns = _helper_direct_returns(stmt)
            if not returns:
                continue
            evals = [
                None if ret.value is None else eval_sql_expr(ret.value, fn_env)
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


def _later_aliases(nodes: list[ast.stmt], base: dict[str, str]) -> dict[str, str]:
    """Collect DB sink aliases assigned after a closure in the same block."""
    out: dict[str, str] = {}
    aliases = dict(base)
    stack: list[ast.AST] = list(reversed(nodes))
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if (
            isinstance(cur, (ast.Assign, ast.AnnAssign))
            and getattr(cur, "value", None) is not None
        ):
            val: ast.AST | None = cur.value
            if val is not None and (method := _exec_alias_method(val, aliases)):
                targets = cur.targets if isinstance(cur, ast.Assign) else [cur.target]
                names: set[str] = set()
                for target in targets:
                    _collect_target_names(target, names)
                for name in names:
                    _merge_aliases(out, {name: method})
                    _merge_aliases(aliases, {name: method})
        elif isinstance(cur, ast.NamedExpr):
            if method := _exec_alias_method(cur.value, aliases):
                _merge_aliases(out, {cur.target.id: method})
                _merge_aliases(aliases, {cur.target.id: method})
        elif isinstance(cur, ast.ImportFrom):
            imported = _import_from_aliases(cur)
            _merge_aliases(out, imported)
            _merge_aliases(aliases, imported)
        for child in reversed(list(ast.iter_child_nodes(cur))):
            stack.append(child)
    return out


def _file_checked_call_line_counts(
    tree: ast.AST, shadowed_introspect: frozenset[str] = frozenset()
) -> dict[int, int]:
    """Count checked DB and alias calls touching each 1-based line in the file."""
    candidate_aliases: dict[str, str] = {}
    nodes = list(ast.walk(tree))

    def record(name: str, val_node: ast.AST) -> bool:
        """Merge candidate alias for `name` from `val_node`; return True if changed."""
        if (method := _exec_alias_method(val_node, candidate_aliases)) is None:
            return False
        prev = candidate_aliases.get(name)
        _merge_aliases(candidate_aliases, {name: method})
        return candidate_aliases.get(name) != prev

    def record_target(target: ast.AST, val_node: ast.AST) -> bool:
        """Unpack tuple/list targets positionally or bind all target names."""
        if (
            isinstance(target, (ast.Tuple, ast.List))
            and isinstance(val_node, (ast.Tuple, ast.List))
            and not any(
                isinstance(e, ast.Starred) for e in (*target.elts, *val_node.elts)
            )
            and len(target.elts) == len(val_node.elts)
        ):
            updated = False
            for sub_t, sub_v in zip(target.elts, val_node.elts, strict=True):
                updated |= record_target(sub_t, sub_v)
            return updated
        names: set[str] = set()
        _collect_target_names(target, names)
        if isinstance(val_node, (ast.Tuple, ast.List)):
            updated = False
            for elt in val_node.elts:
                for name in names:
                    updated |= record(name, elt)
            return updated
        updated = False
        for name in names:
            updated |= record(name, val_node)
        return updated

    for node in nodes:
        if isinstance(node, ast.ImportFrom):
            _merge_aliases(candidate_aliases, _import_from_aliases(node))
    changed = True
    while changed:
        changed = False
        for node in nodes:
            if (
                isinstance(node, (ast.Assign, ast.AnnAssign))
                and getattr(node, "value", None) is not None
            ):
                val = node.value
                if val is not None:
                    targets = (
                        node.targets if isinstance(node, ast.Assign) else [node.target]
                    )
                    for target in targets:
                        changed |= record_target(target, val)
            elif isinstance(node, ast.NamedExpr):
                changed |= record(node.target.id, node.value)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                for name, default in _param_default_pairs(node.args):
                    changed |= record(name, default)
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                before = dict(candidate_aliases)
                _bind_for_aliases(node.target, node.iter, candidate_aliases)
                if candidate_aliases != before:
                    changed = True
    counts: dict[int, int] = {}
    for node in nodes:
        if isinstance(node, ast.Call) and _checked_call_method(
            node, candidate_aliases, shadowed_introspect
        ):
            end_line = node.end_lineno or node.lineno
            for line in range(node.lineno, end_line + 1):
                counts[line] = counts.get(line, 0) + 1
    return counts


def _global_decl_names(tree: ast.AST) -> set[str]:
    """Return variable names declared `global` anywhere in the module."""
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            out.update(node.names)
    return out


def migration_dml_violations(source: str, filename: str) -> list[str]:
    """Return violations: `while` loops or unmarked/unresolvable DB DML calls."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        tree = ast.parse(source)
    source_lines = source.splitlines()
    bounded_lines = bounded_comment_lines(source)
    shadowed_introspect = _shadowed_introspect_names(tree)
    line_counts = _file_checked_call_line_counts(tree, shadowed_introspect)
    violations: list[str] = []

    def check_expr_calls(
        roots: list[ast.AST],
        stmt_line: int,
        env: SqlEnv,
        aliases: dict[str, str],
    ) -> None:
        """Flag unmarked or dynamic DB execution calls within expression subtrees."""
        checked: list[tuple[ast.Call, str, frozenset[str], dict[str, str]]] = []
        for root in roots:
            for node, shadows, lam_defs in _stmt_nodes_scoped(root):
                if not isinstance(node, ast.Call):
                    continue
                if lam_defs:
                    call_aliases = dict(aliases)
                    for name, default in lam_defs:
                        if m := _exec_alias_method(default, call_aliases):
                            call_aliases[name] = m
                else:
                    call_aliases = aliases
                if (
                    method := _checked_call_method(
                        node, call_aliases, shadowed_introspect
                    )
                ) is not None:
                    checked.append((node, method, shadows, call_aliases))
        for call, method, shadows, call_aliases in checked:
            if (
                method in ALWAYS_BOUNDED_METHODS
                or _exec_alias_method(call.func, call_aliases) is None
            ):
                needs_marker = True
            else:
                call_env = (
                    {k: v for k, v in env.items() if k not in shadows}
                    if shadows
                    else env
                )
                arg = _execute_sql_arg(call)
                sql = None if arg is None else eval_sql_expr(arg, call_env)
                needs_marker = sql is None or has_val_top_level_dml(sql)
            if needs_marker and not call_has_bounded_marker(
                call,
                stmt_line,
                len(checked),
                line_counts,
                bounded_lines,
                source_lines,
            ):
                violations.append(
                    f"{filename}:{call.lineno}: DML or dynamic SQL in "
                    f"{method}() needs `# bounded: <why>`"
                )

    def check_stmt_calls(stmt: ast.stmt, env: SqlEnv, aliases: dict[str, str]) -> None:
        """Flag forbidden while loops and unmarked or dynamic DB execution calls."""
        if isinstance(stmt, ast.While):
            violations.append(
                f"{filename}:{stmt.lineno}: while loop is forbidden in migrations"
            )
        check_expr_calls([stmt], stmt.lineno, env, aliases)

    def walk_stmts(
        stmts: list[ast.stmt],
        env: SqlEnv,
        aliases: dict[str, str],
        enclosing_env: SqlEnv | None = None,
        dict_vars: set[str] | None = None,
        *,
        check_def_calls: bool = True,
    ) -> dict[str, str]:
        """Walk statements sequentially; return union of DB aliases seen in blocks."""
        local_env = dict(env)
        local_aliases = dict(aliases)
        seen_aliases = dict(aliases)
        local_dicts = set(dict_vars or ())

        def walk_block(
            block: list[ast.stmt], block_env: SqlEnv, block_aliases: dict[str, str]
        ) -> None:
            """Walk a nested block inheriting dict bindings and merge aliases."""
            _merge_aliases(
                local_aliases,
                walk_stmts(
                    block,
                    block_env,
                    block_aliases,
                    enclosing_env=enclosing_env,
                    dict_vars=local_dicts,
                ),
            )

        for idx, stmt in enumerate(stmts):
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if check_def_calls:
                    _apply_named_exprs(stmt, local_env, local_aliases)
                    _merge_aliases(seen_aliases, local_aliases)
                    check_stmt_calls(stmt, local_env, local_aliases)
                fn_env = dict(enclosing_env if enclosing_env is not None else local_env)
                fn_aliases = dict(local_aliases)
                _merge_aliases(
                    fn_aliases, _later_aliases(stmts[idx + 1 :], local_aliases)
                )
                nonlocals: set[str] = {
                    name
                    for node in ast.walk(stmt)
                    if isinstance(node, ast.Nonlocal)
                    for name in node.names
                }
                for name in (
                    _arg_names(stmt.args) | nonlocals | _mutated_names(stmts[idx + 1 :])
                ):
                    fn_env.pop(name, None)
                for name in _arg_names(stmt.args):
                    fn_aliases.pop(name, None)
                for name, default in _param_default_pairs(stmt.args):
                    if method := _exec_alias_method(default, local_aliases):
                        fn_aliases[name] = method
                walk_stmts(stmt.body, fn_env, fn_aliases)
                if check_def_calls:
                    for name in nonlocals | {
                        n
                        for nd in ast.walk(stmt)
                        if isinstance(nd, ast.Global)
                        for n in nd.names
                    }:
                        local_env.pop(name, None)
                    local_env.pop(stmt.name, None)
                    local_aliases.pop(stmt.name, None)
                continue
            if isinstance(stmt, ast.ClassDef):
                if check_def_calls:
                    _apply_named_exprs(stmt, local_env, local_aliases)
                    _merge_aliases(seen_aliases, local_aliases)
                    check_stmt_calls(stmt, local_env, local_aliases)
                cls_env, cls_aliases = dict(local_env), dict(local_aliases)
                for name in _mutated_names(stmts[idx + 1 :]):
                    cls_env.pop(name, None)
                body_enclosing = enclosing_env if enclosing_env is not None else cls_env
                _merge_aliases(
                    local_aliases,
                    walk_stmts(
                        stmt.body,
                        cls_env,
                        cls_aliases,
                        enclosing_env=body_enclosing,
                        dict_vars=local_dicts,
                    ),
                )
                _merge_aliases(seen_aliases, local_aliases)
                continue
            _apply_named_exprs(stmt, local_env, local_aliases)
            _merge_aliases(seen_aliases, local_aliases)
            if isinstance(stmt, ast.Match):
                check_expr_calls([stmt.subject], stmt.lineno, local_env, local_aliases)
            else:
                check_stmt_calls(stmt, local_env, local_aliases)
            _bind_assignment(stmt, local_env, local_aliases, local_dicts)
            _merge_aliases(seen_aliases, local_aliases)
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                iter_sql = eval_sql_expr(stmt.iter, local_env)
                target_names: set[str] = set()
                _collect_target_names(stmt.target, target_names)
                for_env, for_aliases = dict(local_env), dict(local_aliases)
                for name in _mutated_names(stmt.body) - target_names:
                    for_env.pop(name, None)
                _invalidate_sql_target(stmt.target, for_env)
                if iter_sql is not None:
                    _bind_target_names(stmt.target, iter_sql, for_env, id(stmt))
                _bind_for_aliases(stmt.target, stmt.iter, for_aliases)
                walk_block(stmt.body, for_env, for_aliases)
                orelse_env = dict(local_env)
                _invalidate_sql_target(stmt.target, orelse_env)
                for name in _mutated_names(stmt.body):
                    orelse_env.pop(name, None)
                walk_block(stmt.orelse, orelse_env, dict(local_aliases))
                for name in _mutated_names([stmt]):
                    local_env.pop(name, None)
                _merge_aliases(seen_aliases, local_aliases)
            elif isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    case_env = dict(local_env)
                    for name in _pattern_bound_names(case.pattern):
                        case_env.pop(name, None)
                    if case.guard is not None:
                        check_expr_calls(
                            [case.guard],
                            getattr(case.guard, "lineno", stmt.lineno),
                            case_env,
                            local_aliases,
                        )
                    walk_block(case.body, case_env, dict(local_aliases))
                for name in _mutated_names([stmt]):
                    local_env.pop(name, None)
                _merge_aliases(seen_aliases, local_aliases)
            elif isinstance(stmt, (ast.Try, ast.TryStar)):
                walk_block(stmt.body, local_env, local_aliases)
                try_mutated = _mutated_names(stmt.body)
                handler_stmts: list[ast.stmt] = []
                for handler in stmt.handlers:
                    h_env = dict(local_env)
                    for name in try_mutated | (
                        {handler.name} if handler.name else set()
                    ):
                        h_env.pop(name, None)
                    walk_block(handler.body, h_env, dict(local_aliases))
                    handler_stmts.extend(handler.body)
                else_env = dict(local_env)
                for name in try_mutated:
                    else_env.pop(name, None)
                walk_block(stmt.orelse, else_env, dict(local_aliases))
                fin_env = dict(local_env)
                prior = [*stmt.body, *handler_stmts, *stmt.orelse]
                for name in _mutated_names(prior):
                    fin_env.pop(name, None)
                walk_block(stmt.finalbody, fin_env, dict(local_aliases))
                for name in _mutated_names([stmt]):
                    local_env.pop(name, None)
                _merge_aliases(seen_aliases, local_aliases)
            elif child_blocks := list(_child_stmt_blocks(stmt)):
                for block in child_blocks:
                    child_env, child_aliases = dict(local_env), dict(local_aliases)
                    if isinstance(stmt, (ast.With, ast.AsyncWith)):
                        for item in stmt.items:
                            if item.optional_vars is not None:
                                _invalidate_sql_target(item.optional_vars, child_env)
                    if isinstance(stmt, ast.While):
                        for name in _mutated_names(stmt.body):
                            child_env.pop(name, None)
                    walk_block(block, child_env, child_aliases)
                for name in _mutated_names([stmt]):
                    local_env.pop(name, None)
                _merge_aliases(seen_aliases, local_aliases)
        return seen_aliases

    # Pass 1: evaluate top-level statements and definition headers in order.
    mod_env: SqlEnv = {}
    mod_aliases: dict[str, str] = {}
    top_defs: list[ast.stmt] = []
    for top in tree.body:
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            _apply_named_exprs(top, mod_env, mod_aliases)
            check_stmt_calls(top, mod_env, mod_aliases)
            top_defs.append(top)
        elif list(_child_stmt_blocks(top)):
            mod_aliases.update(walk_stmts([top], mod_env, mod_aliases))
            for name in _mutated_names([top]):
                mod_env.pop(name, None)
        else:
            _apply_named_exprs(top, mod_env, mod_aliases)
            check_stmt_calls(top, mod_env, mod_aliases)
            _bind_assignment(top, mod_env, mod_aliases)
    for name in _global_decl_names(tree):
        mod_env.pop(name, None)
    for def_node in top_defs:
        if hasattr(def_node, "name"):
            mod_env.pop(def_node.name, None)
            mod_aliases.pop(def_node.name, None)
    mod_env.update(_collect_helper_returns(tree, mod_env))

    # Pass 2: walk every function and class entrypoint with finalized bindings.
    walk_stmts(top_defs, mod_env, mod_aliases, check_def_calls=False)
    return violations
