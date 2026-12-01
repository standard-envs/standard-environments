"""Zero image runtime-input normalization and conservative JS/TS comment stripping."""

from __future__ import annotations

import json

_ZERO_PACKAGE_RUNTIME_FIELDS = (
    "dependencies",
    "optionalDependencies",
    "peerDependencies",
    "peerDependenciesMeta",
    "bundleDependencies",
    "bundledDependencies",
    "overrides",
    "workspaces",
    "cpu",
    "os",
    "libc",
    "type",
    "imports",
)
_ZERO_LIFECYCLE_SCRIPTS = (
    "preinstall",
    "install",
    "postinstall",
    "prepublish",
    "preprepare",
    "prepare",
    "postprepare",
)
_ZERO_SOURCE_EXTENSIONS = (".ts", ".mts", ".cts", ".js", ".mjs", ".cjs")
_REGEX_PREFIX_KEYWORDS = frozenset(
    {
        "return",
        "throw",
        "case",
        "delete",
        "void",
        "typeof",
        "in",
        "instanceof",
        "else",
        "do",
        "export",
        "extends",
        "default",
        "debugger",
    }
)
_AMBIGUOUS_KEYWORDS = frozenset({"of", "await", "yield"})
_MULTI_CHAR_OPS = (
    ">>>=",
    "===",
    "!==",
    ">>>",
    "<<=",
    ">>=",
    "**=",
    "&&=",
    "||=",
    "??=",
    "...",
    "=>",
    "++",
    "--",
    "?.",
    "==",
    "!=",
    "<=",
    ">=",
    "&&",
    "||",
    "??",
    "**",
    "<<",
    ">>",
    "+=",
    "-=",
    "*=",
    "/=",
    "%=",
    "&=",
    "|=",
    "^=",
)
_REGEX_PUNCT_CHARS = frozenset("({[,;:?=~+-%&|^<>*/")


class _AmbiguousLex(Exception):
    """Raised when stripping cannot safely distinguish code, regex, or literals."""


def zero_package_runtime_manifest(raw: bytes) -> bytes:
    """Serialize Zero's runtime package fields and lifecycle scripts canonically."""
    try:
        manifest = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(manifest, dict):
        return raw
    scripts = manifest.get("scripts")
    if isinstance(scripts, dict) and any(
        name in scripts for name in _ZERO_LIFECYCLE_SCRIPTS
    ):
        # Lifecycle scripts can read `npm_package_*` env vars or full package.json.
        return raw
    # Preserve `imports` key order: Node resolves conditional targets in written order.
    parts: list[str] = []
    for field in _ZERO_PACKAGE_RUNTIME_FIELDS:
        if field in manifest:
            encoded = json.dumps(
                manifest[field],
                sort_keys=field != "imports",
                separators=(",", ":"),
            )
            parts.append(f"{json.dumps(field)}:{encoded}")
    return ("{" + ",".join(parts) + "}").encode()


def _can_precede_regex(prev: tuple[str, str] | None, *, saw_newline: bool) -> bool:
    """Return True for regex start, False for division, else raise for raw fallback."""
    if prev is None:
        return True
    kind, text = prev
    if kind in ("regex_punct", "bang"):
        return True
    if kind == "ident" and text in _REGEX_PREFIX_KEYWORDS:
        return True
    if kind in ("div_target", "ident"):
        if saw_newline:
            raise _AmbiguousLex()
        return False
    raise _AmbiguousLex()


def _scan_quoted(text: str, start: int, quote: str) -> int:
    """Return index past a quoted string, or raise if unterminated."""
    i, n = start + 1, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 >= n:
                raise _AmbiguousLex()
            if text[i + 1] == "\r" and i + 2 < n and text[i + 2] == "\n":
                i += 3
            else:
                i += 2
            continue
        if ch in ("\n", "\r"):
            raise _AmbiguousLex()
        if ch == quote:
            return i + 1
        i += 1
    raise _AmbiguousLex()


def _scan_regex(text: str, start: int) -> int:
    """Return index past `/pattern/flags`, respecting escapes and `[...]` classes."""
    i, n = start + 1, len(text)
    in_class = False
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 >= n or text[i + 1] in ("\n", "\r", "\u2028", "\u2029"):
                raise _AmbiguousLex()
            i += 2
            continue
        if ch in ("\n", "\r", "\u2028", "\u2029"):
            raise _AmbiguousLex()
        if ch == "[" and not in_class:
            in_class = True
        elif ch == "]" and in_class:
            in_class = False
        elif ch == "/" and not in_class:
            i += 1
            while i < n and text[i].isalpha():
                i += 1
            return i
        i += 1
    raise _AmbiguousLex()


def _scan_template_segment(text: str, start: int) -> tuple[int, bool]:
    """Scan a template literal chunk until `${` (returns True) or closing backtick."""
    i, n = start, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 >= n:
                raise _AmbiguousLex()
            i += 2
            continue
        if ch == "`":
            return i + 1, False
        if ch == "$" and i + 1 < n and text[i + 1] == "{":
            return i + 2, True
        i += 1
    raise _AmbiguousLex()


def strip_js_comments(raw: bytes) -> tuple[bytes, bool]:
    """Strip JS/TS comments; return `(raw, True)` on any lexer ambiguity."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw, True

    out: list[str] = []
    pending_space = False
    line_has_code = False
    saw_newline_since_prev = False
    prev: tuple[str, str] | None = None
    expr_braces: list[int] = []
    i, n = 0, len(text)

    def flush_token(token: str, next_prev: tuple[str, str]) -> None:
        """Emit one code token, restoring a collapsed space if needed."""
        nonlocal pending_space, line_has_code, prev, saw_newline_since_prev
        if pending_space and line_has_code:
            out.append(" ")
        pending_space = False
        line_has_code = True
        saw_newline_since_prev = False
        out.append(token)
        prev = next_prev

    def emit_newline() -> None:
        """Emit at most one newline per non-empty line, trimming trailing spaces."""
        nonlocal pending_space, line_has_code, saw_newline_since_prev
        pending_space = False
        saw_newline_since_prev = True
        if line_has_code:
            out.append("\n")
            line_has_code = False

    def resume_template(token_start: int, text_start: int, *, flush_space: bool) -> int:
        """Copy template text after an opening backtick or closing `${...}` brace."""
        nonlocal line_has_code, pending_space, prev, saw_newline_since_prev
        if flush_space and pending_space and line_has_code:
            out.append(" ")
        pending_space = False
        line_has_code = True
        saw_newline_since_prev = False
        end, opened_expr = _scan_template_segment(text, text_start)
        out.append(text[token_start:end])
        if opened_expr:
            expr_braces.append(1)
            prev = None
        else:
            prev = ("div_target", "`")
        return end

    try:
        while i < n:
            ch = text[i]
            if i == 0 and text.startswith("#!"):
                end = text.find("\n")
                end = n if end == -1 else end + 1
                out.append(text[:end])
                line_has_code = False
                i = end
                continue
            if ch in (" ", "\t"):
                pending_space = True
                i += 1
                continue
            if ch == "\r":
                if i + 1 < n and text[i + 1] == "\n":
                    i += 1
                    continue
                raise _AmbiguousLex()
            if ch in ("\u2028", "\u2029", "\ufeff", "\v", "\f") or not ch.isascii():
                raise _AmbiguousLex()
            if ch == "\n":
                emit_newline()
                i += 1
                continue
            if ch == "/":
                nxt = text[i + 1] if i + 1 < n else ""
                if nxt == "/":
                    terminators = [
                        pos
                        for sep in ("\n", "\r", "\u2028", "\u2029")
                        if (pos := text.find(sep, i + 2)) != -1
                    ]
                    if not terminators:
                        i = n
                        continue
                    end = min(terminators)
                    if text[end] in ("\u2028", "\u2029") or (
                        text[end] == "\r" and not text.startswith("\r\n", end)
                    ):
                        raise _AmbiguousLex()
                    i = end
                    continue
                if nxt == "*":
                    end = text.find("*/", i + 2)
                    if end == -1:
                        raise _AmbiguousLex()
                    comment = text[i + 2 : end]
                    if any(sep in comment for sep in ("\n", "\r", "\u2028", "\u2029")):
                        emit_newline()
                    else:
                        pending_space = True
                    i = end + 2
                    continue
                if _can_precede_regex(prev, saw_newline=saw_newline_since_prev):
                    end = _scan_regex(text, i)
                    flush_token(text[i:end], ("div_target", text[i:end]))
                    i = end
                    continue
                if nxt == "=":
                    flush_token("/=", ("regex_punct", "/="))
                    i += 2
                else:
                    flush_token("/", ("regex_punct", "/"))
                    i += 1
                continue
            if ch in ("'", '"'):
                end = _scan_quoted(text, i, ch)
                flush_token(text[i:end], ("div_target", ch))
                i = end
                continue
            if ch == "`":
                i = resume_template(i, i + 1, flush_space=True)
                continue
            if (
                ch == "#"
                and i + 1 < n
                and (text[i + 1].isalpha() or text[i + 1] in "$_")
            ):
                j = i + 2
                while j < n and (text[j].isalnum() or text[j] in "$_"):
                    j += 1
                flush_token(text[i:j], ("div_target", text[i:j]))
                i = j
                continue
            if ch.isdigit() or (ch == "." and i + 1 < n and text[i + 1].isdigit()):
                j = i + 1
                while j < n:
                    c = text[j]
                    if c.isalnum() or c in "_." or (c in "+-" and text[j - 1] in "eE"):
                        j += 1
                    else:
                        break
                flush_token(text[i:j], ("div_target", text[i:j]))
                i = j
                continue
            if ch.isalpha() or ch in "$_":
                j = i + 1
                while j < n and (text[j].isalnum() or text[j] in "$_"):
                    if not text[j].isascii():
                        raise _AmbiguousLex()
                    j += 1
                ident = text[i:j]
                is_member = prev is not None and prev[1] in (".", "?.")
                if is_member:
                    next_kind = "div_target"
                elif ident in _AMBIGUOUS_KEYWORDS:
                    next_kind = "ambiguous"
                else:
                    next_kind = "ident"
                flush_token(ident, (next_kind, ident))
                i = j
                continue
            if ch == "{":
                if expr_braces:
                    expr_braces[-1] += 1
                flush_token("{", ("regex_punct", "{"))
                i += 1
                continue
            if ch == "}":
                if expr_braces:
                    expr_braces[-1] -= 1
                    if expr_braces[-1] == 0:
                        expr_braces.pop()
                        i = resume_template(i, i + 1, flush_space=False)
                        continue
                flush_token("}", ("ambiguous", "}"))
                i += 1
                continue
            if ch == "]":
                flush_token("]", ("div_target", "]"))
                i += 1
                continue
            if ch == ")":
                flush_token(")", ("ambiguous", ")"))
                i += 1
                continue
            if ch == "\\":
                # Escaped identifiers (e.g. `\u{61}return`) can look like keywords.
                raise _AmbiguousLex()
            op = next((m for m in _MULTI_CHAR_OPS if text.startswith(m, i)), ch)
            if op in ("++", "--", ".", "?."):
                next_prev = ("ambiguous", op)
            elif op == "!":
                is_unary = (
                    prev is None
                    or prev[0] in ("regex_punct", "bang")
                    or (prev[0] == "ident" and prev[1] in _REGEX_PREFIX_KEYWORDS)
                )
                next_prev = ("bang", "!") if is_unary else ("ambiguous", "!")
            elif op[-1] in _REGEX_PUNCT_CHARS or op == "...":
                next_prev = ("regex_punct", op)
            else:
                next_prev = ("ambiguous", op)
            flush_token(op, next_prev)
            i += len(op)
    except _AmbiguousLex:
        return raw, True

    if expr_braces:
        return raw, True
    return "".join(out).encode("utf-8"), False


def normalize_zero_input(path: str, raw: bytes) -> bytes | None:
    """Return runtime bytes for Zero manifest/src files, or None to hash raw."""
    if path == "services/zero/package.json":
        return zero_package_runtime_manifest(raw)
    if path.startswith("services/zero/src/") and path.endswith(_ZERO_SOURCE_EXTENSIONS):
        return strip_js_comments(raw)[0]
    return None
