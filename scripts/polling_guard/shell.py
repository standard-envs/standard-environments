"""Find repeated waits in shell commands and shell-form Docker instructions."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from scripts.polling_guard.common import Site, closing
from scripts.polling_guard.javascript import (
    JAVASCRIPT_MASK_PATTERN,
    JAVASCRIPT_SUFFIXES,
    astro_code,
    mask_javascript,
    mask_jsx_text,
)
from scripts.polling_guard.python import scan_python


def mask_shell(source: str) -> str:
    """Mask quoted data and comments while retaining `$()` command substitutions."""
    # Backtick substitutions execute, but their grammar requires manual review.
    masked = ["\n" if char == "\n" else " " for char in source]
    quote = ""
    parentheses = 0
    contexts: list[tuple[str, int]] = []
    offset = 0
    while offset < len(source):
        char = source[offset]
        if quote == "'":
            if char == quote:
                quote = ""
        elif char == "\\":
            if not quote and offset + 1 < len(source) and source[offset + 1] != "\n":
                masked[offset : offset + 2] = "__"
            offset += 2
            continue
        elif source.startswith("$((", offset):
            end, depth = offset + 3, 2
            while end < len(source) and depth:
                if source.startswith("$(", end) and not source.startswith("$((", end):
                    stop = closing(source, end + 1, "(", ")")
                    masked[end : stop + 1] = mask_shell(source[end : stop + 1])
                    end = stop + 1
                    continue
                depth += (source[end] == "(") - (source[end] == ")")
                end += 1
            offset = end
            continue
        elif source.startswith("$(", offset):
            masked[offset : offset + 2] = "$("
            contexts.append((quote, parentheses))
            quote, parentheses = "", 1
            offset += 2
            continue
        elif quote:
            if char == quote:
                quote = ""
        elif char in {"'", '"'}:
            literal = re.match(r"(['\"])((?:/[^\s'\"]*/)?sleep)\1", source[offset:])
            if literal:
                start = offset + 1
                masked[start : start + len(literal[2])] = literal[2]
            quote = char
        # Parameter operators such as `${value#prefix}` are not comment starts.
        elif char == "#" and (offset == 0 or source[offset - 1] in " \t\r\n;()&|"):
            end = source.find("\n", offset)
            offset = len(source) if end == -1 else end
            continue
        else:
            masked[offset] = char
            if contexts and char in {"(", ")"}:
                parentheses += 1 if char == "(" else -1
                if not parentheses:
                    quote, parentheses = contexts.pop()
        offset += 1
    return "".join(masked)


def heredoc_expansions(source: str) -> str:
    """Retain executable command substitutions in an unquoted here-document."""
    result = ["\n" if char == "\n" else " " for char in source]
    offset = 0
    while offset < len(source):
        if source[offset] == "\\":
            offset += 2
        elif source.startswith("$(", offset):
            masked = mask_shell(source[offset:])
            end = closing(masked, 1, "(", ")")
            if end == len(masked):
                break
            result[offset : offset + end + 1] = masked[: end + 1]
            offset += end + 1
        else:
            offset += 1
    return "".join(result)


def mask_heredocs(source: str) -> str:
    """Mask here-document data while retaining unquoted command substitutions."""
    lines = source.splitlines(keepends=True)
    result: list[str] = []
    pending: list[tuple[str, bool, bool, bool]] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if pending:
            delimiter, quoted, strip_tabs, executable = pending.pop(0)
            body: list[str] = []
            while index < len(lines):
                line = lines[index]
                index += 1
                text = line.rstrip("\r\n")
                if (text.lstrip("\t") if strip_tabs else text) == delimiter:
                    break
                body.append(line)
            content = "".join(body)
            result.append(
                content
                if executable
                else "".join("\n" if char == "\n" else " " for char in content)
                if quoted
                else heredoc_expansions(content)
            )
            result.append("\n")
            continue
        result.append(line)
        if "<<" not in line:
            index += 1
            continue
        visible = mask_shell("".join(result))[-len(line) :]
        arithmetic = []
        for start in re.finditer(r"\(\(", visible):
            if arithmetic and start.start() < arithmetic[-1][1]:
                continue
            end = closing(visible, start.start(), "(", ")")
            arithmetic.append((start.start(), end + 1))
        for match in re.finditer(r"(?<!<)<<-?(?!<)", visible):
            if any(start <= match.start() < end for start, end in arithmetic):
                continue
            word = re.match(
                r"[ \t]*(['\"]?)([A-Za-z_][A-Za-z_0-9-]*)\1(?=[ \t\r\n;&|<>()]|$)",
                line[match.end() :],
            )
            if word:
                prefix = visible[: match.start()]
                start = max(prefix.rfind(char) for char in ";&|") + 1
                executable = bool(
                    re.fullmatch(
                        r"[ \t]*(?:ba)?sh(?:[ \t]+-[abefhkmptuvxsBCEHPT]+)*"
                        r"(?:[ \t]+--)?[ \t]*",
                        line[start : match.start()],
                    )
                )
                pending.append(
                    (word[2], bool(word[1]), match[0].endswith("-"), executable)
                )
        index += 1
    return "".join(result)


def shell_sites(path: str, source: str, symbol: str = "<shell>") -> Counter[Site]:
    """Find literal shell loop waits, including strings embedded in other files."""
    sites: Counter[Site] = Counter()
    depth = 0
    owner = symbol
    source = mask_heredocs(source)
    chunks = [[source]]
    # Config PR 1532 calls this shared scanner on YAML command blocks;
    # block boundaries keep YAML text from changing command quote scope.
    if Path(path).suffix in {".yaml", ".yml"}:
        chunks = []
        block_indent: int | None = None
        for line in source.splitlines(keepends=True):
            indent = len(line) - len(line.lstrip())
            if block_indent is None or (line.strip() and indent <= block_indent):
                chunks.append([])
                block_indent = (
                    indent
                    if re.fullmatch(
                        r"\s*(?:-\s*)?[\w-]+:\s*\|[+-]?(?:\s+#.*)?\s*", line
                    )
                    else None
                )
            chunks[-1].append(line)
    shell = "".join(mask_shell("".join(chunk)) for chunk in chunks)
    # Dynamic names and indirect helper chains require manual review.
    helpers: dict[str, Counter[Site]] = {}
    pattern = r"\b(?:(?:function\s+)?([\w-]+)\s*\(\s*\)|function\s+([\w-]+))\s*\{"
    while function := re.search(pattern, shell):
        start = function.end() - 1
        end = closing(shell, start, "{", "}")
        if end == len(shell):
            break
        name = function[1] or function[2]
        body = shell[start + 1 : end]
        function_owner = f"{symbol}.{name}"
        own = shell_sites(path, body, function_owner)
        sites.update(own)
        helpers[name] = (
            shell_sites(path, f"while :; do {body}; done", function_owner) - own
        )
        shell = (
            shell[: function.start()]
            + re.sub(r"[^\n]", " ", shell[function.start() : end + 1])
            + shell[end + 1 :]
        )
    shell = re.sub(r"\\\n", " ", shell)
    called: set[str] = set()
    command = True
    command_options = False
    for token in re.finditer(r"for\s*\(\([^\n]*?\)\)|[\n;&|(){}]|[^\s;&|(){}]+", shell):
        word = token[0]
        if word in {"\n", ";", "&", "|", "(", ")", "{", "}"}:
            command = True
            command_options = False
            continue
        if not command:
            continue
        if command_options and word in {"-v", "-V"}:
            command = False
            continue
        if word == "command":
            command_options = True
        elif not word.startswith("-"):
            command_options = False
        if word in {"while", "until", "for", "select"} or word.startswith("for "):
            depth += 1
            command = word in {"while", "until"}
            continue
        if word == "done":
            depth = max(0, depth - 1)
        elif word.rsplit("/", 1)[-1] == "sleep" and depth:
            sites[Site(path, owner, "shell-loop-sleep")] += 1
        elif depth and word in helpers:
            called.add(word)
        command = (
            word in {"do", "if", "elif", "then", "else", "command", "env", "time", "!"}
            or word.startswith("-")
            or bool(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*=.*", word))
        )
    for name in called:
        sites.update(helpers[name])
    return sites


def docker_shell_sites(path: str, source: str) -> Counter[Site]:
    """Scan shell-form Docker commands without reading exec-form arguments."""
    # Custom Docker escape directives require manual review; only backslash is joined.
    sites: Counter[Site] = Counter()
    source = re.sub(r"(?m)^[ \t]*#[^\n]*\n", "", source)
    source = re.sub(r"\\[ \t]*\n", " ", source)
    lines = iter(source.splitlines())
    for line in lines:
        heredoc = re.match(
            r"\s*RUN\s+(.*?)<<(-?)(['\"]?)([A-Za-z_][A-Za-z_0-9-]*)\3\s*$",
            line,
            re.I,
        )
        if heredoc and "<<" in mask_shell(line):
            body = []
            for item in lines:
                if (item.lstrip("\t") if heredoc[2] else item) == heredoc[4]:
                    break
                body.append(item)
            prefix = re.sub(r"(?:^|\s)--[\w-]+=[^\s]+", "", heredoc[1]).strip()
            if prefix:
                command_prefix = re.sub(r"\s*RUN\s+", "", line, count=1, flags=re.I)
                command = "\n".join([command_prefix, *body, heredoc[4]])
            else:
                command = "\n".join(body)
            sites.update(shell_sites(path, command))
            continue
        instruction = re.match(r"\s*(?:RUN|CMD|ENTRYPOINT)\s+(?!\[)(.*)", line, re.I)
        if instruction:
            sites.update(shell_sites(path, instruction[1]))
    return sites


def javascript_template_shell_sites(path: str, masked_source: str) -> Counter[Site]:
    """Scan template contents from JavaScript masked with strings retained."""
    sites: Counter[Site] = Counter()
    pattern = JAVASCRIPT_MASK_PATTERN + r"|`(?:\\.|[^`\\])*`"
    for match in re.finditer(pattern, masked_source):
        if match[0].startswith("`"):
            sites.update(shell_sites(path, match[0][1:-1], "<embedded-shell>"))
    return sites


def scan_shell(path: str, source: str) -> Counter[Site]:
    """Compose direct and embedded shell candidates without scanning settings."""
    file = Path(path)
    sites: Counter[Site] = Counter()
    if file.suffix == ".py":
        for owner, literal in scan_python(path, source).shell_literals:
            sites.update(shell_sites(path, literal, owner))
        return sites
    if file.suffix in JAVASCRIPT_SUFFIXES | {".astro"}:
        code = astro_code(source) if file.suffix == ".astro" else source
        return javascript_template_shell_sites(
            path, mask_javascript(mask_jsx_text(code), strings=False)
        )
    if file.name == "Dockerfile" or file.name.endswith(".Dockerfile"):
        return docker_shell_sites(path, source)
    if file.suffix == ".sh" or not file.suffix:
        return shell_sites(path, source)
    raise ValueError("expected direct or embedded shell source")
