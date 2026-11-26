"""Find repeated waits in shell commands and shell-form Docker instructions."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from scripts.polling_guard.common import Site
from scripts.polling_guard.python import scan_python

#: Marks a quoted character in the guard reader's masked text.
QUOTED = "\x01"
#: Marks a quoted space, which is text rather than a word boundary.
QUOTED_SPACE = "\x02"
#: Marks an opaque parameter expansion, whose value is not read.
PARAM = "\x03"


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


def arithmetic_end(source: str, quoted_newlines: bool = False) -> int:
    """Find a simple arithmetic expansion's end, skipping nested commands."""
    offset, depth = 3, 2
    while offset < len(source) and depth:
        if source.startswith("$(", offset):
            if source.startswith("$((", offset):
                length = arithmetic_end(source[offset:], quoted_newlines)
            else:
                masked = mask_shell(source[offset:], quoted_newlines=quoted_newlines)
                end = shell_closing(masked, 1, "(", ")")
                length = end + 1
            offset += length
            continue
        if not escaped(source, offset):
            depth += (source[offset] == "(") - (source[offset] == ")")
        offset += 1
    return offset


def mask_parameter(
    source: str,
    *,
    words: bool = False,
    outer_double: bool = False,
    quoted_newlines: bool = False,
) -> tuple[str, int] | None:
    """Mask a parameter expansion's data while retaining command substitutions."""
    masked = ["\n" if char == "\n" else " " for char in source]
    if words:
        masked[0] = "_"
    offset, quote = 2, ""
    while offset < len(source):
        char = source[offset]
        if quoted_newlines and (quote or outer_double) and char == "\n":
            masked[offset] = QUOTED if not words else " "
        if char == "\\":
            if (
                quoted_newlines
                and source[offset + 1 : offset + 2] == "\n"
                and (quote or outer_double)
            ):
                masked[offset + 1] = " "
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
                source[offset:],
                words=words,
                outer_double=outer_double or quote == '"',
                quoted_newlines=quoted_newlines,
            )
            if nested is None:
                return None
            text, length = nested
            masked[offset : offset + length] = text
            offset += length
            continue
        if quote != "'" and source.startswith("$(", offset):
            if source.startswith("$((", offset):
                length = arithmetic_end(source[offset:], quoted_newlines)
                text = mask_shell(
                    source[offset : offset + length],
                    words=words,
                    quoted_newlines=quoted_newlines,
                )
            else:
                span = _substitution_end(source, offset)
                if span is None:
                    return None
                length = span - offset
                text = mask_shell(
                    source[offset : offset + length],
                    words=words,
                    quoted_newlines=quoted_newlines,
                )
            masked[offset : offset + length] = text[:length]
            offset += length
            continue
        if char == "}" and not quote:
            return "".join(masked[: offset + 1]), offset + 1
        offset += 1
    return None


def _substitution_end(source: str, offset: int) -> int | None:
    """The index just past the `)` closing the `$(` at `offset`, or None."""
    depth, index, quote = 1, offset + 2, ""
    while index < len(source):
        char = source[index]
        if char == "\\" and quote != "'":
            index += 2
            continue
        if quote:
            if char == quote:
                quote = ""
        elif char == "#" and (index == 0 or source[index - 1] in " \t\n;&|("):
            end = source.find("\n", index)
            index = len(source) if end == -1 else end
            continue
        elif char in {"'", '"'}:
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if not depth:
                return index + 1
        index += 1
    return None


def _plain_span(source: str, offset: int) -> int | None:
    """The quote closing the span at `offset` if its text is plain, else None."""
    quote = source[offset]
    index = offset + 1
    while index < len(source):
        char = source[index]
        if char in "\\$`\n;&|(){}<>":
            return None
        if char == quote:
            return index
        index += 1
    return None


def _odd_dollars(source: str, offset: int) -> bool:
    """Whether an odd number of unescaped `$` directly precede `offset`."""
    run = 0
    back = offset - 1
    while back >= 0 and source[back] == "$" and not escaped(source, back):
        run += 1
        back -= 1
    return run % 2 == 1


def mask_shell(
    source: str, *, words: bool = False, quoted_newlines: bool = False
) -> str:
    """Mask quoted data and comments, keeping substitutions and optional word slots."""
    # Backtick substitutions execute, but their grammar requires manual review.
    masked = ["\n" if char == "\n" else " " for char in source]
    quote = ""
    parentheses = 0
    contexts: list[tuple[str, int]] = []
    offset = 0
    while offset < len(source):
        char = source[offset]
        if (words or quoted_newlines) and quote and char == "\n":
            masked[offset] = " "
        if quote == "'":
            if char == quote:
                quote = ""
                if quoted_newlines and not words:
                    masked[offset] = char if char in "$`" else QUOTED
            elif quoted_newlines and not words:
                masked[offset] = char if char in "$`" else QUOTED
        elif char == "\\":
            if quoted_newlines and not words and quote:
                masked[offset : offset + 2] = [QUOTED, QUOTED]
            elif not quote and offset + 1 < len(source):
                masked[offset : offset + 2] = source[offset : offset + 2]
            elif (words or quoted_newlines) and source[offset + 1 : offset + 2] == "\n":
                masked[offset + 1] = " "
            offset += 2
            continue
        elif source.startswith("${", offset):
            parameter = mask_parameter(
                source[offset:],
                words=words,
                outer_double=quote == '"',
                quoted_newlines=quoted_newlines,
            )
            if parameter is not None:
                text, length = parameter
                if quoted_newlines and not words:
                    masked[offset : offset + length] = [PARAM] * length
                else:
                    masked[offset : offset + length] = text
                offset += length
                continue
        elif source.startswith("$((", offset) and not (
            quoted_newlines and quote == '"'
        ):
            end, depth = offset + 3, 2
            while end < len(source) and depth:
                if source.startswith("$(", end) and not source.startswith("$((", end):
                    nested = mask_shell(
                        source[end:], words=words, quoted_newlines=quoted_newlines
                    )
                    stop = shell_closing(nested, 1, "(", ")")
                    length = stop + 1
                    masked[end : end + length] = nested[:length]
                    end += length
                    continue
                depth += (source[end] == "(") - (source[end] == ")")
                end += 1
            offset = end
            continue
        elif source.startswith("$(", offset) and not (quoted_newlines and quote == '"'):
            masked[offset : offset + 2] = "$("
            contexts.append((quote, parentheses))
            quote, parentheses = "", 1
            offset += 2
            continue
        elif (
            not quote
            and source.startswith("$'", offset)
            and not _odd_dollars(source, offset)
        ):
            masked[offset] = "$"
            if words:
                masked[offset + 1] = "_"
            end = offset + 2
            while end < len(source):
                if source[end] == "\\":
                    end += 2
                    continue
                if source[end] == "'":
                    break
                end += 1
            for position in range(offset + 1, min(end + 1, len(source))):
                if quoted_newlines and not words:
                    masked[position] = (
                        source[position] if source[position] in "$`" else QUOTED
                    )
                elif source[position] == "\n":
                    masked[position] = " "
            offset = end + 1
            continue
        elif quote:
            if char == quote:
                quote = ""
                if quoted_newlines and not words:
                    masked[offset] = char if char in "$`" else QUOTED
            elif quoted_newlines and not words:
                masked[offset] = char if char in "$`" else QUOTED
        elif char in {"'", '"'}:
            if quoted_newlines and not words:
                close = _plain_span(source, offset)
                if close is not None:
                    masked[offset] = QUOTED
                    masked[close] = QUOTED
                    for position in range(offset + 1, close):
                        char = source[position]
                        masked[position] = QUOTED_SPACE if char.isspace() else char
                    offset = close + 1
                    continue
                masked[offset] = QUOTED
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


_ANSI_ESCAPES = {
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "?": "?",
}


def _ansi_c(word: str) -> str | None:
    """Decode a `$'...'` word's supported ANSI-C escapes, or None for one this
    reader cannot decode."""
    out: list[str] = []
    index = 0
    while index < len(word):
        char = word[index]
        if char != "\\":
            out.append(char)
            index += 1
            continue
        escape = word[index + 1] if index + 1 < len(word) else ""
        if escape in _ANSI_ESCAPES:
            out.append(_ANSI_ESCAPES[escape])
            index += 2
            continue
        if escape == "x":
            digits = re.match(r"[0-9A-Fa-f]{1,2}", word[index + 2 :])
            if not digits:
                return None
            value = int(digits[0], 16)
            if value == 0 or value > 0x7F:
                return None
            out.append(chr(value))
            index += 2 + len(digits[0])
            continue
        if escape in "01234567":
            digits = re.match(r"[0-7]{1,3}", word[index + 1 :])
            if not digits:
                return None
            value = int(digits[0], 8) & 0xFF
            if value == 0 or value > 0x7F:
                return None
            out.append(chr(value))
            index += 1 + len(digits[0])
            continue
        return None
    return "".join(out)


def _heredoc_delimiter(text: str) -> tuple[str, bool, bool] | None:
    """The delimiter word a line opens at `text`, whether it was quoted, and whether
    every `$'...'` segment's escapes decoded when its quote closed."""
    word: list[str] = []
    quoted = False
    readable = True
    ansi_start: int | None = None
    quote = ""
    offset = 0
    while offset < len(text) and text[offset] in " \t":
        offset += 1
    if text.startswith("\\\n", offset):
        return ("", True, False)
    while offset < len(text):
        char = text[offset]
        if quote:
            if quote == '"' and char == "\\" and offset + 1 < len(text):
                if text[offset + 1] in '$`"\\\n':
                    word.append(text[offset + 1])
                else:
                    word.append(text[offset : offset + 2])
                offset += 2
                continue
            if ansi_start is not None and char == "\\" and offset + 1 < len(text):
                word.append(char)
                word.append(text[offset + 1])
                offset += 2
                continue
            if char == quote:
                quote = ""
                if ansi_start is not None:
                    decoded = _ansi_c("".join(word[ansi_start:]))
                    if decoded is None:
                        readable = False
                    else:
                        word[ansi_start:] = list(decoded)
                    ansi_start = None
            else:
                word.append(char)
            offset += 1
            continue
        if char == "$" and text[offset + 1 : offset + 2] in {"'", '"'}:
            quoted = True
            quote = text[offset + 1]
            if quote == "'":
                ansi_start = len(word)
            offset += 2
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
    if not word and not quoted:
        return None
    return ("".join(word), quoted, readable)


def unreadable_heredocs(source: str) -> list[int]:
    """The 1-based lines whose here-document delimiter uses an escape this reader
    cannot decode; such a step needs a plain delimiter or manual review."""
    refusals: list[int] = []
    mask_heredocs(source, refusals)
    return sorted(set(refusals))


def heredoc_expansions(source: str) -> str:
    """Retain executable command substitutions in an unquoted here-document."""
    result = ["\n" if char == "\n" else " " for char in source]
    offset = 0
    while offset < len(source):
        if source[offset] == "\\":
            offset += 2
        elif source.startswith("$(", offset):
            masked = mask_shell(source[offset:])
            end = shell_closing(masked, 1, "(", ")")
            if end == len(masked):
                break
            result[offset : offset + end + 1] = masked[: end + 1]
            offset += end + 1
        else:
            offset += 1
    return "".join(result)


def mask_heredocs(source: str, refusals: list[int] | None = None) -> str:
    """Mask here-document data while retaining unquoted command substitutions; an
    unreadable delimiter is appended to `refusals` (1-based) and left unmasked."""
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
            if word and not word[2] and refusals is not None:
                refusals.append(index + 1)
            if word and word[2]:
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


# Substitutions, case patterns, [[ ... ]], arithmetic and a nested shell's -c string
# are not command positions: caps there need manual review, as the runbook says.
SHELL_KEYWORDS = {"if", "then", "elif", "else", "do", "while", "until", "!"}
SHELL_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
#: Marks a word that is a redirect operator, not a filename that spells one.
SHELL_OPERATOR = "\x04"


def shell_commands(source: str) -> list[list[str]]:
    """The words of each command at a step script's own command positions, split at
    lines, `;`, `&` and `|`, with quoted data and here-document bodies masked."""

    def first_word(words: list[str]) -> bool:
        """Whether no real command word has been read yet."""
        return all(
            SHELL_ASSIGNMENT.match(word) or word in SHELL_KEYWORDS for word in words
        )

    masked = mask_shell(mask_heredocs(source), quoted_newlines=True)
    commands: list[list[str]] = [[]]
    word: list[str] = []
    conditional = False
    escaped_word = False
    tail = ""
    index = 0
    while index < len(masked):
        char = masked[index]
        if char == "\\" and index + 1 < len(masked):
            if masked[index + 1] != "\n":
                word.append(masked[index + 1])
                escaped_word = True
                tail = ""
            index += 2
            continue
        if conditional:
            if char == "]" and masked.startswith("]]", index):
                word.append("]]")
                conditional = False
                index += 2
                continue
            word.append(char)
            index += 1
            continue
        if char == "(" and masked.startswith("((", index):
            word.append("((")
            tail = "("
            index += 2
            continue
        if char == "[" and masked.startswith("[[", index) and not word:
            word.append("[[")
            index += 2
            continue
        if char == "&" and (tail in {"<", ">"} or masked.startswith("&>", index)):
            word.append(char)
            tail = "&"
            index += 1
            continue
        if char == "(" and not word:
            if commands[-1]:
                commands.append([])
            tail = ""
            index += 1
            continue
        if char == "{" and not word and first_word(commands[-1]):
            after = masked[index + 1] if index + 1 < len(masked) else " "
            if after in " \t\n;&)":
                tail = ""
                index += 1
                continue
        if char == "}" and not word and first_word(commands[-1]):
            if commands[-1]:
                commands.append([])
            tail = ""
            index += 1
            continue
        if char.isspace():
            if word:
                text = "".join(word)
                word = []
                if text == "[[" and first_word(commands[-1]):
                    conditional = True
                else:
                    commands[-1].append(text)
                escaped_word = False
            if char == "\n" and commands[-1]:
                commands.append([])
            tail = ""
            index += 1
            continue
        if char in ";&|":
            if word:
                text = "".join(word)
                word = []
                if text == "[[" and first_word(commands[-1]):
                    conditional = True
                else:
                    commands[-1].append(text)
                escaped_word = False
            if commands[-1]:
                commands.append([])
            tail = ""
            index += 1
            continue
        if char in "<>" and masked.startswith(char + "(", index):
            word.append(char + "(")
            tail = "("
            index += 2
            continue
        if char in "<>":
            previous = commands[-1][-1] if commands[-1] else ""
            prefix = ""
            if word == ["&"] and not escaped_word:
                prefix, word = "&", []
            elif word and all(part.isdigit() for part in word) and not escaped_word:
                if previous.endswith((">&", "<&")):
                    text = "".join(word)
                    word = []
                    commands[-1].append(text)
                else:
                    prefix, word = "".join(word), []
            elif word:
                text = "".join(word)
                word = []
                if text == "[[" and first_word(commands[-1]):
                    conditional = True
                    continue
                commands[-1].append(text)
            escaped_word = False
            operator = [prefix, char]
            index += 1
            while index < len(masked) and masked[index] in "<>&|":
                operator.append(masked[index])
                index += 1
            text = "".join(operator)
            previous = commands[-1][-1] if commands[-1] else ""
            if not prefix and previous.startswith(SHELL_OPERATOR):
                commands[-1][-1] = previous + text
            else:
                commands[-1].append(SHELL_OPERATOR + text)
            tail = text[-1]
            continue
        word.append(char)
        tail = char
        index += 1
    if word:
        text = "".join(word)
        if text == "[[" and first_word(commands[-1]):
            conditional = True
        else:
            commands[-1].append(text)
    return [command for command in commands if command]
