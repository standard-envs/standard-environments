"""Find repeated waits in shell commands and shell-form Docker instructions."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from scripts.polling_guard.common import Site, closing


def mask_parameter(source: str, *, words: bool = False) -> tuple[str, int] | None:
    """Mask a parameter expansion's data while retaining command substitutions."""
    masked = ["\n" if char == "\n" else " " for char in source]
    if words:
        masked[0] = "_"
    offset, quote = 2, ""
    while offset < len(source):
        char = source[offset]
        if char == "\\":
            offset += 2
            continue
        if char in {"'", '"'}:
            if not quote:
                quote = char
            elif quote == char:
                quote = ""
            offset += 1
            continue
        if quote != "'" and source.startswith("${", offset):
            nested = mask_parameter(source[offset:])
            if nested is None:
                return None
            text, length = nested
            masked[offset : offset + length] = text
            offset += length
            continue
        if quote != "'" and source.startswith("$(", offset):
            text = mask_shell(source[offset:])
            end = closing(
                source[offset:] if source.startswith("$((", offset) else text,
                1,
                "(",
                ")",
            )
            if end == len(text):
                return None
            masked[offset : offset + end + 1] = text[: end + 1]
            offset += end + 1
            continue
        if char == "}" and not quote:
            return "".join(masked[: offset + 1]), offset + 1
        offset += 1
    return None


def mask_shell(source: str, *, words: bool = False) -> str:
    """Mask quoted data and comments, keeping substitutions and optional word slots."""
    # Backtick substitutions execute, but their grammar requires manual review.
    masked = ["\n" if char == "\n" else " " for char in source]
    quote = ""
    parentheses = 0
    contexts: list[tuple[str, int]] = []
    offset = 0
    while offset < len(source):
        char = source[offset]
        if words and quote and char == "\n":
            masked[offset] = " "
        if quote == "'":
            if char == quote:
                quote = ""
        elif char == "\\":
            if not quote and offset + 1 < len(source):
                masked[offset : offset + 2] = source[offset : offset + 2]
            elif words and source[offset + 1 : offset + 2] == "\n":
                masked[offset + 1] = " "
            offset += 2
            continue
        elif source.startswith("${", offset):
            parameter = mask_parameter(source[offset:], words=words)
            if parameter is not None:
                text, length = parameter
                masked[offset : offset + length] = text
                offset += length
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
            elif words:
                masked[offset] = "_"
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
        arithmetic: list[tuple[int, int]] = []
        for opening in re.finditer(r"\(\(", visible):
            if arithmetic and opening.start() < arithmetic[-1][1]:
                continue
            end = closing(visible, opening.start(), "(", ")")
            arithmetic.append((opening.start(), end + 1))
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
    # YAML command blocks keep metadata from changing shell quote scope;
    # each literal block starts a separate quoting context.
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
    shell = "".join(mask_shell("".join(chunk), words=True) for chunk in chunks)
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
    shell = re.sub(r"\\\n", "", shell)
    called: set[str] = set()
    command = True
    command_options = False
    env_options = False
    env_operand = False
    redirect_operand = False
    redirect = r"[0-9]*(?:>>|<<-?|<>|>\||<&|>&|[<>])"
    word_pattern = r"(?:\\[^\n]|[^\s;&|(){}<>])+"
    tokens = (
        rf"{redirect}(?:{word_pattern})?|for\s*\(\([^\n]*?\)\)|"
        rf"[\n;&|(){{}}]|{word_pattern}"
    )
    for token in re.finditer(tokens, shell):
        word = token[0]
        if word in {"\n", ";", "&", "|", "(", ")", "{", "}"}:
            command = True
            command_options = False
            env_options = False
            env_operand = False
            redirect_operand = False
            continue
        if not command:
            continue
        if redirect_operand:
            redirect_operand = False
            continue
        if redirection := re.fullmatch(rf"{redirect}(.*)", word):
            redirect_operand = not redirection[1]
            continue
        word = re.sub(r"\\(.)", r"\1", word)
        if env_operand:
            env_operand = False
            if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", word):
                command = False
                env_options = False
            continue
        if env_options:
            if word == "--":
                env_options = False
                continue
            if word in {"-u", "--unset"}:
                env_operand = True
                continue
            if word in {"-i", "--ignore-environment"} or re.fullmatch(
                r"(?:-u|--unset=)[A-Za-z_][A-Za-z_0-9]*", word
            ):
                continue
            if word.startswith("-"):
                command = False
                env_options = False
                continue
            if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*=.*", word):
                continue
            env_options = False
        if command_options and word in {"-v", "-V"}:
            command = False
            continue
        if word == "command":
            command_options = True
        elif word == "env":
            env_options = True
        elif not word.startswith("-"):
            command_options = False
        arithmetic_for = re.match(r"for\s*\(\(", word) is not None
        if word in {"while", "until", "for", "select"} or arithmetic_for:
            depth += 1
            command = word in {"while", "until"} or arithmetic_for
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
    """Scan literal RUN/CMD/ENTRYPOINT shell commands and RUN heredocs."""
    # Custom Docker escape directives require manual review; only backslash is joined.
    sites: Counter[Site] = Counter()
    lines = iter(source.splitlines())
    for line in lines:
        if re.match(r"^[ \t]*#", line):
            continue
        while re.search(r"\\[ \t]*$", line):
            line = re.sub(r"\\[ \t]*$", " ", line)
            for continuation in lines:
                if not re.match(r"^[ \t]*#", continuation):
                    line += continuation
                    break
            else:
                break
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
