"""Scoped walk state and assignment target binders for DML guard."""

from __future__ import annotations

import ast
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

import migration_dml_guard_aliases as _al
import migration_dml_guard_ast as _ast
import migration_dml_guard_patch as _patch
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
            is_fresh = ctx.allow_fresh and _patch.is_isolated_fresh_call(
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
