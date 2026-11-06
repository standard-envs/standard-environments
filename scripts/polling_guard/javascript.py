"""Bounded JS/TS/Astro helpers; nested/default params and unrecognized operators
or regex keywords, typed arrows and generic/implements classes need manual review."""

from __future__ import annotations

import re
from typing import NamedTuple

from scripts.polling_guard.common import CONFIG_NAMES, closing

# TS field modifiers, generator assignments, return annotations, nested JSX and
# regex across newlines also need manual review; see the live-events note.

JAVASCRIPT_PARAMETERS = r"\((?:[^(){};]|\([^(){};]*\)|\{(?:[^{};]|\{[^{};]*\})*\})*\)"


JAVASCRIPT_MASK_PATTERN = (
    r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\\n])*'|"
    r'"(?:\\.|[^"\\\n])*"|'
    r"(?:(?<=[=(:,\[!&|?{};*%^~])|(?<!\+\+)(?<=\+)|(?<!\-\-)(?<=-)"
    r"|(?<=\breturn)|(?<=\btypeof)|(?<==>))[ \t]*/(?![/*>])"
    r"(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\[\n])+/[a-z]*"
)


class JavaScriptOwner(NamedTuple):
    """Describe an owner span and its direct recursive names."""

    start: int
    end: int
    symbol: str
    names: tuple[str, ...]


def mask_template_text(source: str) -> str:
    """Mask template text while retaining executable interpolation expressions."""
    masked = list(source)
    token = re.compile(JAVASCRIPT_MASK_PATTERN + r"|`")

    def blank(start: int, end: int) -> None:
        """Preserve offsets and newlines while hiding literal characters."""
        for offset in range(start, end):
            if source[offset] != "\n":
                masked[offset] = " "

    def expression(offset: int) -> int:
        """Keep code until the matching interpolation brace."""
        depth = 1
        while offset < len(source):
            match = token.match(source, offset)
            if match:
                offset = template(offset) if match[0] == "`" else match.end()
            elif source[offset] == "{":
                depth += 1
                offset += 1
            elif source[offset] == "}":
                depth -= 1
                if depth == 0:
                    blank(offset, offset + 1)
                    return offset + 1
                offset += 1
            else:
                offset += 1
        return offset

    def template(offset: int) -> int:
        """Hide literal spans and recursively keep nested expressions."""
        blank(offset, offset + 1)
        offset += 1
        while offset < len(source):
            if source[offset] == "\\":
                end = min(offset + 2, len(source))
                blank(offset, end)
                offset = end
            elif source[offset] == "`":
                blank(offset, offset + 1)
                return offset + 1
            elif source.startswith("${", offset):
                blank(offset, offset + 2)
                offset = expression(offset + 2)
            else:
                blank(offset, offset + 1)
                offset += 1
        return offset

    offset = 0
    while match := token.search(source, offset):
        offset = template(match.start()) if match[0] == "`" else match.end()
    return "".join(masked)


def mask_javascript(source: str, *, strings: bool = True) -> str:
    """Mask comments and string bodies while preserving offsets and newlines."""
    # Preserve the public strings=False mode even though repository callers omit it.
    pattern = JAVASCRIPT_MASK_PATTERN + r"|`(?:\\.|[^`\\])*`"

    def masked(match: re.Match[str]) -> str:
        """Keep actual quoted setting keys while masking example string values."""
        text = match[0]
        if not text.lstrip().startswith("/"):
            if not strings:
                return text
            if (
                text[0] in {"'", '"'}
                and text[1:-1] in {"refetchInterval", *CONFIG_NAMES}
                and source[match.end() :].lstrip().startswith(":")
            ):
                return " " + text[1:-1] + " "
        return re.sub(r"[^\n]", " ", text)

    code = mask_jsx_text(source) if strings else source
    code = mask_template_text(code) if strings else code
    return re.sub(pattern, masked, code)


def mask_jsx_text(source: str) -> str:
    """Hide text in paired JSX elements while preserving brace expressions."""
    chars = list(source)
    view = mask_template_text(source)
    literals = [
        (match.start(), match.end())
        for match in re.finditer(JAVASCRIPT_MASK_PATTERN, view)
    ]
    token = re.compile(JAVASCRIPT_MASK_PATTERN + r"|`(?:\\.|[^`\\])*`")
    for match in re.finditer(r"<([A-Za-z][\w.-]*)\b|<>", view):
        if any(start <= match.start() < end for start, end in literals):
            continue
        offset = match.end()
        if match[1]:
            depth = 0
            while offset < len(view):
                literal = token.match(view, offset)
                if literal:
                    offset = literal.end()
                    continue
                if view[offset] == "{":
                    depth += 1
                elif view[offset] == "}" and depth:
                    depth -= 1
                elif view[offset] == ">" and not depth:
                    offset += 1
                    break
                offset += 1
            else:
                continue
            if view[match.end() : offset - 1].rstrip().endswith("/"):
                continue
        closing_tag = rf"</{re.escape(match[1])}\s*>" if match[1] else r"</>"
        end = re.search(closing_tag, view[offset:])
        if end is None:
            continue
        depth = 0
        limit = offset + end.start()
        while offset < limit:
            literal = token.match(source, offset) if depth else None
            if literal:
                offset = literal.end()
                continue
            char = source[offset]
            if char == "{":
                depth += 1
            elif char == "}" and depth:
                depth -= 1
            elif not depth and char != "\n":
                chars[offset] = " "
            offset += 1
    return "".join(chars)


def mask_types(source: str, code: str) -> str:
    """Mask simple TypeScript interface and object type declaration bodies."""
    pattern = (
        r"\b(?:interface\s+[\w$]+(?:<[^{};]*>)?(?:\s+extends\s+[\w$.,\s]+)?|"
        r"type\s+[\w$]+(?:<[^{};]*>)?\s*=)\s*\{"
    )
    for match in list(re.finditer(pattern, code)):
        end = closing(code, match.end() - 1, "{", "}")
        if end < len(code):
            source = (
                source[: match.start()]
                + re.sub(r"[^\n]", " ", source[match.start() : end + 1])
                + source[end + 1 :]
            )
    return source


def javascript_owners(source: str) -> list[JavaScriptOwner]:
    """Locate named owners in source already masked by mask_javascript."""
    parameters = JAVASCRIPT_PARAMETERS
    patterns = (
        r"\b(?:const|let|var)\s+([\w$]+)\s*=\s*(?:async\s*)?function(?:\s+([\w$]+))?\s*"
        + parameters
        + r"\s*(?::[^{};=]+)?\s*\{",
        r"\bfunction\s+([\w$]+)\s*(?:<[^{};]*>)?\s*"
        + parameters
        + r"\s*(?::[^{};=]+)?\s*\{",
        r"\b(?:const|let|var)\s+([\w$]+)\s*=\s*(?:async\s*)?(?:<[^{};]*>\s*)?(?:"
        + parameters
        + r"|[\w$]+)\s*(?::[^{};=]+)?\s*=>\s*\{",
        r"\b([\w$]+)\s*(?:<[^{};]*>)?\s*" + parameters + r"\s*(?::[^{};=]+)?\s*\{",
    )
    spans: dict[int, JavaScriptOwner] = {}
    for match in re.finditer(
        r"\b(?:class\s+([\w$]+)(?:\s+extends\s+[\w$.]+)?|"
        r"(?:const|let|var)\s+([\w$]+)\s*=)\s*\{",
        source,
    ):
        start = match.end() - 1
        symbol = match[1] or match[2]
        spans[start] = JavaScriptOwner(
            start, closing(source, start, "{", "}"), symbol, ()
        )
    containers = list(spans.values())
    for pattern in patterns:
        for match in re.finditer(pattern, source):
            if match[1] in {
                "if",
                "for",
                "await",
                "while",
                "switch",
                "catch",
                "with",
                "function",
            }:
                continue
            start = match.end() - 1
            names = tuple(name for name in match.groups() if name)
            spans.setdefault(
                start,
                JavaScriptOwner(
                    start, closing(source, start, "{", "}"), match[1], names
                ),
            )
    property_arrow = (
        r"(?:^|[;,{}\n])\s*(?:static\s+)?([\w$]+)\s*[:=]\s*"
        r"(?:async\s*)?(?:<[^{};]*>\s*)?(?:"
        + parameters
        + r"|[\w$]+)\s*(?::[^{};=]+)?\s*=>\s*"
    )
    for match in re.finditer(property_arrow, source):
        name_start = match.start(1)
        container = next(
            (
                span
                for span in reversed(containers)
                if span.start < name_start < span.end
            ),
            None,
        )
        if container is None:
            continue
        prefix = source[container.start + 1 : name_start]
        if prefix.count("{") != prefix.count("}"):
            continue
        block = source[match.end() : match.end() + 1] == "{"
        start = match.end() if block else name_start
        end = (
            closing(source, start, "{", "}")
            if block
            else javascript_expression_end(source, match.end())
        )
        spans.setdefault(start, JavaScriptOwner(start, end, match[1], (match[1],)))
    for match in re.finditer(
        r"\b(?:const|let|var)\s+([\w$]+)\s*=\s*(?:async\s*)?(?:<[^{};]*>\s*)?(?:"
        + parameters
        + r"|[\w$]+)\s*=>\s*(?!\s*\{)",
        source,
    ):
        spans.setdefault(
            match.start(),
            JavaScriptOwner(
                match.start(),
                javascript_expression_end(source, match.end()),
                match[1],
                (match[1],),
            ),
        )
    return list(spans.values())


def javascript_expression_end(source: str, start: int) -> int:
    """Find the end of a simple expression without splitting nested delimiters."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack: list[str] = []
    for offset in range(start, len(source)):
        char = source[offset]
        if char in pairs:
            stack.append(pairs[char])
        elif char in ")]}" and stack and char == stack[-1]:
            stack.pop()
        elif not stack and char == "\n":
            before = source[start:offset].rstrip()
            after = source[offset + 1 :].lstrip()
            if before.endswith(("?", ":", "&&", "||", "??")) or after.startswith(
                ("?", ":", "&&", "||", "??", ".")
            ):
                continue
            return offset
        elif not stack and char in ",;)]}":
            return offset
    return len(source)


def shadowed_name(source: str, span: JavaScriptOwner, name: str, end: int) -> bool:
    """Recognize simple parameter and local declarations shadowing an owner."""
    header = (
        source[: span.start]
        if source[span.start : span.start + 1] == "{"
        else source[span.start : source.find("=>", span.start, end) + 2]
    )
    declaration = re.search(r"\b[\w$]+\s*(?:<[^{};]*>)?\s*\(([^()]*)\)\s*$", header)
    arrow = re.search(r"(?:\(([^()]*)\)|([\w$]+))\s*=>\s*\{?\s*$", header)
    if declaration and re.search(rf"\b{re.escape(name)}\b", declaration[1]):
        return True
    if arrow and re.search(rf"\b{re.escape(name)}\b", arrow[1] or arrow[2] or ""):
        return True
    if source[span.start : span.start + 1] != "{":
        return False
    scopes = [False]
    variable = False
    closed_functions = [
        nested
        for nested in javascript_owners(source)
        if nested.names and span.start < nested.start < nested.end < end
    ]
    anonymous = (
        r"(?:\bfunction(?:\s+[\w$]+)?\s*"
        + JAVASCRIPT_PARAMETERS
        + r"|(?:"
        + JAVASCRIPT_PARAMETERS
        + r"|[\w$]+)\s*=>)\s*\{"
    )
    for match in re.finditer(anonymous, source[span.start + 1 : end]):
        start = span.start + 1 + match.end() - 1
        finish = closing(source, start, "{", "}")
        if finish < end:
            closed_functions.append(JavaScriptOwner(start, finish, "", ()))
    pattern = (
        rf"\b(var|let|const)\s+{re.escape(name)}\b|"
        rf"\b(catch)\s*\(\s*{re.escape(name)}\s*\)\s*(?=\{{)|[{{}}]"
    )
    pending_catch = False
    for match in re.finditer(pattern, source[span.start + 1 : end]):
        offset = span.start + 1 + match.start()
        if any(nested.start <= offset <= nested.end for nested in closed_functions):
            continue
        if match[0] == "{":
            scopes.append(pending_catch)
            pending_catch = False
        elif match[0] == "}":
            if len(scopes) > 1:
                scopes.pop()
        elif match[1] == "var":
            variable = True
        elif match[2]:
            pending_catch = True
        else:
            scopes[-1] = True
    return variable or any(scopes)


def astro_code(source: str) -> str:
    """Extract Astro frontmatter and script blocks, preserving source offsets."""
    masked = ["\n" if char == "\n" else " " for char in source]
    frontmatter = re.match(r"\A---[^\S\n]*\n([\s\S]*?)\n---[^\S\n]*(?:\n|$)", source)
    if frontmatter:
        masked[frontmatter.start(1) : frontmatter.end(1)] = frontmatter[1]
    pattern = r"<!--[\s\S]*?-->|<script\b([^>]*)>([\s\S]*?)</script\s*>"
    for match in re.finditer(
        pattern, source[frontmatter.end() if frontmatter else 0 :], re.IGNORECASE
    ):
        if match[1] is not None and astro_script_executable(match[1]):
            offset = frontmatter.end() if frontmatter else 0
            masked[offset + match.start(2) : offset + match.end(2)] = match[2]
    return "".join(masked)


def astro_script_executable(attributes: str) -> bool:
    """Recognize literal HTML script types while retaining dynamic types."""
    match = re.search(
        r"(?:^|\s)type\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>{]+))", attributes, re.I
    )
    if not match:
        return True
    value = next(part for part in match.groups() if part is not None).strip().lower()
    return value in {
        "",
        "module",
        "application/ecmascript",
        "application/javascript",
        "application/x-ecmascript",
        "application/x-javascript",
        "text/ecmascript",
        "text/javascript",
        "text/jscript",
        "text/livescript",
        "text/x-ecmascript",
        "text/x-javascript",
        *(f"text/javascript1.{n}" for n in range(6)),
    }
