"""Find recurring wait candidates in JavaScript, TypeScript and Astro code."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from scripts.polling_guard.common import CONFIG_NAMES, Site, closing

JAVASCRIPT_SUFFIXES = {".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"}


JAVASCRIPT_PARAMETERS = r"\((?:[^(){};]|\([^(){};]*\)|\{[^{};]*\})*\)"


JAVASCRIPT_MASK_PATTERN = (
    r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\\n])*'|"
    r'"(?:\\.|[^"\\\n])*"|'
    r"(?:(?<=[=(:,\[!&|?{};])|(?<=\breturn))[ \t]*/(?![/*])"
    r"(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\[\n])+/[a-z]*"
)


type JavaScriptOwner = tuple[int, int, str, tuple[str, ...]]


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
    for match in re.finditer(pattern, source):
        if any(start <= match.start() < end for start, end in literals):
            continue
        depth = 0
        for offset in range(match.start(3), match.end(3)):
            char = source[offset]
            if char == "{":
                depth += 1
            elif char == "}" and depth:
                depth -= 1
            elif not depth and char != "\n":
                chars[offset] = " "
    return "".join(chars)


def mask_types(source: str, code: str) -> str:
    """Mask simple TypeScript interface and object type declaration bodies."""
    pattern = (
        r"\b(?:interface\s+[\w$]+(?:\s+extends\s+[\w$.,\s]+)?|"
        r"type\s+[\w$]+\s*=)\s*\{"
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
                start, (start, closing(source, start, "{", "}"), match[1], names)
            )
    for match in re.finditer(
        r"\b(?:const|let|var)\s+([\w$]+)\s*=\s*(?:async\s*)?(?:<[^{};]*>\s*)?(?:"
        + parameters
        + r"|[\w$]+)\s*=>\s*(?!\s*\{)",
        source,
    ):
        spans.setdefault(
            match.start(),
            (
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
        elif not stack and char in ",;\n)]}":
            return offset
    return len(source)


def shadowed_name(source: str, span: JavaScriptOwner, name: str, end: int) -> bool:
    """Recognize simple parameter and local declarations shadowing an owner."""
    header = source[: span[0]]
    declaration = re.search(
        r"\bfunction\s+" + re.escape(name) + r"\s*\(([^()]*)\)\s*$", header
    )
    return bool(
        declaration
        and re.search(rf"\b{re.escape(name)}\b", declaration[1])
        or source[span[0] : span[0] + 1] == "{"
        and re.search(
            rf"\b(?:const|let|var)\s+{re.escape(name)}\b", source[span[0] : end]
        )
    )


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


def javascript_sites(path: str, source: str) -> Counter[Site]:
    """Find repeated timers and direct recursive timeouts in supported source."""
    code = mask_javascript(source)
    masked = mask_types(code, code)
    owners = javascript_owners(masked)
    sites: Counter[Site] = Counter()
    callbacks = []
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
        immediate = re.search(
            r"(?:^|[=({\[,:;!])\s*\(\s*(?:async\s+)?$", prefix
        ) and re.match(r"\s*\)\s*\(", masked[end:])
        # Literal array callbacks are synchronous; an arbitrary receiver may override
        # these methods, so unknown receiver semantics require manual review.
        if (
            not immediate
            and not re.search(
                r"\bnew\s+Promise\s*(?:<[^()]*>)?\s*\(\s*(?:async\s+)?$", prefix
            )
            and not re.search(
                r"\[[^\[\]]*\]\s*\.\s*(?:forEach|map|filter|some|every|find|findIndex|reduce)\s*\(\s*$",
                prefix,
            )
        ):
            callbacks.append((match.start(), end))
    for match in re.finditer(
        r"\bfunction\s*(?:[\w$]+\s*)?" + JAVASCRIPT_PARAMETERS + r"\s*\{", masked
    ):
        start = match.end() - 1
        end = closing(masked, start, "{", "}")
        if not re.match(r"\s*\)?\s*\(", masked[end + 1 :]) and not re.search(
            r"\bnew\s+Promise\s*(?:<[^()]*>)?\s*\(\s*(?:async\s+)?$",
            masked[: match.start()],
        ):
            callbacks.append((start, end))
    loops = []
    for match in re.finditer(r"\b(?:while|for(?:\s+await)?)\s*\(", masked):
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
    for match in re.finditer(r"\b(setInterval|setTimeout|sleep)\s*\(", masked):
        call_end = closing(masked, match.end() - 1, "(", ")")
        if re.match(r"\s*(?::[^{};=]+)?\s*\{", masked[call_end + 1 :]):
            continue
        enclosing = sorted(
            (span for span in owners if span[0] < match.start() < span[1]), reverse=True
        )
        symbol = ".".join(span[2] for span in reversed(enclosing)) or "<module>"
        body = masked[match.end() : closing(masked, match.end() - 1, "(", ")")]
        callback = first_javascript_argument(body)
        recursive = any(
            callback == f"this.{name}"
            or re.search(rf"(?<![\w$.])this\.{re.escape(name)}\s*\(", callback)
            or not shadowed_name(masked, span, name, match.start())
            and (
                callback == name
                or re.search(rf"(?<![\w$.]){re.escape(name)}\s*\(", callback)
            )
            for span in enclosing
            for name in span[3]
        )
        owner_start = max(
            [
                span[0]
                for span in enclosing
                if not re.match(r"\s*\)?\s*\(", masked[span[1] + 1 :])
            ]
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
    for match in re.finditer(
        r"\brefetchInterval\s*(?::\s*([^,}\n]+)|(?=[,}]))", masked
    ):
        if match[1] is None and not re.search(r"[{,]\s*$", masked[: match.start()]):
            continue
        value = match[1]
        if value is None:
            binding = re.search(
                r"\bconst\s+refetchInterval\s*=\s*([^;\n]+);\s*"
                r"(?:return\s+|(?:const|let|var)\s+\w+\s*=\s*)?"
                r"(?:[\w$.]+\s*\(\s*)?\{\s*$",
                masked[: match.start()],
            )
            value = binding[1] if binding else "unknown"
        if value.strip() not in {"false", "false as const", "0", "undefined"}:
            enclosing = sorted(
                (span for span in owners if span[0] < match.start() < span[1]),
                reverse=True,
            )
            symbol = ".".join(span[2] for span in reversed(enclosing)) or "<module>"
            sites[Site(path, symbol, "refetch-interval")] += 1
    return sites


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
    frontmatter = re.match(r"\A---[^\S\n]*\n([\s\S]*?)\n---", source)
    if frontmatter:
        masked[frontmatter.start(1) : frontmatter.end(1)] = frontmatter[1]
    pattern = r"<!--[\s\S]*?-->|<script\b[^>]*>([\s\S]*?)</script\s*>"
    for match in re.finditer(
        pattern, source[frontmatter.end() if frontmatter else 0 :], re.IGNORECASE
    ):
        if match[1] is not None:
            offset = frontmatter.end() if frontmatter else 0
            masked[offset + match.start(1) : offset + match.end(1)] = match[1]
    return "".join(masked)


def scan_javascript(path: str, source: str) -> Counter[Site]:
    """Scan executable JavaScript or Astro without embedded shell commands."""
    if Path(path).suffix == ".astro":
        return javascript_sites(path, astro_code(source))
    if Path(path).suffix not in JAVASCRIPT_SUFFIXES:
        raise ValueError("expected JavaScript, TypeScript or Astro source")
    return javascript_sites(path, source)
