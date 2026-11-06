"""Find recurring wait candidates in JavaScript, TypeScript and Astro code."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import NamedTuple

from scripts.polling_guard.common import CONFIG_NAMES, Site, closing

JAVASCRIPT_SUFFIXES = {".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"}


JAVASCRIPT_PARAMETERS = r"\((?:[^(){};]|\([^(){};]*\)|\{(?:[^{};]|\{[^{};]*\})*\})*\)"


JAVASCRIPT_MASK_PATTERN = (
    r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\\n])*'|"
    r'"(?:\\.|[^"\\\n])*"|'
    r"(?:(?<=[=(:,\[!&|?{};])|(?<=\breturn))[ \t]*/(?![/*])"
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
    pattern = r"(?=(<([A-Za-z][\w.-]*)\b[^>]*>([\s\S]*?)</\2\s*>))"
    literals = [
        (match.start(), match.end())
        for match in re.finditer(JAVASCRIPT_MASK_PATTERN, source)
    ]
    token = re.compile(JAVASCRIPT_MASK_PATTERN + r"|`(?:\\.|[^`\\])*`")
    for match in re.finditer(pattern, source):
        if any(start <= match.start() < end for start, end in literals):
            continue
        depth = 0
        offset = match.start(3)
        while offset < match.end(3):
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
    """Locate named functions, block arrows and methods for stable site ownership."""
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
    pattern = rf"\b(var|let|const)\s+{re.escape(name)}\b|[{{}}]"
    for match in re.finditer(pattern, source[span.start + 1 : end]):
        if match[0] == "{":
            scopes.append(False)
        elif match[0] == "}":
            if len(scopes) > 1:
                scopes.pop()
        elif match[1] == "var":
            variable = True
        else:
            scopes[-1] = True
    return variable or any(scopes)


def repeated_for_start(header: str) -> int | None:
    """Find the first top-level semicolon in a classic three-part for header."""
    depth = 0
    semicolons = []
    for offset, char in enumerate(header):
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == ";" and depth == 0:
            semicolons.append(offset)
    return semicolons[0] if len(semicolons) == 2 else None


def synchronous_array_callback(prefix: str) -> bool:
    """Recognize built-in callback methods on an array literal receiver."""
    return bool(
        re.search(
            r"\[[^\[\]]*\]\s*\.\s*(?:forEach|map|filter|some|every|find|findIndex|reduce)\s*\(\s*$",
            prefix,
        )
    )


def arrow_iife_prefix(prefix: str) -> bool:
    """Recognize grouped arrow expressions at expression and loop-body starts."""
    grouping = re.search(r"\(\s*(?:async\s+)?$", prefix)
    if not grouping:
        return False
    before = prefix[: grouping.start()].rstrip()
    if not before or before[-1] in "=({[,:;!" or re.search(r"\bdo$", before):
        return True
    for match in re.finditer(r"\b(?:while|for(?:\s+await)?)\s*\(", before):
        if (
            not before[: match.start()].rstrip().endswith(".")
            and closing(before, match.end() - 1, "(", ")") == len(before) - 1
        ):
            return True
    return False


def callback_shadows(callback: str, name: str) -> bool:
    """Recognize simple callback parameters that shadow a recursive owner."""
    parameters = re.match(
        r"(?:async\s+)?(?:function(?:\s+\w+)?\s*)?(?:\(([^()]*)\)|([\w$]+))\s*(?:=>|\{)",
        callback,
    )
    return bool(
        parameters
        and re.search(rf"\b{re.escape(name)}\b", parameters[1] or parameters[2] or "")
    )


def qualified_owner(
    source: str, container: JavaScriptOwner, owner: JavaScriptOwner
) -> bool:
    """Allow object methods and class-qualified static methods as direct owners."""
    prefix = source[: container.start]
    if not re.search(
        r"\bclass\s+" + re.escape(container.symbol) + r"(?:\s+extends\s+[\w$.]+)?\s*$",
        prefix,
    ):
        return True
    method = (
        r"\bstatic\s+(?:async\s+)?"
        + re.escape(owner.symbol)
        + r"\s*(?:<[^{};]*>)?\s*"
        + JAVASCRIPT_PARAMETERS
        + r"\s*(?::[^{};=]+)?\s*$"
    )
    return bool(re.search(method, source[container.start : owner.start]))


def javascript_timers(
    path: str, masked: str, owners: list[JavaScriptOwner]
) -> Counter[Site]:
    """Count repeated timers and direct recursive timeouts."""
    sites: Counter[Site] = Counter()
    callbacks = []
    event_callbacks = []
    immediate_functions = set()
    for match in re.finditer(
        r"(?:" + JAVASCRIPT_PARAMETERS + r"|[\w$]+)\s*=>\s*", masked
    ):
        start = match.end()
        block = start < len(masked) and masked[start] == "{"
        end = (
            closing(masked, start, "{", "}") + 1
            if block
            else javascript_expression_end(masked, start)
        )
        prefix = masked[: match.start()]
        immediate = bool(
            arrow_iife_prefix(prefix) and re.match(r"\s*\)\s*\(", masked[end:])
        )
        # Literal array callbacks are synchronous; an arbitrary receiver may override
        # these methods, so unknown receiver semantics require manual review.
        if (
            not immediate
            and not re.search(
                r"\bnew\s+Promise\s*(?:<[^()]*>)?\s*\(\s*(?:async\s+)?$", prefix
            )
            and not synchronous_array_callback(prefix)
            and not any(
                span.start == start or span.start <= match.start() and span.end == end
                for span in owners
            )
        ):
            callbacks.append((match.start(), end))
            if re.search(r"\.addEventListener\s*\([^,]*,\s*$", prefix):
                event_callbacks.append((match.start(), end))
    for match in re.finditer(
        r"\bfunction\s*(?:[\w$]+\s*)?" + JAVASCRIPT_PARAMETERS + r"\s*\{", masked
    ):
        start = match.end() - 1
        end = closing(masked, start, "{", "}")
        prefix = masked[: match.start()]
        immediate = bool(
            re.search(r"(?:\(|[=,:!])\s*$", prefix)
            and re.match(r"\s*\)?\s*\(", masked[end + 1 :])
            or re.search(
                r"\bnew\s+Promise\s*(?:<[^()]*>)?\s*\(\s*(?:async\s+)?$", prefix
            )
            or synchronous_array_callback(prefix)
        )
        if immediate:
            immediate_functions.add(start)
        else:
            callbacks.append((start, end))
            if re.search(r"\.addEventListener\s*\([^,]*,\s*$", prefix):
                event_callbacks.append((start, end))
    loops = []
    for match in re.finditer(r"(?<![\w$.])(?:while|for(?:\s+await)?)\s*\(", masked):
        if masked[: match.start()].rstrip().endswith("."):
            continue
        end = closing(masked, match.end() - 1, "(", ")")
        header = masked[match.end() : end]
        if match[0].startswith("while"):
            loops.append((match.end() - 1, end))
        elif (repeated := repeated_for_start(header)) is not None:
            loops.append((match.end() + repeated, end))
        start = end + 1
        while start < len(masked) and masked[start].isspace():
            start += 1
        if start < len(masked) and masked[start] == "{":
            loops.append((start, closing(masked, start, "{", "}")))
        elif start < len(masked):
            loops.append((start - 1, javascript_expression_end(masked, start)))
    for match in re.finditer(r"\bdo\s+|\bdo(?=\{)", masked):
        start = match.end()
        end = (
            closing(masked, start, "{", "}")
            if masked[start : start + 1] == "{"
            else javascript_expression_end(masked, start)
        )
        loops.append((start - 1, end))
    for match in re.finditer(
        r"\b(setInterval|setTimeout|sleep)\s*(?:\?\.)?\s*\(", masked
    ):
        call_end = closing(masked, match.end() - 1, "(", ")")
        if re.match(r"\s*(?::[^{};=]+)?\s*\{", masked[call_end + 1 :]):
            continue
        enclosing = sorted(
            (span for span in owners if span.start < match.start() < span.end),
            reverse=True,
        )
        symbol = ".".join(span.symbol for span in reversed(enclosing)) or "<module>"
        body = masked[match.end() : closing(masked, match.end() - 1, "(", ")")]
        callback = first_javascript_argument(body)
        # Failure callbacks can re-enter retry cycles; listener registration alone
        # does not execute the timer again without another external event.
        boundary = max(
            (start for start, end in event_callbacks if start < match.start() < end),
            default=-1,
        )
        recursive = any(
            callback == f"this.{name}"
            or re.search(rf"(?<![\w$.])this\.{re.escape(name)}\s*\(", callback)
            or any(
                callback == f"{container.symbol}.{name}"
                or re.search(
                    rf"(?<![\w$.]){re.escape(container.symbol)}\.{re.escape(name)}\s*\(",
                    callback,
                )
                for container in enclosing
                if not container.names
                and container.start < span.start
                and qualified_owner(masked, container, span)
                and not shadowed_name(masked, span, container.symbol, match.start())
                and not callback_shadows(callback, container.symbol)
            )
            or not shadowed_name(masked, span, name, match.start())
            and not callback_shadows(callback, name)
            and (
                callback == name
                or re.search(rf"(?<![\w$.]){re.escape(name)}\s*\(", callback)
            )
            for span in enclosing
            for name in span.names
            if span.start >= boundary
        )
        owner_start = max(
            [span.start for span in enclosing if span.start not in immediate_functions]
            + [start for start, end in callbacks if start < match.start() < end],
            default=-1,
        )
        in_loop = any(owner_start < start < match.start() < end for start, end in loops)
        if match[1] == "sleep":
            if in_loop:
                sites[Site(path, symbol, "loop-sleep")] += 1
        elif match[1] == "setInterval" or recursive or in_loop:
            kind = (
                "interval"
                if match[1] == "setInterval"
                else "recursive-timeout"
                if recursive
                else "loop-timeout"
            )
            sites[Site(path, symbol, kind)] += 1
    return sites


def javascript_query_member(source: str, offset: int) -> bool:
    """Recognize option members in object values, excluding bindings and arguments."""
    # Simple parameter annotations and assertions lack object-value context;
    # more complex TypeScript type expressions still need manual review.
    stack: list[tuple[str, int]] = []
    pairs = {")": "(", "]": "[", "}": "{"}
    for index, char in enumerate(source[:offset]):
        if char in "([{":
            stack.append((char, index))
        elif char in pairs and stack and stack[-1][0] == pairs[char]:
            stack.pop()
    if not stack or stack[-1][0] != "{":
        return False
    if not re.search(r"[{,]\s*$", source[:offset]):
        return False
    prefix = source[: stack[-1][1]].rstrip()
    if not re.search(r"(?:[=(:,\[{?]|\b(?:return|yield|default))$", prefix):
        return False
    for opener, index in reversed(stack):
        end = closing(source, index, opener, {"(": ")", "[": "]", "{": "}"}[opener])
        before, after = source[:index].rstrip(), source[end + 1 :].lstrip()
        if re.match(r"=(?!=|>)", after):
            return False
        if re.search(r"\b(?:const|let|var)$", before):
            return False
        if prefix.endswith("="):
            return True
        if opener == "(" and (
            after.startswith(("=>", "{"))
            or re.search(r"\bfunction\s*\*?\s*(?:[\w$]+)?$", before)
        ):
            return False
    return True


def javascript_queries(
    path: str, masked: str, owners: list[JavaScriptOwner]
) -> Counter[Site]:
    """Count enabled query refetch intervals under their enclosing owners."""
    sites: Counter[Site] = Counter()
    for match in re.finditer(
        r"\brefetchInterval\s*(?::\s*([^,}\n]+)|(?=[,}]|\())", masked
    ):
        if not javascript_query_member(masked, match.start()):
            continue
        value = match[1]
        if value is None and masked[match.end() :].lstrip().startswith("("):
            value = "method"
        elif value is None:
            binding = re.search(
                r"\bconst\s+refetchInterval\s*=\s*([^;\n]+);\s*"
                r"(?:return\s+|(?:const|let|var)\s+\w+\s*=\s*)?"
                r"(?:[\w$.]+\s*\(\s*)?\{\s*$",
                masked[: match.start()],
            )
            value = binding[1] if binding else "unknown"
        if value.strip() not in {"false", "false as const", "0", "undefined"}:
            enclosing = sorted(
                (span for span in owners if span.start < match.start() < span.end),
                reverse=True,
            )
            symbol = ".".join(span.symbol for span in reversed(enclosing)) or "<module>"
            sites[Site(path, symbol, "refetch-interval")] += 1
    return sites


def javascript_sites(path: str, source: str) -> Counter[Site]:
    """Scan supported source for timer and query candidates."""
    code = mask_javascript(source)
    masked = mask_types(code, code)
    owners = javascript_owners(masked)
    return javascript_timers(path, masked, owners) + javascript_queries(
        path, masked, owners
    )


def first_javascript_argument(source: str) -> str:
    """Extract the callback expression from a timer call with masked strings."""
    depth = 0
    for offset, char in enumerate(source):
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and not depth:
            return source[:offset].strip()
    return source.strip()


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


def scan_javascript(path: str, source: str) -> Counter[Site]:
    """Scan executable JavaScript or Astro without embedded shell commands."""
    if Path(path).suffix == ".astro":
        return javascript_sites(path, astro_code(source))
    if Path(path).suffix not in JAVASCRIPT_SUFFIXES:
        raise ValueError("expected JavaScript, TypeScript or Astro source")
    return javascript_sites(path, source)
