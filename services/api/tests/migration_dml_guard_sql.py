"""SQL comment/literal stripper and top-level DML detector for the migration guard."""

from __future__ import annotations

import re

SqlVal = str | tuple[str, ...]

_TOP_LEVEL_DML = re.compile(
    r"^\s*(?:(?:INSERT|UPDATE|DELETE|MERGE|TRUNCATE|COPY|DO|CALL|CLUSTER"
    r"|VACUUM\s+FULL|REFRESH\s+MATERIALIZED)\b"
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
_DOLLAR_TAG = re.compile(r"\$[A-Za-z_0-9]*\$")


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
    while idx < length:
        if sql.startswith("--", idx):
            end = sql.find("\n", idx)
            idx = length if end == -1 else end
            continue
        if sql.startswith("/*", idx):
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
            out.append(" ")
            continue
        if sql[idx] in {"'", '"'}:
            quote = sql[idx]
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
            continue
        out.append(sql[idx])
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
