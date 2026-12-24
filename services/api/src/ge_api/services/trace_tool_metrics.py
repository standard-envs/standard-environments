"""Count tool and shell program usage without retaining argument bodies."""

import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from ge_cli_core.claude_code_projection import MISSING_RESULT_KEY
from ge_core.pinned_clis import pinned_cli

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
SHELL_TOOL_FIELDS = {("kiro-cli", "run_command"): "command"}
#: Per harness (Trial.agent_name), the tool names of each class. A name with no row
#: counts as "other" and `score-projection-check` lists it as a data gap.
TOOL_CLASS_NAMES = ("read", "search", "edit", "run", "other")
_TOOL_CLASS_ROWS: dict[str, dict[str, tuple[str, ...]]] = {
    # The file tools after `view_file` are the 2026 agy names: 768, 473 and 144 trials
    # called them on production (2026-11-04), which had counted Argon's reads as other.
    "antigravity-cli": {
        "read": ("view_file", "read_file"),
        "search": ("grep_search", "list_dir", "find_by_name"),
        "edit": (
            "write_to_file",
            "replace_file_content",
            "multi_replace_file_content",
            "write_file",
            "edit_file",
        ),
        "run": ("run_command",),
        "other": (
            "manage_task",
            "call_mcp_tool",
            "search_web",
            "schedule",
            "invoke_subagent",
        ),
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
        "other": (
            "update_plan",
            "update_goal",
            "view_image",
            "write_stdin",
            "web__run",
        ),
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
        "run": (
            "run_terminal_command",
            "get_command_or_subagent_output",
            "kill_command_or_subagent",
        ),
        "other": ("search_tool", "use_tool", "todo_write"),
    },
    "opencode": {
        "read": ("read",),
        "search": ("grep", "glob", "list"),
        "edit": ("edit", "write", "patch", "multiedit", "apply_patch"),
        "run": ("bash",),
        "other": ("task", "todowrite", "todoread", "webfetch"),
    },
    "opencode-v2": {"read": ("read",), "run": ("shell",), "other": ("webfetch",)},
    "kiro-cli": {"edit": ("fs_write",), "run": ("run_command",)},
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
#: tool is a read. Programs that can also write (awk, git, most sed) stay runs.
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


#: Words that close a compound command, and all that open or close one; no program
#: runs in their own clause.
_CLOSING_WORDS = {"done", "fi", "esac", "}"}
_CLAUSE_WORDS = {"for", "case", "select", *_CLOSING_WORDS}
#: Words a program may follow in the same clause.
_LEAD_WORDS = {"do", "then", "else", "elif", "if", "while", "until", "!", "{"}
_ASSIGNMENT = re.compile(r"\w+=")


def find_program(
    words: list[str], text: Callable[[str], str] = str
) -> tuple[str, int] | None:
    """The program one command runs, without its path, and where its word stands;
    *text* gives a word without its quotes."""
    if not words or text(words[0]) in _CLAUSE_WORDS:
        return None
    i = 0
    while i < len(words):
        word = text(words[i])
        if _ASSIGNMENT.match(word) or word in _LEAD_WORDS:
            i += 1
            continue
        wrapper = WRAPPERS.get(word)
        if wrapper is None:
            return word.strip("\"'()").split("/")[-1], i
        valued, positional = wrapper
        i += 1
        while i < len(words) and (option := text(words[i])).startswith("-"):
            i += 2 if option in valued else 1
        i += positional
    return None


def shell_program(line: str) -> str | None:
    """Find the first non-context program across shell clauses and launch wrappers."""
    segments = re.split(r"&&|\|\||[;|\n]", line)
    programs = [found[0] for s in segments if (found := find_program(s.split()))]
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


def _entries(
    calls: list[dict[str, Any]], harness: str | None = None
) -> list[tuple[str, str | None]]:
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
            field = SHELL_TOOL_FIELDS.get(
                (harness or "", name), SHELL_TOOLS.get(name, "")
            )
            entries.append((name, command_line(args.get(field))))
    return entries


def tool_usage(
    calls: list[dict[str, Any]], harness: str | None = None
) -> tuple[dict[str, int], dict[str, int]]:
    """Count original tools or code-mode inner tools and their shell programs."""
    tools: Counter[str] = Counter()
    commands: Counter[str] = Counter()
    for tool, line in _entries(calls, harness):
        count_key(tools, tool)
        program = shell_program(line) if line is not None else None
        if program:
            count_key(commands, program)
    return dict(tools), dict(commands)


#: Per reading or searching program, the flags that make it write files or run other
#: commands; a short one counts in a bundle, up to a letter with a value.
_WRITING_FLAGS: dict[str, re.Pattern[str]] = {
    "find": re.compile(r"-(?:delete|exec(?:dir)?|ok(?:dir)?|fprint[0f]?|fls)"),
    "fd": re.compile(r"-[^-dtecjoES]*[xX].*|--exec(?:-batch)?(?:=.*)?", re.S),
    "less": re.compile(r"-[^-bhjkpPtTxyzD#\"]*[oO].*|--(?:log|LOG).*", re.S),
    "tree": re.compile(r"-[^-LPIHT]*o.*", re.S),
    "rg": re.compile(r"--pre(?:=.*)?", re.S),
}
#: One word as written, and what may stand between words. Any other text (a
#: substitution, a redirect into a file, a heredoc, a lone `&`, `(`) matches neither.
# Repeats are possessive (`++`), so a long line keeps no state to backtrack to.
_WORD_PIECE = r"""(?:[^ \t\n'"\\`$;&|<>()]++|'[^']*+'|"(?:[^"\\`$]++|\\[^\n])*+"
    |\\[\s\S])"""
_SHELL_GAP = r"""(?:[ \t]++|\\\n|\#[^\n]*+
    # Output sent to /dev/null or another descriptor, which writes no file.
    |(?:\d*+|&)>>?[ \t]*+(?:/dev/null|&[ \t]*+\d++)(?![^ \t\n;&|)])
    # Input read from a file.
    |\d*+<[ \t]*+(?:[^ \t\n'"\\`$;&|<>()\#]++|'[^']*+'
        |"(?:[^"\\`$]++|\\[^\n])*+")++(?![^ \t\n;&|)]))"""
_SHELL_COMMAND = re.compile(
    rf"((?:{_SHELL_GAP}|{_WORD_PIECE}++[ \t]*+)*+)(?:&&|\|\|?|[;\n]++|\Z)", re.X
)
_SHELL_WORDS = re.compile(rf"{_SHELL_GAP}*+({_WORD_PIECE}++)?+", re.X)
#: A word of one plain or one quoted piece, as most are.
_ONE_PIECE = re.compile(r"""([^'"\\]++)|'([^']*+)'|"([^"\\]*+)\"""")
#: A word in parts, so a long one is never held as a list of all its letters.
_WORD_PARTS = re.compile(rf"{_WORD_PIECE}{{1,4096}}+", re.X)
_QUOTED = re.compile(
    r"""(?:(')|(")|\\)((?(1)[^']*+|(?(2)(?:[^"\\]++|\\.)*+|.?)))(?(1)'|(?(2)"|\n?))"""
)
#: A word that begins with `-` once its quotes are removed.
_FLAG_WORD = re.compile(r"""(?:''|""|\\\n)*+['"\\]?-""")
#: One line or `/regex/` address of a sed command, and a command that only prints.
#: `q` may stand beside one; `w`, `e`, `s`, `=` or any other keeps the call a run.
_SED_ADDRESS = r"(?:\d++(?:~\d++)?|\$|/(?:[^/\\\n]++|\\[^\n])*+/[IM]*+)"
_SED_PRINT = re.compile(
    rf"(?:{_SED_ADDRESS}(?:,[ \t]*(?:{_SED_ADDRESS}|[+~]\d+))?"
    r"[ \t]*(?:![ \t]*)?)?([pPlq])"
)


def _unquoted(word: str) -> str:
    """One word of `command_words` without its quotes and escapes."""
    if (one := _ONE_PIECE.fullmatch(word)) is not None:
        return one[1] or one[2] or one[3] or ""

    def double(match: re.Match[str]) -> str:
        """Inside double quotes a backslash goes only before one of these four."""
        text = match[3]
        return re.sub(r'\\([$`"\\])', r"\1", text) if match[2] else text

    return "".join(
        _QUOTED.sub(double if '"' in part and "\\" in part else r"\3", part)
        for part in _WORD_PARTS.findall(word)
    )


def command_words(line: str) -> Iterator[list[str] | None]:
    """Each command's words as written, one command at a time, then None and no more
    at text neither `_WORD_PIECE` nor `_SHELL_GAP` knows."""
    i = 0
    while i < len(line):
        if (command := _SHELL_COMMAND.match(line, i)) is None:
            yield None
            return
        i = command.end()
        words = _SHELL_WORDS.findall(command[1])
        # Only the end of the text can match no word.
        while words and not words[-1]:
            words.pop()
        if words:
            yield words


def _sed_prints_only(arguments: list[str]) -> bool:
    """`sed -n SCRIPT [FILE...]` whose script only prints; any other spelling, or a
    `;` or newline inside an address, keeps the call a run."""
    # Review finding (`{-i,file}` or `*` can expand to `-i`) stands as a known limit:
    # every program's words are judged as written, since a trace does not hold the
    # files a glob matches. None of 146 committed lines gives `sed` such an operand.
    if len(arguments) < 2 or any(map(_FLAG_WORD.match, arguments[1:])):
        return False
    if _unquoted(arguments[0]) not in ("-n", "--quiet", "--silent"):
        return False
    prints = False
    for part in re.split(r"[;\n]", _unquoted(arguments[1])):
        if command := part.strip(" \t"):
            if (found := _SED_PRINT.fullmatch(command)) is None:
                return False
            prints = prints or found[1] in "pPl"
    return prints


def _writes(program: str, arguments: list[str]) -> bool:
    """Whether a flag among *arguments* makes *program* write or run a command."""
    flags = _WRITING_FLAGS.get(program)
    return flags is not None and any(
        flags.fullmatch(_unquoted(word)) for word in arguments if _FLAG_WORD.match(word)
    )


def _runs_nothing(words: list[str]) -> bool:
    """A loop or case header, a closing word alone, or bare assignments."""
    first = _unquoted(words[0])
    if first in _CLOSING_WORDS:
        return len(words) == 1
    if first in _CLAUSE_WORDS:
        # `for f` with no list loops over the arguments, as `for f in "$@"` does.
        return [*map(_unquoted, words[2:3])] in ([], ["in"])
    return all(
        _ASSIGNMENT.match(word) or word in _LEAD_WORDS for word in map(_unquoted, words)
    )


def shell_class(line: str) -> str | None:
    """ "read" or "search" when every program in the line only reads or searches and
    nothing redirects into a file; otherwise None, and the call stays a run."""
    classes: set[str] = set()
    for words in command_words(line):
        if words is None:
            return None
        found = find_program(words, _unquoted)
        if found is None:
            if not _runs_nothing(words):
                return None
            continue
        program, at = found
        # A launcher's option can run or write: `env -S rm cat`, `time -o FILE cat`.
        if any(map(_FLAG_WORD.match, words[:at])):
            return None
        # What is left are the arguments; a copy would double a long line's memory.
        del words[: at + 1]
        if _writes(program, words):
            return None
        if program == "sed" and _sed_prints_only(words):
            classes.add("read")
        elif program not in {"cd", "export", "set"}:
            if (program_class := COMMAND_CLASSES.get(program)) is None:
                return None
            classes.add(program_class)
    if not classes:
        return None
    return "search" if "search" in classes else "read"


#: Per harness, dispatcher tools whose one argument names what they invoke: the
#: projection map it feeds and that argument (no other argument is kept).
# Copying the argument exposes nothing new: trace metrics and the trajectory display
# both pass `authorized_trial`, and the display already shows every argument in full.
IDENTITY_ARGUMENTS: dict[tuple[str, str], tuple[str, str]] = {
    ("claude-code", "Skill"): ("skills", "skill"),
    ("opencode", "skill"): ("skills", "name"),
    ("antigravity-cli", "call_mcp_tool"): ("mcp_servers", "ServerName"),
    ("grok-build", "use_tool"): ("mcp_servers", "tool_name"),
    ("hermes", "tool_call"): ("mcp_servers", "name"),
}
#: Per harness, how an MCP tool's name carries its server, called top-level or from
#: a code-mode script (Codex's `tools.mcp__server__tool(...)` inside `exec`).
MCP_TOOL_NAMES: dict[str, re.Pattern[str]] = {
    "claude-code": re.compile(r"mcp__(.+?)(?:__|$)"),
    "codex": re.compile(r"mcp__(.+?)(?:__|$)"),
    "goose": re.compile(r"(.+?)__"),
    "grok-build": re.compile(r"(.+?)__"),
    "cline-cli": re.compile(r"(.+?)__"),
    "hermes": re.compile(r"mcp__(.+?)(?:__|$)"),
}
#: Per harness, the code-mode tool whose scripts alone name its MCP servers: an MCP
#: tool called outside one has a bare name, and a script's counts are call sites.
CODE_MODE_MCP = {"codex": "exec"}
#: A skill's file and the folder that names it, wherever it sits: the Code Review evals
#: keep theirs in `/opt/review-skills`. `./`, `../` and `$DIR/` name no skill.
# Review finding (a SKILL.md outside a skills folder is an ordinary file) does not hold:
# at least 30 of 59 sampled trials opened skills in that folder, and no trace says
# which folders were given to the agent (production, read-only, 2026-12-24).
SKILL_FILE = re.compile(r"(?<![\w.:@$-])(?=[.:@-]*\w)([\w.:@-]++)/SKILL\.md")
#: A variable that begins a path, as in `cat "$HOME/skills/pdf/SKILL.md"`.
_PATH_VARIABLE = re.compile(r"(?<![^\s\"<])\$(?:\w++|\{\w++\})/")
#: Line numbers a code-mode script fills in: `${a}` is JavaScript in these quotes.
_FILLED_RANGE = re.compile(r"(?<=sed -n ')\$\{\w++\},\$\{\w++\}p(?=')")
#: Standard output sent to /dev/null (`>`, `1>`, `&>`), so nothing reaches the agent.
_DISCARDED_STDOUT = re.compile(r"(?:^|[\s;&|])(?:1?>|&>)\s*/dev/null")
#: Per harness, the observation-result field marking a failed tool call, the values
#: that mean failure, and whether a result without the field succeeded (Claude Code
#: leaves it off successful Read, Write and Skill results) or is unrecorded.
RESULT_ERROR_FIELDS: dict[str, tuple[str, str, frozenset[Any], bool]] = {
    "claude-code": ("extra", "tool_result_is_error", frozenset({True}), True),
    "antigravity-cli": ("extra", "status", frozenset({"ERROR"}), False),
    # MCP results whose JSON content carries the server's own `isError`.
    "cline-cli": ("content", "isError", frozenset({True}), False),
    "openhands": ("content", "isError", frozenset({True}), False),
}


def label_key(value: str) -> str:
    """A model-written label cut to the key limit, so it cannot void a projection."""
    # A character is at least one byte, so this prefix holds every byte kept.
    encoded = value[: MAX_TOOL_KEY_BYTES + 1].encode("utf-8", "replace")
    if len(encoded) <= MAX_TOOL_KEY_BYTES:
        return encoded.decode("utf-8")  # an unpaired surrogate becomes "?"
    return encoded[: MAX_TOOL_KEY_BYTES - 3].decode("utf-8", "ignore") + "…"


def reports_skills(harness: str | None, trace: Mapping[str, Any]) -> bool:
    """Whether *trace* tells this harness's skill loads: it holds one, or it was checked
    for them (`skill_reads`) and a load would show, so none is 0."""
    if trace.get("skills"):
        return True
    # Review finding (Claude Code and Codex zeros from before this check should stay)
    # does not hold: they too left out a SKILL.md outside `skills/`, or opened by Read,
    # so such a 0 may be false until the start pass re-reads the trace.
    if not trace.get("skill_reads"):
        return False
    if any(
        h == harness and kind == "skills"
        for (h, _), (kind, _) in IDENTITY_ARGUMENTS.items()
    ):
        return True
    # A CLI given skills as files opens them with its own tools, which need their rows.
    cli = pinned_cli(harness or "")
    given = cli is not None and cli.run is not None and cli.run.skills_dir != "."
    return given and has_tool_classes(harness)


def reads_skill_file(line: str) -> bool:
    """A shell line that only prints file contents (cat, head, a `sed -n`), so a
    SKILL.md in it is loaded rather than listed, searched or written."""
    if _DISCARDED_STDOUT.search(line):
        return False
    line = _FILLED_RANGE.sub("1,2p", _PATH_VARIABLE.sub("/", line))
    return shell_class(line) == "read"


def reports_mcp_servers(harness: str | None, tools: Mapping[str, Any]) -> bool:
    """Whether a trace calling these top-level *tools* tells this harness's MCP calls
    from its own; a code-mode one that ran no script, when a row names every tool."""
    # Review finding (PR 4388: a script beside an unlisted direct tool is unknown too)
    # does not hold: all 126 such traces called Codex's own tools, by their arguments,
    # and 52 name a server in their scripts (production, read-only, 2026-12-22).
    if (mode := CODE_MODE_MCP.get(harness or "")) is not None:
        return mode in tools or all((harness or "", t) in TOOL_CLASSES for t in tools)
    return (harness or "") in MCP_TOOL_NAMES or any(
        h == harness and kind == "mcp_servers"
        for (h, _), (kind, _) in IDENTITY_ARGUMENTS.items()
    )


def _count_skill_files(counts: Counter[str], text: str) -> None:
    """Count each skill whose file one call names, once however often it is named."""
    seen: set[str] = set()
    # Lazily, so a hostile line hits the map cap before every match is built.
    for match in SKILL_FILE.finditer(text):
        if (skill := label_key(match[1])) not in seen:
            seen.add(skill)
            count_key(counts, skill)


def invocations(
    calls: list[dict[str, Any]], harness: str | None
) -> dict[str, dict[str, int]]:
    """Skills and MCP servers each call invoked, by name, without argument bodies."""
    found: dict[str, Counter[str]] = {"skills": Counter(), "mcp_servers": Counter()}
    pattern = MCP_TOOL_NAMES.get(harness or "")
    for call in calls:
        name = str(call.get("function_name", ""))
        raw_args = call.get("arguments")
        args = raw_args if isinstance(raw_args, dict) else {}
        if tool_class(harness, name) == "read":
            # Any argument that ends there: each harness names its path its own way.
            paths = (v for v in args.values() if isinstance(v, str))
            opened = "\n".join(v for v in paths if v.endswith("/SKILL.md"))
            _count_skill_files(found["skills"], opened)
        row = IDENTITY_ARGUMENTS.get((harness or "", name))
        if row is None:
            continue
        value = args.get(row[1])
        if not isinstance(value, str) or not value:
            continue
        # A dispatched tool name (Grok's use_tool) carries its server as a
        # direct MCP name would; one that does not is the harness's own tool.
        if row[0] == "mcp_servers" and pattern is not None:
            if not (named := pattern.match(value)):
                continue
            value = named[1]
        count_key(found[row[0]], label_key(value))
    # Review findings (PR 1370: a tools call in a comment counts; one in a template's
    # `${...}`, which `inner_calls` skips, is missed) do not hold here. None of 5,674
    # exec scripts in 168 recent Codex trials had one in a comment, and none of 72,985
    # in 565 (every 4th finished trial) had one inside `${...}` (2026-11-01).
    for tool, line in _entries(calls, harness):
        if (
            pattern is not None
            and (harness or "", tool) not in IDENTITY_ARGUMENTS
            and (match := pattern.match(tool))
        ):
            count_key(found["mcp_servers"], label_key(match[1]))
        if line is None or "/SKILL.md" not in line or not reads_skill_file(line):
            continue
        _count_skill_files(found["skills"], line)
    return {kind: dict(counts) for kind, counts in found.items()}


#: A JSON result object's closing boolean key, where Cline and OpenHands put isError.
_TRAILING_FLAG = re.compile(r'"(\w+)"\s*:\s*(true|false)\s*\}\s*$')


def _content_object(content: Any) -> dict[str, Any]:
    """The boolean that closes a JSON result object, read from its tail only."""
    if not isinstance(content, str) or not content.startswith("{"):
        return {}
    # Never decode the body: a task's MCP server writes it and can make it huge.
    flag = _TRAILING_FLAG.search(content[-64:])
    return {flag[1]: flag[2] == "true"} if flag else {}


def tool_errors(
    results: list[dict[str, Any]], harness: str | None
) -> tuple[int, int] | None:
    """Failed and recorded tool results; None when the harness records no failures."""
    row = RESULT_ERROR_FIELDS.get(harness or "")
    if row is None:
        return None
    source, field, failures, unflagged_succeeds = row
    errored = recorded = 0
    for result in results:
        raw_extra = result.get("extra")
        extra = raw_extra if isinstance(raw_extra, dict) else {}
        if extra.get(MISSING_RESULT_KEY) is True:
            continue
        flags = extra if source == "extra" else _content_object(result.get("content"))
        if field in flags or unflagged_succeeds:
            recorded += 1
        value = flags.get(field)
        errored += isinstance(value, (bool, str)) and value in failures
    return errored, recorded


def shell_classes(
    calls: list[dict[str, Any]], harness: str | None = None
) -> dict[str, int]:
    """Shell calls that only read or search, by class, for tool-class shares."""
    counts: Counter[str] = Counter()
    for _tool, line in _entries(calls, harness):
        if line is not None and (cls := shell_class(line)) is not None:
            counts[cls] += 1
    return dict(counts)
