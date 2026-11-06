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
)
from scripts.polling_guard.python import scan_python


def mask_shell(source: str) -> str:
    """Mask quoted data and comments while retaining `$()` command substitutions."""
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
    pending: list[tuple[str, bool, bool]] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if pending:
            delimiter, quoted, strip_tabs = pending.pop(0)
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
                "".join("\n" if char == "\n" else " " for char in content)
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
        for match in re.finditer(r"(?<!<)<<-?(?!<)", visible):
            word = re.match(
                r"[ \t]*(['\"]?)([A-Za-z_][A-Za-z_0-9-]*)\1(?=[ \t\r\n;&|<>()]|$)",
                line[match.end() :],
            )
            if word:
                pending.append((word[2], bool(word[1]), match[0].endswith("-")))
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
    while function := re.search(r"\b(?:function\s+)?([\w-]+)\s*\(\s*\)\s*\{", shell):
        start = function.end() - 1
        end = closing(shell, start, "{", "}")
        if end == len(shell):
            break
        sites.update(
            shell_sites(path, shell[start + 1 : end], f"{symbol}.{function[1]}")
        )
        shell = (
            shell[: function.start()]
            + re.sub(r"[^\n]", " ", shell[function.start() : end + 1])
            + shell[end + 1 :]
        )
    shell = re.sub(
        r"\b((?:while|until)\s+(?:/[^\s;]*/)?sleep[^\n;]*)\n(\s*do\b)",
        r"\1; \2",
        shell,
    )
    for line in shell.splitlines():
        command = True
        command_options = False
        for token in re.finditer(
            r"(for\s*\(\([^\n]*?\)\)\s*;?\s*do\b|"
            r"\b(?:while|until|for|select)\b[^;\n]*;\s*do\b|"
            r"\bdo\b)|\b(?:done|sleep)\b|[;&|(){}]|[^\s;&|()]+",
            line,
        ):
            word = token[0].strip()
            if word in {";", "&", "|", "(", ")", "{", "}"}:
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
            command = (
                bool(token[1])
                or word in {"then", "else", "command", "env", "time"}
                or word.startswith("-")
                or bool(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*=.*", word))
            )
            if token[1]:
                depth += 1
                if re.match(r"(?:while|until)\s+(?:/[^\s;]*/)?sleep(?:\s|;)", word):
                    sites[Site(path, owner, "shell-loop-sleep")] += 1
            elif word == "done":
                depth = max(0, depth - 1)
            elif word.rsplit("/", 1)[-1] == "sleep" and depth:
                sites[Site(path, owner, "shell-loop-sleep")] += 1
    return sites


def docker_shell_sites(path: str, source: str) -> Counter[Site]:
    """Scan shell-form Docker commands without reading exec-form arguments."""
    sites: Counter[Site] = Counter()
    source = re.sub(r"\\\s*\n", " ", source)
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
            if heredoc[1].strip():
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
            path, mask_javascript(code, strings=False)
        )
    if file.name == "Dockerfile" or file.name.endswith(".Dockerfile"):
        return docker_shell_sites(path, source)
    if file.suffix == ".sh" or not file.suffix:
        return shell_sites(path, source)
    raise ValueError("expected direct or embedded shell source")
