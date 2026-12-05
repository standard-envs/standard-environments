"""SQL comment/literal stripper and top-level DML detector for the migration guard."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable
from itertools import product

SqlVal = str | tuple[str, ...]
SqlEnv = dict[str, SqlVal]


class LoopAlts(tuple[str, ...]):
    """Distinct alternatives for one loop target; string ops broadcast cleanly."""


_TOP_LEVEL_DML = re.compile(
    r"^\s*(?:(?:INSERT|UPDATE|DELETE|MERGE|TRUNCATE|COPY|DO|CALL|CLUSTER"
    r"|VACUUM\s+(?:FULL\b|\([^)]*\bFULL\b)|REFRESH\s+MATERIALIZED)\b"
    r"|CREATE\s+(?:MATERIALIZED\s+VIEW"
    r"|(?:(?:GLOBAL|LOCAL)\s+)?(?:TEMP(?:ORARY)?\s+|UNLOGGED\s+)?TABLE)\b"
    r".*\bAS\s+\(*\s*(?:SELECT|WITH|VALUES|TABLE)\b"
    r"|ALTER\s+TABLE\b.*\bUSING\b"
    r"|SELECT\b.*(?:\bINTO\b|\b[A-Za-z_]\w*\s*\()"
    r"|VALUES\b.*\b[A-Za-z_]\w*\s*\("
    r"|EXPLAIN\b.*\bANALYZE\b"
    r"|PREPARE\b|EXECUTE\b"
    r"|WITH\b.*\b(?:INSERT|UPDATE|DELETE|MERGE|"
    r"SELECT\b.*(?:\bINTO\b|\b[A-Za-z_]\w*\s*\()))",
    re.IGNORECASE | re.DOTALL,
)
_DOLLAR_TAG = re.compile(r"\$(?:[^\W\d]\w*)?\$")


def _is_word_boundary(sql: str, pos: int) -> bool:
    """True when `pos` does not immediately follow an identifier character."""
    return pos == 0 or not (sql[pos - 1].isalnum() or sql[pos - 1] in {"_", "$"})


def _scan_quoted_span(
    sql: str, idx: int, quote: str, *, escape_backslash: bool = False
) -> int | None:
    """Scan past a single- or double-quoted SQL span; return end index or None."""
    idx += 1
    length = len(sql)
    while idx < length:
        ch = sql[idx]
        if escape_backslash and ch == "\\":
            if idx + 1 >= length:
                return None
            idx += 2
        elif ch == quote:
            if idx + 1 < length and sql[idx + 1] == quote:
                idx += 2
            else:
                return idx + 1
        else:
            idx += 1
    return None


def strip_sql_non_top_level(sql: str) -> str | None:
    """Strip comments, quoted spans, and dollar quotes; return None if unclosed."""
    out: list[str] = []
    idx, length = 0, len(sql)
    cont_escape: bool | None = None
    saw_nl = False
    while idx < length:
        if sql.startswith("--", idx):
            lf, cr = sql.find("\n", idx), sql.find("\r", idx)
            ends = [pos for pos in (lf, cr) if pos != -1]
            idx = min(ends) if ends else length
            continue
        if sql.startswith("/*", idx):
            start = idx
            depth, idx = 1, idx + 2
            while idx < length and depth > 0:
                if sql.startswith("/*", idx):
                    depth, idx = depth + 1, idx + 2
                elif sql.startswith("*/", idx):
                    depth, idx = depth - 1, idx + 2
                else:
                    idx += 1
            if depth != 0:
                return None
            if "\n" in sql[start:idx] or "\r" in sql[start:idx]:
                saw_nl = True
            out.append(" ")
            continue
        if sql[idx].isspace():
            if sql[idx] in {"\n", "\r"}:
                saw_nl = True
            out.append(sql[idx])
            idx += 1
            continue
        if sql[idx] in {"'", '"'}:
            quote = sql[idx]
            if quote == "'" and cont_escape is not None and saw_nl:
                escape_backslash = cont_escape
            else:
                escape_backslash = (
                    quote == "'"
                    and idx > 0
                    and sql[idx - 1] in {"E", "e"}
                    and _is_word_boundary(sql, idx - 1)
                )
            span_end = _scan_quoted_span(
                sql, idx, quote, escape_backslash=escape_backslash
            )
            if span_end is None:
                return None
            idx = span_end
            out.append(" _ident_ " if quote == '"' else " ")
            cont_escape = escape_backslash if quote == "'" else None
            saw_nl = False
            continue
        if (
            sql[idx] == "$"
            and _is_word_boundary(sql, idx)
            and (tag_m := _DOLLAR_TAG.match(sql, idx))
        ):
            tag = tag_m.group(0)
            close = sql.find(tag, tag_m.end())
            if close == -1:
                return None
            idx = close + len(tag)
            out.append(" ")
            cont_escape, saw_nl = None, False
            continue
        out.append(sql[idx])
        cont_escape, saw_nl = None, False
        idx += 1
    return "".join(out)


def has_top_level_dml(sql: str) -> bool:
    """Return True when SQL runs top-level DML, calls, EXPLAIN ANALYZE, or unclosed."""
    cleaned = strip_sql_non_top_level(sql)
    if cleaned is None:
        return True
    return any(_TOP_LEVEL_DML.match(stmt) for stmt in cleaned.split(";"))


def has_val_top_level_dml(val: SqlVal) -> bool:
    """Return True if a resolved SQL string or any tuple element runs top-level DML."""
    if isinstance(val, tuple):
        return any(has_top_level_dml(item) for item in val)
    return has_top_level_dml(val)


def flatten_sql_vals(vals: list[SqlVal | None]) -> tuple[str, ...] | None:
    """Flatten resolved SQL strings/tuples or fail closed with None."""
    out: list[str] = []
    for val in vals:
        if val is None:
            return None
        if isinstance(val, tuple):
            out.extend(val)
        else:
            out.append(val)
    return tuple(out)


def _eval_sql_str(node: ast.AST, env: SqlEnv) -> str | None:
    """Resolve an expression to a SQL string, joining balanced tuple items with `;`."""
    val = eval_sql_expr(node, env)
    if isinstance(val, str):
        return val
    if isinstance(val, LoopAlts):
        return None
    if isinstance(val, tuple):
        if any(strip_sql_non_top_level(item) is None for item in val):
            return None
        return "\n;\n".join(val)
    return None


def _map_sql_alts(
    parts: list[SqlVal | None], render: Callable[[tuple[str, ...]], str]
) -> SqlVal | None:
    """Apply `render` across `LoopAlts` options (up to 256), else return one str."""
    groups: list[tuple[str, ...]] = []
    cap = 1
    for part in parts:
        if part is None:
            return None
        if isinstance(part, LoopAlts):
            opts = tuple(dict.fromkeys(part))
            if not opts:
                return None
            cap *= len(opts)
            if cap > 256:
                return None
            groups.append(opts)
        elif isinstance(part, tuple):
            if any(strip_sql_non_top_level(item) is None for item in part):
                return None
            groups.append(("\n;\n".join(part),))
        else:
            groups.append((part,))
    try:
        if any(isinstance(part, LoopAlts) for part in parts):
            return LoopAlts(
                dict.fromkeys(render(choice) for choice in product(*groups))
            )
        return render(tuple(group[0] for group in groups))
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None


def _eval_percent_format(
    left_node: ast.AST, right_node: ast.AST, env: SqlEnv
) -> SqlVal | None:
    """Resolve `%` SQL formatting only when template and arguments are static."""
    template = eval_sql_expr(left_node, env)
    if isinstance(right_node, ast.Tuple):
        args = [eval_sql_expr(elt, env) for elt in right_node.elts]
        return _map_sql_alts([template, *args], lambda xs: xs[0] % xs[1:])
    if isinstance(right_node, ast.Dict):
        keys: list[str] = []
        vals: list[SqlVal | None] = []
        for k_node, v_node in zip(right_node.keys, right_node.values, strict=True):
            if k_node is None or (key := _eval_sql_str(k_node, env)) is None:
                return None
            keys.append(key)
            vals.append(eval_sql_expr(v_node, env))
        return _map_sql_alts(
            [template, *vals],
            lambda xs: xs[0] % dict(zip(keys, xs[1:], strict=True)),
        )
    rhs = eval_sql_expr(right_node, env)
    return _map_sql_alts([template, rhs], lambda xs: xs[0] % xs[1])


def add_sql_vals(left: SqlVal | None, right: SqlVal | None) -> SqlVal | None:
    """Concatenate SQL strings, `LoopAlts`, or plain tuples, else fail closed."""
    if isinstance(left, LoopAlts) or isinstance(right, LoopAlts):
        return _map_sql_alts([left, right], lambda xs: xs[0] + xs[1])
    if isinstance(left, str) and isinstance(right, str):
        return left + right
    if isinstance(left, tuple) and isinstance(right, tuple):
        return left + right
    return None


def eval_sql_expr(node: ast.AST, env: SqlEnv) -> SqlVal | None:
    """Statically resolve SQL expressions to strings/tuples, else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, ast.Subscript):
        return None
    if isinstance(node, ast.JoinedStr):
        return _map_sql_alts(
            [eval_sql_expr(part, env) for part in node.values], lambda xs: "".join(xs)
        )
    if isinstance(node, ast.FormattedValue):
        if node.conversion != -1 or node.format_spec is not None:
            return None
        return eval_sql_expr(node.value, env)
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Add):
            return add_sql_vals(
                eval_sql_expr(node.left, env), eval_sql_expr(node.right, env)
            )
        if isinstance(node.op, ast.Mod):
            return _eval_percent_format(node.left, node.right, env)
        return None
    if isinstance(node, (ast.List, ast.Set)):
        return None
    if isinstance(node, ast.Tuple):
        return flatten_sql_vals([eval_sql_expr(elt, env) for elt in node.elts])
    if isinstance(node, ast.Dict):
        return flatten_sql_vals(
            [None if key is None else eval_sql_expr(key, env) for key in node.keys]
        )
    if isinstance(node, ast.Call):
        return _eval_sql_call(node, env)
    return None


def _eval_strip_call(node: ast.Call, method: str, env: SqlEnv) -> str | None:
    """Evaluate `.strip`/`.lstrip`/`.rstrip` with resolved chars or return None."""
    if len(node.args) > 1 or node.keywords or not isinstance(node.func, ast.Attribute):
        return None
    base = _eval_sql_str(node.func.value, env)
    if base is None:
        return None
    if not node.args:
        return str(getattr(base, method)())
    chars = _eval_sql_str(node.args[0], env)
    return None if chars is None else str(getattr(base, method)(chars))


def _eval_sql_call(node: ast.Call, env: SqlEnv) -> SqlVal | None:
    """Resolve string operations, SQLAlchemy text helpers, and local SQL functions."""
    func = node.func
    if isinstance(func, ast.Attribute):
        if func.attr in {"strip", "lstrip", "rstrip"}:
            return _eval_strip_call(node, func.attr, env)
        if func.attr in {"bindparams", "execution_options", "columns", "params"}:
            return eval_sql_expr(func.value, env)
        if func.attr == "join" and len(node.args) == 1 and not node.keywords:
            sep = eval_sql_expr(func.value, env)
            seq = node.args[0]
            if not isinstance(seq, (ast.List, ast.Tuple)):
                return None
            return _map_sql_alts(
                [sep, *(eval_sql_expr(elt, env) for elt in seq.elts)],
                lambda xs: xs[0].join(xs[1:]),
            )
        if func.attr == "format":
            if any(isinstance(a, ast.Starred) for a in node.args) or any(
                k.arg is None for k in node.keywords
            ):
                return None
            base = eval_sql_expr(func.value, env)
            pos = [eval_sql_expr(a, env) for a in node.args]
            kw_keys = [k.arg for k in node.keywords if k.arg]
            kw_vals = [eval_sql_expr(k.value, env) for k in node.keywords if k.arg]
            return _map_sql_alts(
                [base, *pos, *kw_vals],
                lambda xs: xs[0].format(
                    *xs[1 : 1 + len(pos)],
                    **dict(zip(kw_keys, xs[1 + len(pos) :], strict=True)),
                ),
            )
        if func.attr == "text":
            return _eval_sql_str(node.args[0], env) if node.args else None
    if isinstance(func, ast.Name):
        if func.id == "text":
            return _eval_sql_str(node.args[0], env) if node.args else None
        if not node.args and not node.keywords:
            return env.get(func.id)
    return None
