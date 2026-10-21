"""Count tool and shell program usage without retaining argument bodies."""

import re
from collections import Counter
from typing import Any

MAX_TOOL_KEY_BYTES = 256
MAX_TOOL_MAP_ENTRIES = 1024


class TraceProjectionLimitExceeded(ValueError):
    """A trace exceeds chart limits; retained evidence remains intact."""


def bounded_key(value: str) -> str:
    """Reject oversized or invalid UTF-8 keys before adding them to a chart map."""
    if len(value) > MAX_TOOL_KEY_BYTES:
        raise TraceProjectionLimitExceeded("projection_limit")
    try:
        encoded_size = len(value.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise TraceProjectionLimitExceeded("projection_limit") from error
    if encoded_size > MAX_TOOL_KEY_BYTES:
        raise TraceProjectionLimitExceeded("projection_limit")
    return value


def count_key(counts: Counter[str], key: str) -> None:
    """Count a tool only when its full key and map fit chart limits."""
    bounded_key(key)
    if key not in counts and len(counts) >= MAX_TOOL_MAP_ENTRIES:
        raise TraceProjectionLimitExceeded("projection_limit")
    counts[key] += 1


TOOL_CALL = re.compile(r"tools\.([A-Za-z_]\w*)\s*\(")
SHELL_TOOLS = {
    "Bash": "command",
    "bash": "command",
    "bash_command": "keystrokes",
    "shell": "command",
    "exec_command": "cmd",
    "run_shell_command": "command",
    "run_terminal_command": "command",
    "run_command": "CommandLine",
}
#: Per harness (Trial.agent_name), the tool names of each class. A name with no row
#: counts as "other" and `score-projection-check` lists it as a data gap.
TOOL_CLASS_NAMES = ("read", "search", "edit", "run", "other")
_TOOL_CLASS_ROWS: dict[str, dict[str, tuple[str, ...]]] = {
    "antigravity-cli": {
        "read": ("view_file",),
        "search": ("grep_search", "list_dir", "find_by_name"),
        "edit": ("write_to_file", "replace_file_content", "multi_replace_file_content"),
        "run": ("run_command",),
    },
    "claude-code": {
        "read": ("Read",),
        "search": ("Grep", "Glob", "LS"),
        "edit": ("Edit", "MultiEdit", "Write", "NotebookEdit"),
        "run": ("Bash", "bash", "BashOutput", "KillShell"),
        "other": ("Task", "TodoWrite", "WebFetch", "WebSearch", "ExitPlanMode"),
    },
    "codex": {
        "edit": ("apply_patch",),
        "run": ("exec_command", "shell", "local_shell", "exec"),
        "other": ("update_plan", "view_image", "write_stdin"),
    },
    "gemini-cli": {
        "read": ("read_file", "read_many_files"),
        "search": ("list_directory", "glob", "grep", "search_file_content"),
        "edit": ("write_file", "replace"),
        "run": ("run_shell_command",),
        "other": ("web_fetch", "google_web_search", "save_memory", "write_todos"),
    },
    "goose": {
        "edit": ("write", "edit"),
        "run": ("shell",),
    },
    "grok-build": {
        "read": ("read_file",),
        "search": ("grep", "list_dir"),
        "edit": ("write", "search_replace"),
        "run": ("run_terminal_command",),
    },
    "opencode": {
        "read": ("read",),
        "search": ("grep", "glob", "list"),
        "edit": ("edit", "write", "patch", "multiedit", "apply_patch"),
        "run": ("bash",),
        "other": ("task", "todowrite", "todoread", "webfetch"),
    },
    "terminus-2": {"run": ("bash_command",)},
    "trae-agent": {
        "edit": ("str_replace_based_edit_tool",),
        "run": ("bash",),
    },
}
TOOL_CLASSES: dict[tuple[str, str], str] = {
    (harness, name): tool_class_name
    for harness, classes in _TOOL_CLASS_ROWS.items()
    for tool_class_name, names in classes.items()
    for name in names
}


#: Shell programs that only read or search, for every harness: a `cat` through a run
#: tool is a read. Programs that can also write (sed, awk, git) stay runs.
COMMAND_CLASSES: dict[str, str] = {
    **dict.fromkeys(("cat", "head", "tail", "less", "more", "bat", "nl"), "read"),
    **dict.fromkeys(
        ("rg", "grep", "egrep", "fgrep", "find", "fd", "ls", "tree"), "search"
    ),
}


def tool_class(harness: str | None, name: str) -> str:
    """The class of one tool under one harness; a name with no row is "other"."""
    return TOOL_CLASSES.get((harness or "", name), "other")


def has_tool_classes(harness: str | None) -> bool:
    """Whether any `TOOL_CLASSES` row names this harness's tools."""
    return (harness or "") in _TOOL_CLASS_ROWS


WRAPPERS = {
    "sudo": (["-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T"], 0),
    "timeout": (["-k", "-s", "--kill-after", "--signal"], 1),
    "env": (["-u", "-C", "-S", "--unset", "--chdir", "--split-string"], 0),
    "nice": (["-n", "--adjustment"], 0),
    "exec": (["-a"], 0),
    "time": (["-f", "-o", "--format", "--output"], 0),
    "nohup": ([], 0),
    "command": ([], 0),
}


def string_literal(source: str, start: int) -> tuple[str, int] | None:
    """Read a quoted JS string without evaluating code."""
    if start >= len(source) or source[start] not in "\"'`":
        return None
    quote, text, i = source[start], "", start + 1
    while i < len(source):
        char = source[i]
        if char == "\\":
            i += 1
            char = source[i : i + 1]
            text += {"n": "\n", "t": "\t"}.get(char, char)
        elif char == quote:
            return text, i + 1
        else:
            text += char
        i += 1
    return None


def literal(source: str, start: int) -> str | list[str] | None:
    """Read a string or flat argv literal without recursion."""
    if source[start : start + 1] != "[":
        found = string_literal(source, start)
        return found[0] if found else None
    items: list[str] = []
    i = start + 1
    while i < len(source):
        while i < len(source) and (source[i].isspace() or source[i] == ","):
            i += 1
        if source[i : i + 1] == "]":
            return items
        found = string_literal(source, i)
        if not found:
            return None
        value, i = found
        items.append(value)
    return None


def command_line(value: Any) -> str | None:
    """Unwrap shell argv exactly as the existing chart extractor does."""
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        if (
            len(value) >= 3
            and re.fullmatch(r"(?:ba|z)?sh", value[0].split("/")[-1])
            and re.fullmatch(r"-\w*c", value[1])
        ):
            return value[2]
        return " ".join(value)
    return None


def shell_program(line: str) -> str | None:
    """Find the first non-context program across shell clauses and launch wrappers."""
    programs = []
    for segment in re.split(r"&&|\|\||[;|\n]", line):
        words, i = segment.split(), 0
        if not words or words[0] in {
            "for",
            "case",
            "select",
            "done",
            "fi",
            "esac",
            "}",
        }:
            continue
        while i < len(words):
            if re.match(r"\w+=", words[i]) or words[i] in {
                "do",
                "then",
                "else",
                "elif",
                "if",
                "while",
                "until",
                "!",
                "{",
            }:
                i += 1
                continue
            wrapper = WRAPPERS.get(words[i])
            if wrapper is None:
                break
            valued, positional = wrapper
            i += 1
            while i < len(words) and words[i].startswith("-"):
                i += 2 if words[i] in valued else 1
            i += positional
        if i < len(words):
            programs.append(words[i].strip("\"'()").split("/")[-1])
    return next(
        (p for p in programs if p not in {"cd", "export", "set", "source", "."}),
        programs[0] if programs else None,
    )


def inner_calls(script: str) -> list[tuple[str, int]]:
    """Find code-mode tool invocations while skipping quoted text."""
    result, i = [], 0
    while i < len(script):
        if script[i] in "\"'`":
            quoted = string_literal(script, i)
            if not quoted:
                break
            i = quoted[1]
            continue
        match = (
            TOOL_CALL.match(script, i)
            if i == 0 or not re.match(r"\w", script[i - 1])
            else None
        )
        if match:
            if match.end(1) - match.start(1) > MAX_TOOL_KEY_BYTES:
                raise TraceProjectionLimitExceeded("projection_limit")
            result.append((bounded_key(match[1]), i))
            i += len(match[0])
        else:
            i += 1
    return result


def _entries(calls: list[dict[str, Any]]) -> list[tuple[str, str | None]]:
    """Each original or code-mode inner tool call with its shell line, if any."""
    entries: list[tuple[str, str | None]] = []
    for call in calls:
        name = bounded_key(str(call.get("function_name", "unknown")))
        raw_args = call.get("arguments")
        args = raw_args if isinstance(raw_args, dict) else {}
        raw_script = args.get("input") if name == "exec" else None
        script = raw_script if isinstance(raw_script, str) else ""
        inner = inner_calls(script)
        for i, (tool, at) in enumerate(inner):
            body = script[at : inner[i + 1][1] if i + 1 < len(inner) else len(script)]
            field = SHELL_TOOLS.get(tool)
            match = (
                re.search(r"[\"']?\b" + field + r"[\"']?\s*:\s*", body)
                if field
                else None
            )
            entries.append(
                (tool, command_line(literal(body, match.end())) if match else None)
            )
        if not inner:
            entries.append((name, command_line(args.get(SHELL_TOOLS.get(name, "")))))
    return entries


def tool_usage(calls: list[dict[str, Any]]) -> tuple[dict[str, int], dict[str, int]]:
    """Count original tools or code-mode inner tools and their shell programs."""
    tools: Counter[str] = Counter()
    commands: Counter[str] = Counter()
    for tool, line in _entries(calls):
        count_key(tools, tool)
        program = shell_program(line) if line is not None else None
        if program:
            count_key(commands, program)
    return dict(tools), dict(commands)


#: Output redirections that write no file: to /dev/null or onto another descriptor.
_HARMLESS_REDIRECT = re.compile(r"(?<!\d)\d*>>?\s*(?:/dev/null(?![^\s;&|)])|&\s*\d+)")
#: Per searching program, the flags that make it write files or run other commands.
_WRITING_FLAGS: dict[str, frozenset[str]] = {
    "find": frozenset(
        ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0")
        + ("-fprintf", "-fls")
    ),
    "fd": frozenset(("-x", "-X", "--exec", "--exec-batch")),
    "tree": frozenset(("-o",)),
    "rg": frozenset(("--pre",)),
}
#: A lone `&` starts a command the program split misses, so the call stays a run.
#: Substitutions (`$(…)`, backticks, `<(…)`) also run commands the split misses.
_HIDDEN_COMMAND = re.compile(r"(?<![&>|])&(?![&>])|\$\(|`|<\(")


def shell_class(line: str) -> str | None:
    """ "read" or "search" when every program in the line only reads or searches and
    nothing redirects into a file; otherwise None, and the call stays a run."""
    if ">" in _HARMLESS_REDIRECT.sub("", line) or _HIDDEN_COMMAND.search(line):
        return None
    programs = []
    for segment in re.split(r"&&|\|\||[;|\n]", line):
        program = shell_program(segment)
        flags = _WRITING_FLAGS.get(program or "", frozenset())
        if any(word.split("=")[0] in flags for word in segment.split()):
            return None
        if program and program not in {"cd", "export", "set"}:
            programs.append(program)
    classes = [COMMAND_CLASSES.get(program) for program in programs]
    if not classes or None in classes:
        return None
    return "search" if "search" in classes else "read"


def shell_classes(calls: list[dict[str, Any]]) -> dict[str, int]:
    """Shell calls that only read or search, by class, for tool-class shares."""
    counts: Counter[str] = Counter()
    for _tool, line in _entries(calls):
        if line is not None and (cls := shell_class(line)) is not None:
            counts[cls] += 1
    return dict(counts)
