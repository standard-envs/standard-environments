"""Find repeated waits in shell commands and shell-form Docker instructions."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from scripts.polling_guard.common import Site
from scripts.polling_guard.python import scan_python


def escaped(source: str, offset: int) -> bool:
    """Return whether a character has an odd number of preceding backslashes."""
    start = offset
    while start and source[start - 1] == "\\":
        start -= 1
    return (offset - start) % 2 == 1


def shell_closing(source: str, start: int, left: str, right: str) -> int:
    """Find a matching unescaped delimiter in already masked shell text."""
    depth = 0
    for offset in range(start, len(source)):
        if escaped(source, offset):
            continue
        if source[offset] == left:
            depth += 1
        elif source[offset] == right:
            depth -= 1
            if not depth:
                return offset
    return len(source)


def arithmetic_end(source: str) -> int:
    """Find a simple arithmetic expansion's end, skipping nested commands."""
    offset, depth = 3, 2
    while offset < len(source) and depth:
        if source.startswith("$(", offset):
            if source.startswith("$((", offset):
                length = arithmetic_end(source[offset:])
            else:
                masked = mask_shell(source[offset:])
                end = shell_closing(masked, 1, "(", ")")
                length = end + 1
            offset += length
            continue
        if not escaped(source, offset):
            depth += (source[offset] == "(") - (source[offset] == ")")
        offset += 1
    return offset


def mask_parameter(
    source: str, *, words: bool = False, outer_double: bool = False
) -> tuple[str, int] | None:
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
        if char in {"'", '"'} and not (char == "'" and outer_double and not quote):
            if not quote:
                quote = char
            elif quote == char:
                quote = ""
            offset += 1
            continue
        if quote != "'" and source.startswith("${", offset):
            nested = mask_parameter(
                source[offset:], words=words, outer_double=outer_double or quote == '"'
            )
            if nested is None:
                return None
            text, length = nested
            masked[offset : offset + length] = text
            offset += length
            continue
        if quote != "'" and source.startswith("$(", offset):
            if source.startswith("$((", offset):
                length = arithmetic_end(source[offset:])
                text = mask_shell(source[offset : offset + length], words=words)
            else:
                text = mask_shell(source[offset:], words=words)
                end = shell_closing(text, 1, "(", ")")
                if end == len(text):
                    return None
                length = end + 1
            masked[offset : offset + length] = text[:length]
            offset += length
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
            parameter = mask_parameter(
                source[offset:], words=words, outer_double=quote == '"'
            )
            if parameter is not None:
                text, length = parameter
                masked[offset : offset + length] = text
                offset += length
                continue
        elif source.startswith("$((", offset):
            end, depth = offset + 3, 2
            while end < len(source) and depth:
                if source.startswith("$(", end) and not source.startswith("$((", end):
                    nested = mask_shell(source[end:], words=words)
                    stop = shell_closing(nested, 1, "(", ")")
                    length = stop + 1
                    masked[end : end + length] = nested[:length]
                    end += length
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


def _heredoc_delimiter(text: str) -> tuple[str, bool] | None:
    """The delimiter word a line opens at `text`, and whether it was quoted."""
    word: list[str] = []
    quoted = False
    quote = ""
    offset = 0
    while offset < len(text) and text[offset] in " \t":
        offset += 1
    while offset < len(text):
        char = text[offset]
        if quote:
            if (
                char == "\\"
                and quote == '"'
                and offset + 1 < len(text)
                and text[offset + 1] in '$`"\\\n'
            ):
                word.append(text[offset + 1])
                offset += 2
                continue
            if char == "\\" and quote == '"' and offset + 1 < len(text):
                word.append(text[offset : offset + 2])
                offset += 2
                continue
            if char == quote:
                quote = ""
            else:
                word.append(char)
            offset += 1
            continue
        if char in "'\"":
            quote = char
            quoted = True
            offset += 1
            continue
        if char in " \t\r\n;&|<>()":
            break
        if char == "\\":
            quoted = True
            offset += 1
            if offset < len(text):
                word.append(text[offset])
                offset += 1
            continue
        word.append(char)
        offset += 1
    return ("".join(word), quoted) if word or quoted else None


def heredoc_expansions(source: str) -> str:
    """Retain executable command substitutions in an unquoted here-document."""
    result = ["\n" if char == "\n" else " " for char in source]
    offset = 0
    while offset < len(source):
        if source[offset] == "\\":
            offset += 2
        elif source.startswith("$((", offset):
            end = arithmetic_end(source[offset:]) + offset
            result[offset:end] = source[offset:end]
            offset = end
        elif source.startswith("$(", offset):
            masked = mask_shell(source[offset:])
            end = shell_closing(masked, 1, "(", ")")
            if end == len(masked):
                break
            result[offset : offset + end + 1] = source[offset : offset + end + 1]
            offset += end + 1
        elif source[offset] == "`":
            end = source.find("`", offset + 1)
            if end < 0:
                break
            result[offset : end + 1] = source[offset : end + 1]
            offset = end + 1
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
        visible = mask_shell("".join(result))
        line_start = len(visible) - len(line)
        arithmetic: list[tuple[int, int]] = []
        for opening in re.finditer(r"\(\(", visible):
            if escaped(visible, opening.start()):
                continue
            if arithmetic and opening.start() < arithmetic[-1][1]:
                continue
            end = shell_closing(visible, opening.start(), "(", ")")
            arithmetic.append((opening.start(), end + 1))
        for match in re.compile(r"(?<!<)<<-?(?!<)").finditer(visible, line_start):
            if escaped(visible, match.start()):
                continue
            if any(start <= match.start() < end for start, end in arithmetic):
                continue
            word = _heredoc_delimiter(line[match.end() - line_start :])
            if word:
                prefix = visible[line_start : match.start()]
                start = max(prefix.rfind(char) for char in ";&|") + 1
                executable = bool(
                    re.fullmatch(
                        r"[ \t]*(?:/[^\s]*/)?(?:ba)?sh"
                        r"(?:[ \t]+-[abefhkmptuvxsBCEHPT]+)*"
                        r"(?:[ \t]+--)?[ \t]*",
                        line[start : match.start() - line_start],
                    )
                )
                pending.append(
                    (
                        word[0],
                        word[1],
                        match[0].endswith("-"),
                        executable,
                    )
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
        end = shell_closing(shell, start, "{", "}")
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
    case_states: list[str] = []
    redirect = r"(?:&>>?|[0-9]*(?:>>|<<-?|<>|>\||<&|>&|[<>]))"
    word_pattern = r"(?:\\[^\n]|[^\s;&|(){}<>])+"
    tokens = (
        rf"{redirect}(?:{word_pattern})?|;;&|;;|;&|for\s*\(\([^\n]*?\)\)|"
        rf"[\n;&|(){{}}]|{word_pattern}"
    )
    for token in re.finditer(tokens, shell):
        word = token[0]
        if case_states and case_states[-1] == "subject":
            if word == "in":
                case_states[-1] = "pattern"
            continue
        if case_states and case_states[-1] == "pattern":
            if word == ")":
                case_states[-1] = "body"
                command = True
            elif word == "esac":
                case_states.pop()
                command = False
            continue
        if case_states and word in {";;", ";&", ";;&"}:
            case_states[-1] = "pattern"
            command = True
            continue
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
            if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*\+?=.*", word):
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
        if word == "case":
            case_states.append("subject")
            command = False
            continue
        if word == "esac" and case_states:
            case_states.pop()
            command = False
            continue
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
            or bool(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*\+?=.*", word))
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


def python_sites(path: str, source: str) -> Counter[Site]:
    """Count Python candidates plus shell loops in its non-docstring strings."""
    scan = scan_python(path, source)
    sites = Counter(scan.sites)
    for owner, literal in scan.shell_literals:
        sites.update(shell_sites(path, literal, owner))
    return sites


SHELL_KEYWORDS = {"if", "then", "elif", "else", "do", "while", "until", "!"}
SHELL_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _closing(script: str, opener: int, close: str) -> int:
    """The index of the `close` that ends the group opened at `opener`."""
    depth = 1
    quote = ""
    text: list[str] = []
    in_case = False
    in_pattern = False
    index = opener + 1

    def end_word(word: str) -> None:
        """Read a closing word for the case state."""
        nonlocal in_case, in_pattern
        if word == "case":
            in_case = True
        elif word == "in" and in_case:
            in_pattern = True
        elif word == "esac":
            in_case = False

    while index < len(script):
        char = script[index]
        if char == "\\":
            text.append(script[index + 1 : index + 2])
            index += 2
            continue
        if quote:
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in "'\"":
            quote = char
            index += 1
            continue
        if char == "#" and not text:
            newline = script.find("\n", index)
            index = len(script) if newline < 0 else newline
            continue
        if char.isspace() or char in ";&|":
            end_word("".join(text))
            text = []
            index += 1
            continue
        if char == close:
            if close == ")" and in_pattern:
                in_pattern = False
                text = []
                index += 1
                continue
            depth -= 1
            if depth == 0:
                return index
            text = []
            index += 1
            continue
        if char == script[opener]:
            depth += 1
            text = []
            index += 1
            continue
        text.append(char)
        index += 1
    return len(script)


def _parameter_commands(text: str, *, quoted: bool = False) -> list[list[str]]:
    """The commands a text runs through the substitutions it contains; inside a
    double-quoted expansion, single quotes are literal and a substitution still runs."""
    commands: list[list[str]] = []
    index = 0
    single = False
    double = False
    while index < len(text):
        char = text[index]
        if char == "\\" and not single:
            index += 2
            continue
        if char == "'" and not quoted and not double:
            single = not single
            index += 1
            continue
        if char == '"' and not quoted and not single:
            double = not double
            index += 1
            continue
        if single:
            index += 1
            continue
        if text.startswith("$(", index):
            end = _closing(text, index + 1, ")")
            commands.extend(shell_commands(text[index + 2 : end]))
            index = end + 1
            continue
        if text[index] == "`":
            end = text.find("`", index + 1)
            end = len(text) if end < 0 else end
            commands.extend(shell_commands(text[index + 1 : end]))
            index = end + 1
            continue
        index += 1
    return commands


def shell_commands(source: str) -> list[list[str]]:
    """The words of each command a shell script runs: here-document bodies masked,
    quoting, comments, continuations and substitutions read, the operators split."""
    script = mask_heredocs(source)
    commands: list[list[str]] = [[]]
    substitutions: list[list[str]] = []
    word: list[str] = []
    quote = ""
    tail = ""
    case_depth = 0
    case_pattern = False
    case_subject = False
    conditional = False
    started = False
    array_depth = 0
    glob_depth = 0
    index = 0

    def opens_case() -> bool:
        """Whether `case` is the first real word of the command being built."""
        return all(
            SHELL_ASSIGNMENT.match(earlier) or earlier in SHELL_KEYWORDS
            for earlier in commands[-1]
        )

    def end_word() -> None:
        """Add the buffered word to the command being built."""
        nonlocal case_depth, case_pattern, case_subject, conditional, started, word
        if not word and not started:
            return
        text = "".join(word)
        word = []
        started = False
        if text == "esac" and not commands[-1]:
            case_depth = max(0, case_depth - 1)
            case_pattern = False
            case_subject = False
            return
        if array_depth or case_pattern:
            return
        if text == "case" and opens_case():
            case_depth += 1
            case_subject = True
        elif text == "in" and case_subject:
            case_pattern = True
            case_subject = False
            return
        elif text == "[[" and not commands[-1]:
            conditional = True
        elif text == "]]":
            conditional = False
        commands[-1].append(text)

    while index < len(script):
        char = script[index]
        if quote == "'":
            if char == "'":
                quote = ""
            else:
                word.append(char)
                tail = ""
            index += 1
            continue
        if char == "\\":
            if not script.startswith("\\\n", index):
                word.append(script[index + 1 : index + 2])
                tail = ""
            index += 2
            continue
        if char == '"':
            quote = "" if quote else '"'
            started = True
            tail = ""
            index += 1
            continue
        if char == "'" and not quote:
            quote = "'"
            started = True
            tail = ""
            index += 1
            continue
        if script.startswith("$((", index):
            end = _closing(script, index + 1, ")")
            substitutions.extend(
                _parameter_commands(script[index + 3 : end], quoted=quote == '"')
            )
            index = end + 1
            continue
        if script.startswith("$(", index):
            end = _closing(script, index + 1, ")")
            substitutions.extend(shell_commands(script[index + 2 : end]))
            word.append("?")
            index = end + 1
            continue
        if script.startswith("${", index):
            end = _closing(script, index + 1, "}")
            word.append(script[index : end + 1])
            substitutions.extend(
                _parameter_commands(script[index + 2 : end], quoted=quote == '"')
            )
            tail = ""
            index = end + 1
            continue
        if char == "`":
            end = script.find("`", index + 1)
            end = len(script) if end < 0 else end
            substitutions.extend(shell_commands(script[index + 1 : end]))
            word.append("?")
            index = end + 1
            continue
        if not quote:
            if glob_depth:
                word.append(char)
                glob_depth += (char == "(") - (char == ")")
                index += 1
                continue
            if char == "#" and not word:
                newline = script.find("\n", index)
                index = len(script) if newline < 0 else newline
                continue
            if char == "|" and case_pattern:
                word = []
                index += 1
                continue
            if char == ")":
                if array_depth:
                    array_depth -= 1
                    word = []
                    index += 1
                    continue
                if case_pattern:
                    word = []
                    started = False
                    commands[-1] = []
                    case_pattern = False
                    index += 1
                    continue
                end_word()
                if commands[-1]:
                    commands.append([])
                tail = ""
                index += 1
                continue
            if script.startswith("((", index) and not word:
                end = _closing(script, index, ")")
                substitutions.extend(_parameter_commands(script[index + 2 : end]))
                index = end + 1
                continue
            if char == "(":
                if word and word[-1] in "@*+?":
                    word.append(char)
                    glob_depth = 1
                    tail = char
                    index += 1
                    continue
                if array_depth or "".join(word).endswith("="):
                    end_word()
                    array_depth += 1
                    word = []
                    tail = ""
                    index += 1
                    continue
                end_word()
                if commands[-1]:
                    commands.append([])
                tail = ""
                index += 1
                continue
            if char in "{}" and not word:
                after = script[index + 1] if index + 1 < len(script) else " "
                if after not in " \t\n;&|)":
                    word.append(char)
                    tail = char
                    index += 1
                    continue
                if commands[-1]:
                    commands.append([])
                tail = ""
                index += 1
                continue
            if conditional and char in "&|();":
                word.append(char)
                tail = char
                index += 1
                continue
            if char == "&" and (tail in {"<", ">"} or script.startswith("&>", index)):
                word.append(char)
                tail = "&"
                index += 1
                continue
            if char.isspace() or char in ";&|":
                if case_depth and (
                    (char == ";" and index and script[index - 1] == ";")
                    or (char == "&" and index and script[index - 1] == ";")
                ):
                    case_pattern = True
                end_word()
                if (char in ";&|" or char == "\n") and commands[-1]:
                    commands.append([])
                tail = ""
                index += 1
                continue
        word.append(char)
        tail = char if not quote else ""
        index += 1
    end_word()
    return [command for command in commands + substitutions if command]
