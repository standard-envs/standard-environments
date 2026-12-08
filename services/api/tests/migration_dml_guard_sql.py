"""SQL comment/literal stripper and top-level DML detector for the migration guard."""

from __future__ import annotations

import ast
import io
import re
import tokenize
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from functools import cache
from itertools import product
from weakref import WeakKeyDictionary

SqlVal = str | tuple[str, ...]
SqlEnv = dict[str, SqlVal]

SA_MOD_PREFIX = "sa_mod:"
SA_TEXT_PREFIX = "sa_text:"
SA_DISABLED_KEY = "meta:sa_disabled"
KEY_ALIAS_PREFIX = "keys:"
FRESH_PREFIX = "fresh:"
FRESH_SHADOW_PREFIX = "meta:fresh_shadow:"
ANY_ATTR_PREFIX = "anyattr:"
SINK_RET_PREFIX = "ret:"
SUB_PARAM_PREFIX = "sub_param:"
FN_FX_PREFIX = "fn_fx:"
ATTR_CLEAR_PREFIX = "meta:attr_clear:"
OBJ_ALIAS_PREFIX = "meta:alias:"

_BOUNDED_COMMENT = re.compile(r"^#\s*bounded:\s*\S", re.IGNORECASE)
ALWAYS_BOUNDED_METHODS = frozenset(
    {
        "bulk_insert",
        "executemany",
        "copy_expert",
        "copy_from",
        "copy_to",
        "executescript",
        "bulk_insert_mappings",
        "bulk_update_mappings",
    }
)
CHECKED_METHODS = ALWAYS_BOUNDED_METHODS | {
    "execute",
    "exec_driver_sql",
    "scalar",
    "scalars",
}


class LoopAlts(tuple[str, ...]):
    """Distinct alternatives for one loop target; string ops broadcast cleanly."""

    loop_id: int | None

    def __new__(cls, items: Iterable[str], loop_id: int | None = None) -> LoopAlts:
        """Construct a loop-tagged tuple of distinct SQL string alternatives."""
        obj = super().__new__(cls, items)
        obj.loop_id = loop_id
        return obj


class LoopRows(tuple[str, ...]):
    """Flattened SQL tuple preserving uniform row columns for `for` unpacking."""

    rows: tuple[tuple[str, ...], ...]

    def __new__(
        cls, items: Iterable[str], rows: tuple[tuple[str, ...], ...]
    ) -> LoopRows:
        """Construct a row-preserving SQL tuple for unpacked loop targets."""
        obj = super().__new__(cls, items)
        obj.rows = rows
        return obj


class DictKeys(tuple[str, ...]):
    """Flattened dict keys preserving hashable key-only semantics across `tuple(d)`."""


class ClauseSql(str):
    """SQL of a mutable `TextClause`, which any code holding the clause can change."""


class ClauseAlts(LoopAlts):
    """Loop alternatives of a mutable `TextClause` built from a loop target."""


SINK_ONLY_NAMES: ContextVar[frozenset[str]] = ContextVar(
    "SINK_ONLY_NAMES", default=frozenset()
)


def name_sql(env: SqlEnv, name: str) -> SqlVal | None:
    """Return `name`'s SQL, dropping a clause that non-sink code can reach."""
    val = env.get(name)
    if isinstance(val, (ClauseSql, ClauseAlts)) and name not in SINK_ONLY_NAMES.get():
        return None
    return val


_FN_CALL_PAT = (
    r"(?:"
    r"\."
    r"|\b(?!(?:IN|EXISTS|ANY|ALL|SOME|VALUES|CASE|WHEN|THEN|ELSE|END|AND|OR|NOT"
    r"|ON|USING|WHERE|HAVING|GROUP|ORDER|AS|DISTINCT|FROM|JOIN|LATERAL|UNION"
    r"|INTERSECT|EXCEPT|BETWEEN|ROW|ARRAY)\b)"
    r")"
    r"[^\W\d][\w$]*\s*\("
)
_SQL_BY_CLAUSE = re.compile(r"\b(?:GROUP|ORDER|PARTITION)\s+BY(?=\s*\()", re.IGNORECASE)
_TOP_LEVEL_DML = re.compile(
    r"^[(\s]*(?:(?:INSERT|UPDATE|DELETE|MERGE|TRUNCATE|COPY|DO|CALL|CLUSTER"
    r"|VACUUM\s+FULL|REFRESH\s+MATERIALIZED)\b"
    r"|VACUUM\s*\([^)]*\bFULL\b[^)]*\)"
    r"|CREATE\s+(?:MATERIALIZED\s+VIEW"
    r"|(?:(?:GLOBAL|LOCAL)\s+)?(?:TEMP(?:ORARY)?\s+|UNLOGGED\s+)?TABLE)\b"
    r".*\bAS\b\s*\(*\s*(?:SELECT|WITH|VALUES|TABLE)\b"
    r"|ALTER\s+TABLE\b.*\bUSING\b"
    rf"|SELECT\b.*(?:\bINTO\b|{_FN_CALL_PAT})"
    rf"|VALUES\b.*{_FN_CALL_PAT}"
    r"|EXPLAIN\b.*\bANALYZE\b"
    r"|PREPARE\b|EXECUTE\b"
    rf"|WITH\b.*\b(?:(?:INSERT|UPDATE|DELETE|MERGE)\b|SELECT\b.*(?:\bINTO\b|{_FN_CALL_PAT})))",
    re.IGNORECASE | re.DOTALL,
)
_DOLLAR_TAG = re.compile(r"\$(?:[^\W\d]\w*)?\$")
_SQL_SPECIAL = re.compile(r"--|/\*|['\"\r\n$]")
_BLOCK_COMMENT_EDGE = re.compile(r"/\*|\*/")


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
        q_pos = sql.find(quote, idx)
        if escape_backslash:
            b_pos = sql.find("\\", idx)
            if b_pos != -1 and (q_pos == -1 or b_pos < q_pos):
                if b_pos + 1 >= length:
                    return None
                idx = b_pos + 2
                continue
        if q_pos == -1:
            return None
        if q_pos + 1 < length and sql[q_pos + 1] == quote:
            idx = q_pos + 2
            continue
        return q_pos + 1
    return None


@cache
def strip_sql_non_top_level(sql: str) -> str | None:
    """Strip comments, quoted spans, and dollar quotes; return None if unclosed."""
    out: list[str] = []
    idx, length = 0, len(sql)
    cont_escape: bool | None = None
    saw_nl = False
    while idx < length:
        special = _SQL_SPECIAL.search(sql, idx)
        plain_end = length if special is None else special.start()
        if plain_end > idx:
            chunk = sql[idx:plain_end]
            out.append(chunk)
            if cont_escape is not None and not chunk.isspace():
                cont_escape, saw_nl = None, False
            idx = plain_end
            if idx >= length:
                break
        tok = sql[idx]
        if tok == "-":
            lf, cr = sql.find("\n", idx), sql.find("\r", idx)
            ends = [pos for pos in (lf, cr) if pos != -1]
            idx = min(ends) if ends else length
            continue
        if tok == "/":
            start, depth, idx = idx, 1, idx + 2
            while depth > 0:
                edge = _BLOCK_COMMENT_EDGE.search(sql, idx)
                if edge is None:
                    return None
                idx = edge.end()
                depth += 1 if edge.group(0) == "/*" else -1
            if "\n" in sql[start:idx] or "\r" in sql[start:idx]:
                saw_nl = True
            out.append(" ")
            continue
        if tok in {"\n", "\r"}:
            saw_nl = True
            out.append(tok)
            idx += 1
            continue
        if tok in {"'", '"'}:
            quote = tok
            # PG keeps E'...' escape mode across newline-only continuations
            # (4.1.2.1; scan.l <xqs>), while escaped '\\' closes '.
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
            tok == "$"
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
        out.append(tok)
        cont_escape, saw_nl = None, False
        idx += 1
    return "".join(out)


@cache
def has_top_level_dml(sql: str) -> bool:
    """Return True when SQL runs top-level DML, calls, EXPLAIN ANALYZE, or unclosed."""
    cleaned = strip_sql_non_top_level(sql)
    if cleaned is None:
        return True
    if "by" in cleaned.lower():
        cleaned = _SQL_BY_CLAUSE.sub("GROUP", cleaned)
    return any(_TOP_LEVEL_DML.match(stmt) for stmt in cleaned.split(";"))


def has_val_top_level_dml(val: SqlVal) -> bool:
    """Return True if a resolved SQL string or any tuple element runs top-level DML."""
    return (
        any(has_top_level_dml(item) for item in val)
        if isinstance(val, tuple)
        else has_top_level_dml(val)
    )


def flatten_sql_vals(vals: list[SqlVal | None]) -> tuple[str, ...] | None:
    """Flatten resolved SQL strings/tuples or fail closed with None."""
    out: list[str] = []
    for val in vals:
        if val is None:
            return None
        out.extend(val) if isinstance(val, tuple) else out.append(val)
    return tuple(out)


def _eval_sql_str(
    node: ast.AST, env: SqlEnv, sa_refs: frozenset[str] = frozenset()
) -> str | None:
    """Resolve an expression to a SQL string, joining balanced tuple items with `;`."""
    val = eval_sql_expr(node, env, sa_refs)
    if isinstance(val, str):
        return val
    if isinstance(val, LoopAlts) or not isinstance(val, tuple):
        return None
    if any(strip_sql_non_top_level(item) is None for item in val):
        return None
    return "\n;\n".join(val)


def _map_sql_alts(
    parts: list[SqlVal | None], render: Callable[[tuple[str, ...]], str]
) -> SqlVal | None:
    """Apply `render` across `LoopAlts` options, zipping aligned same-loop bindings."""
    if any(part is None for part in parts):
        return None
    has_alts = any(isinstance(part, LoopAlts) for part in parts)
    if not has_alts:
        plain = tuple(
            "\n;\n".join(part) if isinstance(part, tuple) else str(part)
            for part in parts
        )
        for part in parts:
            if isinstance(part, tuple) and any(
                strip_sql_non_top_level(item) is None for item in part
            ):
                return None
        try:
            return render(plain)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            return None

    # Group LoopAlts sharing one non-None loop_id so unpacked rows stay aligned.
    axes: list[list[tuple[str, ...]]] = []
    part_slots: list[tuple[int, int]] = []
    loop_axes: dict[int, tuple[int, list[int]]] = {}
    seen_loop_ids: set[int | None] = set()
    for part in parts:
        if isinstance(part, LoopAlts):
            if not part:
                return None
            seen_loop_ids.add(part.loop_id)
            lid = part.loop_id
            if lid is not None and lid in loop_axes:
                ax_idx, member_indices = loop_axes[lid]
                if len(part) == len(axes[ax_idx]):
                    col_idx = len(axes[ax_idx][0])
                    axes[ax_idx] = [
                        (*row, val) for row, val in zip(axes[ax_idx], part, strict=True)
                    ]
                    member_indices.append(len(part_slots))
                    part_slots.append((ax_idx, col_idx))
                    continue
            ax_idx = len(axes)
            axes.append([(val,) for val in part])
            if lid is not None and lid not in loop_axes:
                loop_axes[lid] = (ax_idx, [len(part_slots)])
            part_slots.append((ax_idx, 0))
        elif isinstance(part, tuple):
            if any(strip_sql_non_top_level(item) is None for item in part):
                return None
            ax_idx = len(axes)
            axes.append([("\n;\n".join(part),)])
            part_slots.append((ax_idx, 0))
        else:
            ax_idx = len(axes)
            axes.append([(str(part),)])
            part_slots.append((ax_idx, 0))

    aligned_lid = (
        only_lid
        if len(seen_loop_ids) == 1
        and (only_lid := next(iter(seen_loop_ids))) is not None
        and len(loop_axes) == 1
        and all(
            not isinstance(p, LoopAlts)
            or (p.loop_id == only_lid and len(p) == len(axes[loop_axes[only_lid][0]]))
            for p in parts
        )
        else None
    )
    # Deduplicate axes only when losing row alignment (distinct/merged loops).
    unique_axes = (
        axes
        if aligned_lid is not None
        else [list(dict.fromkeys(axis)) for axis in axes]
    )
    out: list[str] = []
    try:
        for choice in product(*unique_axes):
            args = tuple(choice[ax_idx][col_idx] for ax_idx, col_idx in part_slots)
            out.append(render(args))
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None
    return LoopAlts(out if aligned_lid is not None else dict.fromkeys(out), aligned_lid)


def _eval_percent_format(
    left_node: ast.AST,
    right_node: ast.AST,
    env: SqlEnv,
    sa_refs: frozenset[str] = frozenset(),
) -> SqlVal | None:
    """Resolve `%` SQL formatting only when template and arguments are static."""
    template = eval_sql_expr(left_node, env, sa_refs)
    if isinstance(right_node, ast.Tuple):
        args = [eval_sql_expr(elt, env, sa_refs) for elt in right_node.elts]
        return _map_sql_alts([template, *args], lambda xs: xs[0] % xs[1:])
    if isinstance(right_node, ast.Dict):
        keys: list[str] = []
        vals: list[SqlVal | None] = []
        for k_node, v_node in zip(right_node.keys, right_node.values, strict=True):
            if k_node is None or (key := _eval_sql_str(k_node, env, sa_refs)) is None:
                return None
            keys.append(key)
            vals.append(eval_sql_expr(v_node, env, sa_refs))
        return _map_sql_alts(
            [template, *vals],
            lambda xs: xs[0] % dict(zip(keys, xs[1:], strict=True)),
        )
    rhs = eval_sql_expr(right_node, env, sa_refs)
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


_CALL_OVERRIDES: ContextVar[Mapping[int, SqlVal | None] | None] = ContextVar(
    "_CALL_OVERRIDES", default=None
)


def eval_sql_expr(
    node: ast.AST,
    env: SqlEnv,
    sa_refs: frozenset[str] = frozenset(),
    call_overrides: Mapping[int, SqlVal | None] | None = None,
    sa_text_ok: bool | None = None,
) -> SqlVal | None:
    """Statically resolve SQL expressions to strings/tuples, else None."""
    if call_overrides is not None:
        tok = _CALL_OVERRIDES.set(call_overrides)
        try:
            return eval_sql_expr(node, env, sa_refs, sa_text_ok=sa_text_ok)
        finally:
            _CALL_OVERRIDES.reset(tok)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return name_sql(env, node.id)
    if isinstance(node, ast.JoinedStr):
        return _map_sql_alts(
            [eval_sql_expr(part, env, sa_refs) for part in node.values],
            lambda xs: "".join(xs),
        )
    if isinstance(node, ast.FormattedValue):
        if node.conversion != -1 or node.format_spec is not None:
            return None
        return eval_sql_expr(node.value, env, sa_refs)
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Add):
            return add_sql_vals(
                eval_sql_expr(node.left, env, sa_refs),
                eval_sql_expr(node.right, env, sa_refs),
            )
        if isinstance(node.op, ast.Mod):
            return _eval_percent_format(node.left, node.right, env, sa_refs)
        return None
    if isinstance(node, (ast.Tuple, ast.List)):
        if any(isinstance(elt, (ast.List, ast.Dict, ast.Set)) for elt in node.elts):
            return None
        elt_vals = [eval_sql_expr(elt, env, sa_refs) for elt in node.elts]
        if any(isinstance(v, (ClauseSql, ClauseAlts)) for v in elt_vals):
            return None
        flat = flatten_sql_vals(elt_vals)
        if (
            flat is not None
            and elt_vals
            and all(
                isinstance(v, tuple) and not isinstance(v, LoopAlts) for v in elt_vals
            )
        ):
            rows = tuple(v for v in elt_vals if isinstance(v, tuple))
            return LoopRows(flat, rows) if len({len(r) for r in rows}) == 1 else flat
        return flat
    if isinstance(node, ast.Dict):
        key_vals = [
            None if key is None else eval_sql_expr(key, env, sa_refs)
            for key in node.keys
        ]
        if any(isinstance(v, (ClauseSql, ClauseAlts)) for v in key_vals):
            return None
        keys_flat = flatten_sql_vals(key_vals)
        return DictKeys(keys_flat) if keys_flat is not None else None
    if isinstance(node, ast.Call):
        overrides = _CALL_OVERRIDES.get()
        if overrides is not None and id(node) in overrides:
            return overrides[id(node)]
        return eval_sql_call(node, env, sa_refs, sa_text_ok)
    return None


def _eval_strip_call(
    node: ast.Call, method: str, env: SqlEnv, sa_refs: frozenset[str]
) -> SqlVal | None:
    """Evaluate `.strip`/`.lstrip`/`.rstrip`, keeping `LoopAlts` correlated."""
    if len(node.args) > 1 or node.keywords or not isinstance(node.func, ast.Attribute):
        return None
    base = _eval_text_arg(node.func.value, env, sa_refs)
    if not node.args:
        if isinstance(base, LoopAlts):
            return _map_sql_alts([base], lambda vals: str(getattr(vals[0], method)()))
        return None if base is None else str(getattr(base, method)())
    chars = _eval_text_arg(node.args[0], env, sa_refs)
    if base is None or chars is None:
        return None
    if isinstance(base, LoopAlts) or isinstance(chars, LoopAlts):
        return _map_sql_alts(
            [base, chars], lambda vals: str(getattr(vals[0], method)(vals[1]))
        )
    return str(getattr(base, method)(chars))


def _eval_text_arg(
    node: ast.AST, env: SqlEnv, sa_refs: frozenset[str] = frozenset()
) -> SqlVal | None:
    """Resolve `sa.text(arg)`, keeping `LoopAlts` options intact across loop bodies."""
    val = eval_sql_expr(node, env, sa_refs)
    if isinstance(val, (str, LoopAlts)):
        return val
    return _eval_sql_str(node, env, sa_refs)


def is_sa_text_call(func: ast.AST, sa_refs: frozenset[str]) -> bool:
    """True when `func` resolves to `text()` or `sa[.sql[.expression]].text()`."""
    if isinstance(func, ast.Name):
        return f"{SA_TEXT_PREFIX}{func.id}" in sa_refs
    if isinstance(func, ast.Attribute) and func.attr == "text":
        attrs: list[str] = []
        cur = func.value
        while isinstance(cur, ast.Attribute):
            attrs.append(cur.attr)
            cur = cur.value
        attrs.reverse()
        return (
            isinstance(cur, ast.Name)
            and f"{SA_MOD_PREFIX}{cur.id}" in sa_refs
            and tuple(attrs) in {(), ("sql",), ("expression",), ("sql", "expression")}
        )
    return False


def eval_sql_call(
    node: ast.Call,
    env: SqlEnv,
    sa_refs: frozenset[str] = frozenset(),
    sa_text_ok: bool | None = None,
) -> SqlVal | None:
    """Resolve string operations, SQLAlchemy text helpers, and local SQL functions."""
    func = node.func
    if is_sa_text_call(func, sa_refs) if sa_text_ok is None else sa_text_ok:
        arg = (
            node.args[0]
            if node.args
            else next((kw.value for kw in node.keywords if kw.arg == "text"), None)
        )
        val = None if arg is None else _eval_text_arg(arg, env, sa_refs)
        if isinstance(val, LoopAlts):
            return ClauseAlts(val, val.loop_id)
        return ClauseSql(val) if isinstance(val, str) else val
    if isinstance(func, ast.Attribute):
        if func.attr in {"strip", "lstrip", "rstrip"}:
            return _eval_strip_call(node, func.attr, env, sa_refs)
        if func.attr in {"bindparams", "execution_options", "columns", "params"}:
            return eval_sql_expr(func.value, env, sa_refs)
        if func.attr == "join" and len(node.args) == 1 and not node.keywords:
            sep = eval_sql_expr(func.value, env, sa_refs)
            seq = node.args[0]
            if not isinstance(seq, (ast.List, ast.Tuple)):
                return None
            return _map_sql_alts(
                [sep, *(eval_sql_expr(elt, env, sa_refs) for elt in seq.elts)],
                lambda xs: xs[0].join(xs[1:]),
            )
        if func.attr == "format":
            if any(isinstance(a, ast.Starred) for a in node.args) or any(
                k.arg is None for k in node.keywords
            ):
                return None
            base = eval_sql_expr(func.value, env, sa_refs)
            pos = [eval_sql_expr(a, env, sa_refs) for a in node.args]
            kw_keys = [k.arg for k in node.keywords if k.arg]
            kw_vals = [
                eval_sql_expr(k.value, env, sa_refs) for k in node.keywords if k.arg
            ]
            return _map_sql_alts(
                [base, *pos, *kw_vals],
                lambda xs: xs[0].format(
                    *xs[1 : 1 + len(pos)],
                    **dict(zip(kw_keys, xs[1 + len(pos) :], strict=True)),
                ),
            )
    if (
        isinstance(func, ast.Name)
        and not node.args
        and not node.keywords
        and f"{SA_TEXT_PREFIX}{func.id}" not in sa_refs
    ):
        return env.get(func.id)
    return None


def bounded_comment_lines(source: str) -> set[int]:
    """Return 1-based line numbers carrying a `# bounded: <why>` Python comment."""
    bounded: set[int] = set()
    if "bounded:" not in source.lower():
        return bounded
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for tok_type, tok_str, start, _, _ in tokens:
            if tok_type == tokenize.COMMENT and _BOUNDED_COMMENT.match(tok_str):
                bounded.add(start[0])
    except tokenize.TokenError:
        return bounded
    return bounded


def _above_bounded_line(
    stmt_line: int, comment_lines: set[int], lines: list[str]
) -> bool:
    """True when the `#` block above `stmt_line` carries `# bounded:`."""
    cursor = stmt_line - 1
    while cursor >= 1 and lines[cursor - 1].lstrip().startswith("#"):
        if cursor in comment_lines:
            return True
        cursor -= 1
    return False


def call_has_bounded_marker(
    call: ast.Call,
    stmt_line: int,
    stmt_calls_count: int,
    line_counts: dict[int, int],
    comment_lines: set[int],
    source_lines: list[str],
) -> bool:
    """True when a single DB call unambiguously owns an inline or preceding marker."""
    end_line = call.end_lineno or call.lineno
    if any(
        line in comment_lines and line_counts[line] == 1
        for line in range(call.lineno, end_line + 1)
    ):
        return True
    return (
        stmt_calls_count == 1
        and line_counts[call.lineno] == 1
        and _above_bounded_line(stmt_line, comment_lines, source_lines)
    )


_EXIT_SKIP_LEAVES = (
    ast.Name,
    ast.Constant,
    ast.expr_context,
    ast.operator,
    ast.unaryop,
    ast.cmpop,
    ast.boolop,
)


def helper_direct_nodes(
    fn: ast.FunctionDef | ast.AsyncFunctionDef, *, include_yields: bool = False
) -> list[ast.Return | ast.Yield | ast.YieldFrom]:
    """Return direct `Return` (and `Yield`/`YieldFrom`) nodes owned by `fn`."""
    found: list[ast.Return | ast.Yield | ast.YieldFrom] = []
    stack: list[ast.AST] = list(fn.body)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(cur, ast.Return) or (
            include_yields and isinstance(cur, (ast.Yield, ast.YieldFrom))
        ):
            found.append(cur)
        if not include_yields:
            for block in child_stmt_blocks(cur):
                stack.extend(block)
            continue
        for field in cur._fields:
            val = getattr(cur, field)
            for item in val if isinstance(val, list) else (val,):
                if isinstance(item, ast.AST) and not isinstance(
                    item, _EXIT_SKIP_LEAVES
                ):
                    stack.append(item)
    return found


def execute_sql_arg(call: ast.Call) -> ast.AST | None:
    """Return statement argument of execute/exec_driver_sql/scalar calls."""
    if isinstance(call.func, ast.Call):
        fn = call.func.func
        if (
            (isinstance(fn, ast.Name) and fn.id == "methodcaller")
            or (isinstance(fn, ast.Attribute) and fn.attr == "methodcaller")
        ) and len(call.func.args) >= 2:
            return call.func.args[1]
    if call.args:
        return call.args[0]
    return next((kw.value for kw in call.keywords if kw.arg == "statement"), None)


def drop_names(env: SqlEnv, names: Iterable[str]) -> None:
    """Drop stale SQL bindings for every name in `names`."""
    for name in names:
        env.pop(name, None)


def bind_target_names(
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
            bind_target_names(elt, col_vals, env, loop_id)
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
            bind_target_names(elt, loop_sql, env, None)


def subscript_root_name(node: ast.AST) -> str | None:
    """Return base variable name for nested `obj[k]` subscript targets."""
    cur = node
    while isinstance(cur, ast.Subscript):
        cur = cur.value
    return cur.id if isinstance(cur, ast.Name) else None


def target_names(target: ast.AST) -> set[str]:
    """Return variable names written directly or via subscript by `target`."""
    names: set[str] = set()
    stack = [target]
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.Name):
            names.add(cur.id)
        elif isinstance(cur, ast.Subscript) and (root := subscript_root_name(cur)):
            names.add(root)
        elif isinstance(cur, ast.Starred):
            stack.append(cur.value)
        elif isinstance(cur, (ast.Tuple, ast.List)):
            stack.extend(cur.elts)
    return names


def attr_root_name(node: ast.Attribute) -> str | None:
    """Return root `Name.id` of an attribute/subscript path, else None."""
    cur: ast.AST = node
    while isinstance(cur, (ast.Attribute, ast.Subscript)):
        cur = cur.value
    return cur.id if isinstance(cur, ast.Name) else None


def imported_local_names(stmt: ast.Import | ast.ImportFrom) -> list[str]:
    """Return local names bound by an `import` or `from ... import ...` statement."""
    if isinstance(stmt, ast.Import):
        return [alias.asname or alias.name.split(".")[0] for alias in stmt.names]
    if any(alias.name == "*" for alias in stmt.names):
        return [*CHECKED_METHODS] if (stmt.module or "") == "alembic.op" else []
    return [alias.asname or alias.name for alias in stmt.names]


def arg_names(args: ast.arguments) -> set[str]:
    """Return every parameter name declared on a function signature."""
    extra = {s.arg for s in (args.vararg, args.kwarg) if s is not None}
    return extra | {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}


def param_default_pairs(args: ast.arguments) -> Iterator[tuple[str, ast.AST]]:
    """Yield `(param_name, default_expr)` pairs declared on `args`."""
    pos = [*args.posonlyargs, *args.args]
    if args.defaults:
        for arg, default in zip(pos[-len(args.defaults) :], args.defaults, strict=True):
            yield arg.arg, default
    for arg, kw_default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        if kw_default is not None:
            yield arg.arg, kw_default


def pattern_bound_names(pattern: ast.pattern) -> set[str]:
    """Return variable names bound by a structural `match` pattern."""
    names: set[str] = set()
    for node in ast.walk(pattern):
        if isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            names.add(node.rest)
    return names


def child_stmt_blocks(stmt: ast.AST) -> Iterator[list[ast.stmt]]:
    """Yield every nested statement list owned by any compound statement."""
    for field in stmt._fields:
        field_val = getattr(stmt, field)
        if isinstance(field_val, list):
            if field_val and all(isinstance(item, ast.stmt) for item in field_val):
                yield field_val
            for item in field_val:
                if isinstance(item, ast.AST) and not isinstance(item, ast.stmt):
                    for nfield in item._fields:
                        nested = getattr(item, nfield)
                        if (
                            isinstance(nested, list)
                            and nested
                            and all(isinstance(x, ast.stmt) for x in nested)
                        ):
                            yield nested


def iter_def_scopes(
    stmts: Sequence[ast.stmt], *, include_classes: bool = False
) -> Iterator[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef]:
    """Yield function (and optionally class) definitions by walking statement blocks."""
    stack: list[ast.stmt] = list(reversed(stmts))
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield cur
            stack.extend(reversed(cur.body))
        elif isinstance(cur, ast.ClassDef):
            if include_classes:
                yield cur
            stack.extend(reversed(cur.body))
        else:
            for block in reversed(list(child_stmt_blocks(cur))):
                stack.extend(reversed(block))


_DECL_CACHE: WeakKeyDictionary[ast.AST, tuple[frozenset[str], frozenset[str]]] = (
    WeakKeyDictionary()
)


def decl_names(
    tree: ast.AST, *kinds: type[ast.Global | ast.Nonlocal], enabled: bool = True
) -> set[str]:
    """Return variable names declared via `global` / `nonlocal` inside `tree`."""
    if not enabled:
        return set()
    cached = _DECL_CACHE.get(tree)
    if cached is None:
        g_names: set[str] = set()
        n_names: set[str] = set()
        stack: list[ast.AST] = (
            list(tree.body)
            if isinstance(
                tree, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            )
            else [tree]
        )
        while stack:
            node = stack.pop()
            if isinstance(node, ast.Global):
                g_names.update(node.names)
            elif isinstance(node, ast.Nonlocal):
                n_names.update(node.names)
            elif isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                stack.extend(node.body)
            elif isinstance(node, ast.stmt):
                for block in child_stmt_blocks(node):
                    stack.extend(block)
        cached = (frozenset(g_names), frozenset(n_names))
        _DECL_CACHE[tree] = cached
    return (set(cached[0]) if ast.Global in kinds else set()) | (
        cached[1] if ast.Nonlocal in kinds else set()
    )


def is_plain_seq_pair(lhs: ast.AST | None, rhs: ast.AST | None) -> bool:
    """True when `lhs` and `rhs` are equal-length non-starred tuple/list nodes."""
    return (
        isinstance(lhs, (ast.Tuple, ast.List))
        and isinstance(rhs, (ast.Tuple, ast.List))
        and len(lhs.elts) == len(rhs.elts)
        and not any(isinstance(e, ast.Starred) for e in (*lhs.elts, *rhs.elts))
    )


def combine_sink_methods(first: str | None, second: str | None) -> str | None:
    """Preserve strongest DB sink marker requirement across alternatives."""
    if first is None:
        return second
    if second is None:
        return first
    if first in ALWAYS_BOUNDED_METHODS or second in ALWAYS_BOUNDED_METHODS:
        return "bulk_insert"
    return first if first == second else "execute"


def norm_attr_expr(node: ast.AST) -> str:
    """Normalize subscript slices to `[*]` along an attribute receiver chain."""
    if isinstance(node, ast.Attribute):
        return f"{norm_attr_expr(node.value)}.{node.attr}"
    if isinstance(node, ast.Subscript):
        return f"{norm_attr_expr(node.value)}[*]"
    return ast.unparse(node)


def _has_dynamic_subscript(node: ast.AST) -> bool:
    """True when an attribute receiver chain indexes with a non-constant slice."""
    cur: ast.AST = node
    while isinstance(cur, (ast.Attribute, ast.Subscript)):
        if isinstance(cur, ast.Subscript) and not isinstance(cur.slice, ast.Constant):
            return True
        cur = cur.value
    return False


def attr_alias_key(node: ast.Attribute) -> str:
    """Return receiver alias key (path, `attr*:...`, or `attr:.<attr>` fallback)."""
    if attr_root_name(node) is None:
        return f"attr:.{node.attr}"
    if _has_dynamic_subscript(node):
        return f"attr*:{norm_attr_expr(node)}"
    return f"attr:{ast.unparse(node)}"


def attr_key_root(key: str) -> str | None:
    """Return base receiver variable name from an `attr:` or `attr*:` key."""
    body = key.split(":", 1)[1]
    if body.startswith("."):
        return None
    return body.split("[", 1)[0].split(".", 1)[0]


def obj_dict_target(node: ast.AST) -> ast.expr | None:
    """Return `<obj>` when `node` is `<obj>.__dict__` or `vars(<obj>)`."""
    if isinstance(node, ast.Attribute) and node.attr == "__dict__":
        return node.value
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "vars"
        and node.args
    ):
        return node.args[0]
    return None


def clear_sa_aliases(
    aliases: dict[str, str], names: Iterable[str] | None = None
) -> None:
    """Drop SQLAlchemy `sa_mod:`/`sa_text:` provenance for `names` or all keys."""
    if names is None:
        for k in [k for k in aliases if k.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX))]:
            aliases.pop(k, None)
        return
    for name in names:
        aliases.pop(f"{SA_MOD_PREFIX}{name}", None)
        aliases.pop(f"{SA_TEXT_PREFIX}{name}", None)


def attr_prefixes(target_prefix: str) -> tuple[str, ...]:
    """Return all exact/wildcard attribute key prefixes rooted at `target_prefix`."""
    p = target_prefix
    return (f"attr:{p}.", f"attr:{p}[", f"attr*:{p}.", f"attr*:{p}[")


def clear_attr_prefix(aliases: dict[str, str], target_prefix: str) -> None:
    """Drop attribute bindings anchored on `target_prefix` (name or subscript)."""
    p = target_prefix
    prefixes = (
        *attr_prefixes(p),
        *(f"{ATTR_CLEAR_PREFIX}{prefix}" for prefix in attr_prefixes(p)),
    )
    for key in [k for k in aliases if k.startswith(prefixes)]:
        aliases.pop(key, None)


def clear_attr_and_sa(aliases: dict[str, str], name: str) -> None:
    """Drop attribute and SQLAlchemy text bindings anchored on receiver `name`."""
    clear_sa_aliases(aliases, (name,))
    clear_attr_prefix(aliases, name)


def clear_alias_name(aliases: dict[str, str], name: str) -> None:
    """Drop value, dict-key, fresh, return, attribute, and SA bindings for `name`."""
    aliases.pop(name, None)
    aliases.pop(f"{KEY_ALIAS_PREFIX}{name}", None)
    aliases.pop(f"{FRESH_PREFIX}{name}", None)
    aliases.pop(f"{SINK_RET_PREFIX}{name}", None)
    fn_pfx = f"{FN_FX_PREFIX}{name}:"
    for key in [k for k in aliases if k.startswith(fn_pfx)]:
        aliases.pop(key, None)
    clear_attr_and_sa(aliases, name)


def merge_aliases(dst: dict[str, str], src: dict[str, str]) -> None:
    """Keep all possible DB sink aliases across control-flow merges."""
    for name, method in src.items():
        if name.startswith((SA_MOD_PREFIX, SA_TEXT_PREFIX, FRESH_PREFIX, "meta:")):
            continue
        if name not in dst:
            dst[name] = method
        elif (merged := combine_sink_methods(dst[name], method)) is not None:
            dst[name] = merged


def set_name_alias(
    aliases: dict[str, str], key: str, method: str | None, clear: bool
) -> None:
    """Assign `aliases[key]` or clear it when `clear` is True."""
    if method is not None:
        aliases[key] = method
    elif clear:
        aliases.pop(key, None)
