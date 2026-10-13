"""Tool and shell-program counts, matching the browser's `tool-activity.ts` contract."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

#: Shell tools by recorded tool name, with the argument that holds the command line.
SHELL_TOOLS = {
    "Bash": "command",
    "bash": "command",
    "bash_command": "command",
    "shell": "command",
    "exec_command": "cmd",
    "run_shell_command": "command",
}
#: Code-mode wrappers whose argument is a script calling `tools.<name>({...})`, such as Codex `exec`.
CODE_MODE_TOOLS = {"exec": "input"}
#: Words that only launch another command: options taking a separate value, and positional words before it.
WRAPPERS: dict[str, tuple[frozenset[str], int]] = {
    "sudo": (frozenset({"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T"}), 0),
    "timeout": (frozenset({"-k", "-s", "--kill-after", "--signal"}), 1),
    "env": (frozenset({"-u", "-C", "-S", "--unset", "--chdir", "--split-string"}), 0),
    "nice": (frozenset({"-n", "--adjustment"}), 0),
    "exec": (frozenset({"-a"}), 0),
    "time": (frozenset({"-f", "-o", "--format", "--output"}), 0),
    "nohup": (frozenset(), 0),
    "command": (frozenset(), 0),
}
CONTEXT = {"cd", "export", "set", "source", "."}
#: Control words that open or close a clause holding no command; that clause is skipped.
CLAUSES = {"for", "case", "select", "done", "fi", "esac", "}"}
#: Control words placed before a command; the command after them is the program.
KEYWORDS = {"do", "then", "else", "elif", "if", "while", "until", "!", "{"}
INNER_CALL = re.compile(r"tools\.([A-Za-z_]\w*)\s*\(")


def literal(source: str, start: int) -> tuple[str | list[str], int] | None:
    """Read a JS string, or an array of strings, at `start`; no recursion, so nesting cannot exhaust the stack."""
    if start >= len(source) or source[start] != "[":
        return string_literal(source, start)
    items: list[str] = []
    i = start + 1
    while i < len(source):
        while i < len(source) and source[i] in " \t\r\n,":
            i += 1
        if i < len(source) and source[i] == "]":
            return items, i + 1
        item = string_literal(source, i)
        if item is None:
            return None
        items.append(item[0])
        i = item[1]
    return None


def string_literal(source: str, start: int) -> tuple[str, int] | None:
    """Read one quoted JS string at `start`, returning its unescaped value and the index after it."""
    if start >= len(source) or source[start] not in "\"'`":
        return None
    opening = source[start]
    text = []
    i = start + 1
    while i < len(source):
        char = source[i]
        if char == "\\":
            i += 1
            following = source[i] if i < len(source) else ""
            text.append({"n": "\n", "t": "\t"}.get(following, following))
        elif char == opening:
            return "".join(text), i + 1
        else:
            text.append(char)
        i += 1
    return None


def inner_calls(script: str) -> list[tuple[str, int]]:
    """`tools.<name>(` calls in a code-mode script, skipping text inside string literals."""
    calls: list[tuple[str, int]] = []
    i = 0
    while i < len(script):
        if script[i] in "\"'`":
            quoted = string_literal(script, i)
            if quoted is None:
                break
            i = quoted[1]
            continue
        match = INNER_CALL.match(script, i) if i == 0 or not (script[i - 1].isalnum() or script[i - 1] == "_") else None
        if match:
            calls.append((match.group(1), i))
            i = match.end()
        else:
            i += 1
    return calls


def command_line(value: Any) -> str | None:
    """Turn an argv array into the command line a shell would run."""
    if isinstance(value, str):
        return value
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None
    if len(value) >= 3 and re.fullmatch(r"(?:ba|z)?sh", value[0].split("/")[-1]) and re.fullmatch(r"-\w*c", value[1]):
        return value[2]
    return " ".join(value)


def shell_program(line: str) -> str | None:
    """The program a command line runs, skipping context-only steps such as `cd`."""
    programs = []
    for segment in re.split(r"&&|\|\||[;|\n]", line):
        words = segment.split()
        if words and words[0] in CLAUSES:
            continue
        i = 0
        while i < len(words):
            if re.match(r"\w+=", words[i]) or words[i] in KEYWORDS:
                i += 1
                continue
            if words[i] not in WRAPPERS:
                break
            valued, positional = WRAPPERS[words[i]]
            i += 1
            while i < len(words) and words[i].startswith("-"):
                i += 2 if words[i] in valued else 1
            i += positional
        word = re.sub(r"""^["'(]+|["')]+$""", "", words[i]) if i < len(words) else ""
        if word:
            programs.append(word.split("/")[-1])
    return next((p for p in programs if p not in CONTEXT), programs[0] if programs else None)


def usage(calls: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Count recorded tools and shell programs; code-mode wrappers count the tools they call."""
    tools: Counter[str] = Counter()
    commands: Counter[str] = Counter()

    def count(name: str, line: str | None) -> None:
        """Record one tool call and, for a shell tool, its program."""
        tools[name] += 1
        program = shell_program(line) if line is not None else None
        if program:
            commands[program] += 1

    for call in calls:
        raw_name, raw_args = call.get("function_name"), call.get("arguments")
        name = raw_name if isinstance(raw_name, str) else "unknown"
        args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
        raw_script = args.get(CODE_MODE_TOOLS[name]) if name in CODE_MODE_TOOLS else None
        script = raw_script if isinstance(raw_script, str) else ""
        inner = inner_calls(script)
        if not inner:
            count(name, command_line(args.get(SHELL_TOOLS[name])) if name in SHELL_TOOLS else None)
            continue
        for index, (tool, start) in enumerate(inner):
            end = inner[index + 1][1] if index + 1 < len(inner) else len(script)
            body = script[start:end]
            key = SHELL_TOOLS.get(tool)
            found = re.search(rf"[\"']?\b{key}[\"']?\s*:\s*", body) if key else None
            value = literal(body, found.end()) if found else None
            count(tool, command_line(value[0]) if value else None)
    return {"tools": dict(tools), "commands": dict(commands)}
