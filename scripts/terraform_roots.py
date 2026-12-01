"""Check that infra/terraform-roots.toml names every Terraform root under infra/, and
list the roots Deploy's terraform job applies, in order."""

from __future__ import annotations

import argparse
import re
import shlex
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
REGISTRY = "infra/terraform-roots.toml"
WORKFLOW = ".github/workflows/deploy.yml"
#: The deploy.yml job this script lists roots for.
TERRAFORM_JOB = "terraform"
MODULE_SOURCE = re.compile(r'^\s*source\s*=\s*"(\.\.?/[^"]+)"', re.MULTILINE)
SECRET_VERSION = re.compile(
    r'^resource\s+"google_secret_manager_secret_version"\s+"([^"]+)"\s*\{', re.MULTILINE
)
#: The one policy that leaves a replaced version mountable: DISABLE strands it too.
KEPT = re.compile(r'^\s*deletion_policy\s*=\s*"ABANDON"', re.MULTILINE)
#: A line opening a heredoc (`<<EOT` or `<<-EOT`), whose body is data, not attributes.
HEREDOC = re.compile(r"<<-?\s*([A-Za-z_][\w-]*)\s*$")
#: A step command that applies Terraform: `terraform [-chdir=...] apply`, or the apply
#: script without its read-only `--check`, past what APPLY_LEAD reads.
APPLY = re.compile(
    r"\s*(?:terraform(?:\s+-chdir=\S+)?\s+apply\b"
    r"|\S*terraform_apply_root\.sh\b(?!.*--check))"
)
APPLY_LEAD = re.compile(
    r"\s*(?:(?:then|do|else|elif|if|while|until|!|\{)\s+|\(?[^\s()]+\)\s*|\(\s*"
    r"|case\s+(?:\"[^\"]*\"|'[^']*'|[^\s\"'])+\s+in\s+)"
)
#: A job's or step's `if:`, whitespace removed, that turns it off.
OFF = {"false", "${{false}}"}
#: The terraform job's registry listing and its output: a file, or (no group) a pipe.
LISTED = re.compile(r"terraform_roots\.py deploy\s*(?:>\s*(\S+)|\|)")
#: The apply script given a shell variable as its whole root, as a loop over a listing
#: does: `${roots[0]}` names an element, but `${root%/*}` and `"$root x"` fit neither.
VARIABLE_ROOT = re.compile(
    r"terraform_apply_root\.sh\s+(?P<quote>\")?"
    r"\$(?:\{(?P<braced>[A-Za-z_]\w*(?:\[[^]}]*\])?)\}|(?P<bare>[A-Za-z_]\w*))"
    r"(?(quote)\")(?=[\s;&|)<>]|$)"
)
#: A `while` loop's opener, and the start of each prefix word before its command: a
#: `NAME=word` assignment, or a redirection such as `2>/dev/null`, `{fd}>log` or `<&0`.
WHILE = re.compile(r"\bwhile\s+")
ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)=")
REDIRECTION = re.compile(
    r"(?:\d+|\{[A-Za-z_]\w*\})?(?:<<<|&>>|&>|>>|<>|>\||<&|>&|<|>)(?!\()\s*"
)
#: `read` as a whole command word, and `esac` as one where a case pattern goes.
READ = re.compile(r"read(?![^\s;&|()<>])")
ESAC = re.compile(r"esac(?![^\s;&|()<>])")
#: An unquoted `~` after an assignment's `=` or a `:`, which bash expands to a home
#: directory; each quoted part is a NUL here.
TILDE_PREFIX = re.compile(r"(?:^|:)~")
#: The parts of a word that never expand: single quotes, `$'...'` and escapes.
LITERAL_PART = re.compile(r"\$'(?:\\.|[^'\\])*'|'[^']*'|\\.")
#: A `$` that starts an expansion, or a backtick; any other `$` is literal.
EXPANSION = re.compile(r"\$[{(\[\w@*#?$!-]|`")
#: A variable or array element `read` assigns.
READ_NAME = re.compile(r"[A-Za-z_]\w*(?:\[[^]]*\])?")
#: `read` options whose next word is their argument rather than a variable.
READ_ARGUMENT = set("adinNptu")
#: A `$'...'` string, whose escapes bash decodes.
ANSI_C = re.compile(r"\$'((?:\\.|[^'\\])*)'")
#: One escape in a `$'...'` string: `\xHH`, `\uHHHH`, `\UHHHHHHHH`, `\nnn`, `\cX`
#: or a backslash and one character.
ANSI_ESCAPE = re.compile(
    r"\\(?:x(?P<hex>[0-9a-fA-F]{1,2})|u(?P<hex4>[0-9a-fA-F]{1,4})"
    r"|U(?P<hex8>[0-9a-fA-F]{1,8})|(?P<oct>[0-7]{1,3})|c(?P<ctl>.)|.)",
    re.DOTALL,
)
#: The one-letter `$'...'` escapes.
ANSI_SIMPLE = {
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "E": "\x1b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
}
#: A redirection's descriptor number or `{name}`, touching its operator (`2>`, not
#: `2 >`).
IO_NUMBER = re.compile(r"(?<!\S)(\d+|\{[A-Za-z_]\w*\})(?=[<>])")
#: Bash's long options that take the next word as a file.
FILE_OPTIONS = ("--rcfile", "--init-file")
#: The apply script's name, where `VARIABLE_ROOT` reads its root argument.
APPLY_SCRIPT = "terraform_apply_root.sh"
DONE = re.compile(r"^\s*done\b\s*(?:<\s*(\S+))?")
#: A shell heredoc opener (`<<EOF`, `<<-'END-X'`, `<<E'OF'`, `<<\EOF`, `<<123`), not a
#: `<<<` here-string: its whole delimiter word of quoted and bare parts.
SHELL_HEREDOC = re.compile(
    r"(?<!<)<<(-?)(?!<)\s*((?:'[^']*'|\"[^\"]*\"|\\.|[^\s<>|;&()'\"\\])+)"
)
#: `[[` or `]]` as a whole word, which opens or closes a `[[ ... ]]` test.
TEST_BRACKET = re.compile(r"(\[\[|\]\])(?=[\s;&|)]|$)")
#: A backtick that no backslash escapes, after any pairs of backslashes.
UNESCAPED_TICK = re.compile(r"(?<!\\)(?:\\\\)*`")
#: One quoted part of a shell word (`$'...'` with its escapes too), or one
#: backslash-escaped character.
WORD_QUOTING = re.compile(r"\$'((?:\\.|[^'\\])*)'|'([^']*)'|\"([^\"]*)\"|\\(.)")
#: The words that open and close a `case`, whose patterns end in an unpaired `)`, each
#: a whole word, so `case=1`, `case-helper` and a pattern `esac*` are none.
CASE_WORD = re.compile(r"(?<![\w-])(case|esac)(?![^\s;&|()<>])")
#: What a word follows to start a command: an operator or one of these keywords.
COMMAND_KEYWORDS = {"then", "do", "else", "elif", "if", "while", "until", "{", "!"}
#: One of those words, or a `(`, opening a compound before its first command; never
#: `!`, which inverts the command's status.
OPENER = re.compile(
    r"\s*(?:\(|(?:then|do|else|elif|if|while|until|\{)(?![^\s;&|()<>]))"
)
#: How a reserved word leading a command moves the depth of open compounds: `if`, a
#: loop, `case` and `{` open one, and `fi`, `done`, `esac` and `}` close it.
COMPOUND_DEPTH = {
    "if": 1,
    "while": 1,
    "until": 1,
    "for": 1,
    "select": 1,
    "case": 1,
    "{": 1,
    "fi": -1,
    "done": -1,
    "esac": -1,
    "}": -1,
}
#: The reserved words a `then` or `do` follows, and those whose body bash skips when
#: the condition fails.
CONDITION_WORDS = {"if", "elif", "while", "until", "for", "select"}
SKIPPED_WHEN_FAILED = {"if", "elif", "while"}
#: The words closing a compound: a `{...}` group ends with its last command's status,
#: and an `if` does when its taken branch is known.
CLOSERS = {"}", "fi", "done", "esac"}
#: A function definition's head (`f()`, `function f`), whose body runs only when called.
FUNCTION_HEAD = re.compile(
    r"\s*(?:function\s+[^\s;&|()<>]+(?:\s*\(\s*\))?|[^\s;&|()<>]+\s*\(\s*\))"
)
#: The builtins whose status the scan knows: `false` fails, `true` and `:` succeed.
KNOWN_STATUS = frozenset({"false", "true", ":"})
#: The compounds a `done` closes.
LOOPS = frozenset({"for", "while", "until", "select"})
#: The word a closed subshell is read as in its pipeline: fails, runs or unknown.
SUBSHELL_STATUS: dict[str, bool | None] = {"\0F": True, "\0T": False, "\0U": None}
#: A function head naming one of those builtins, whose status is unknown after it.
REDEFINED = re.compile(
    r"(?<![^\s;&|(){}])"
    r"(?:function\s+(false|true|:)(?![^\s;&|()<>])|(false|true|:)\s*\(\s*\))"
)
#: The shell lines GitHub runs a step with for its named shells, the default first.
SHELL_LINES = {
    None: "bash -e {0}",
    "bash": "bash --noprofile --norc -eo pipefail {0}",
    "sh": "sh -e {0}",
}
#: A `!` leading a pipeline, as a whole word.
NEGATED = re.compile(r"\s*!(?![^\s;&|()<>])")
#: A lone `|` or `|&` ending a line, unescaped, which pipes into the next line.
PIPED_ON = re.compile(r"(?<![|\\])\|&?\s*$")
#: One word, or an `||`, at the start of a command.
LEADING_WORD = re.compile(r"\s*(\|\||[^\s;&|()<>]+)")
#: The `in` after a `case` word, before its first pattern.
CASE_IN = re.compile(r"\s+in(?![^\s;&|()<>])")
#: An HCL heredoc opener inside an expression, its body starting on the next line.
HCL_HEREDOC = re.compile(r"<<-?([A-Za-z_][\w-]*)[ \t]*(?=\n)")
#: `TF_ROOT=<anything>/infra/<root>` as a step writes it to $GITHUB_ENV.
EXPORTED_ROOT = re.compile(r"TF_ROOT=\S*?(infra/[\w./-]*\w)")


def _tf_dirs(repo: Path) -> set[str]:
    """Every directory under infra/ with .tf files, roots and modules alike."""
    return {
        tf.parent.relative_to(repo).as_posix() for tf in (repo / "infra").rglob("*.tf")
    }


def find_roots(repo: Path) -> set[str]:
    """Directories under infra/ with .tf files that no directory uses as a module."""
    modules = {
        (tf.parent / source).resolve()
        for tf in (repo / "infra").rglob("*.tf")
        for source in MODULE_SOURCE.findall(tf.read_text())
    }
    return {d for d in _tf_dirs(repo) if (repo / d).resolve() not in modules}


def _applied_roots(repo: Path) -> dict[str, str | None] | None:
    """Each deploy.yml job with an apply step and the one root its TF_ROOT names, or
    None without a deploy.yml."""
    workflow = repo / WORKFLOW
    if not workflow.exists():
        return None
    document = yaml.safe_load(workflow.read_text())
    shell = ((document.get("defaults") or {}).get("run") or {}).get("shell")
    roots = deployed(repo)
    return {
        name: _job_root(spec or {})
        for name, spec in document["jobs"].items()
        if _runs_apply(name, spec or {}, roots, shell)
    }


# Review note: the shell scanner stays in this script, whose only use for it is the
# registry check below; no repo rule caps a file's length, and moving it is a
# refactor of its own, apart from the scanner fixes reviewed here.
@dataclass
class _Frame:
    """The scan state of one `$(`, `((` or backtick substitution, which quotes apart
    from its enclosing string, or of the line itself."""

    quote: str | None = None
    parens: int = 0
    arithmetic: bool = False
    closer: str | None = None
    cases: int = 0
    heredocs: list[tuple[str, bool, bool]] = field(default_factory=list)
    # A bare `((` is a command of its own, not part of a word as `$(` is.
    command: bool = False
    # Inside a `case`, between `in` or `;;` and the pattern's `)`.
    pattern: bool = False
    # Open `${...}` expansions, whose `;` ends no command, and those in `"..."`.
    braces: int = 0
    quoted: int = 0
    # The `quoted` count at each `"` opened inside one, as in `"${x:+"$(cmd)"}"`.
    nested: list[int] = field(default_factory=list)
    # A substitution in a `${x:+...}` operand, which may never expand: its commands
    # are text of the enclosing one.
    optional: bool = False
    # Inside `[[ ... ]]`, whose `&&` and `||` join tests, not commands.
    conditional: bool = False
    # Compounds open in a command bash skips, the subshells and substitutions open
    # where such a command opened more (-1 for none), and those open at its start.
    held: int = 0
    held_open: int = -1
    start_open: int = 0
    # Whether the current command began where a case pattern goes.
    start_pattern: bool = False
    # For a substitution: the enclosing command's text and list status where it
    # opened, where its own text starts in `code`, and whether a command in it ended.
    outer: str = ""
    failed: bool = False
    start: int = 0
    split: bool = False
    # A `<(` or `>(`, which runs apart, so its status is never the command's.
    process: bool = False
    # The word opening the condition a `then` or `do` follows, and whether the hold
    # is a body skipped for its failed condition, which an `elif` or `else` ends.
    condition: str = ""
    branch: bool = False
    # Compounds and function bodies open on the line itself, run or skipped.
    depth: int = 0
    # Each open compound's kind, whether its current body is known to run and its
    # mode (`|` piped into, `!` negated), and the one the current command closed.
    bodies: list[tuple[str, bool, str]] = field(default_factory=list)
    closed: tuple[str, bool, str] = ("", False, "")


@dataclass
class _Scope:
    """What an open subshell changes only for itself: the options and definitions it
    started with, back in force when it closes."""

    errexit: bool
    pipefail: bool
    known: frozenset[str]
    own: dict[str, frozenset[str]]
    calls: dict[str, tuple[tuple[str, ...], ...]]
    defining: str | None
    # Its `(` in the current command's text, None once a command in it ended.
    start: int | None
    # The compounds open at its `(`, and the line after a failure -e ends it at.
    depth: int = 0
    stop: int | None = None


def _close(frames: list[_Frame]) -> _Frame:
    """Close the innermost substitution; heredocs it opened with no newline inside it
    have their bodies read after the enclosing line."""
    closed = frames.pop()
    frames[-1].heredocs += closed.heredocs
    return closed


def _word_end(code: str, i: int, opened: list[list[int]] | None = None) -> int:
    """Where the shell word at *i* ends: each quote, `$(...)`, `${...}` and backtick
    waits for its own closer; each command substitution's [start, end] is *opened*."""
    closers: list[str] = []
    # The *opened* span each closer ends, None for one closing no substitution.
    spans: list[list[int] | None] = []
    opened = [] if opened is None else opened
    while i < len(code):
        ch, top = code[i], closers[-1] if closers else ""
        start: int | None = None
        if top == "'" or (ch == "\\" and top != "'"):
            i += 1 if top == "'" else 2
            if top == "'" and ch == "'":
                closers.pop()
                spans.pop()
            continue
        # In a `case`, a pattern's `)` closes nothing until `esac` ends it.
        if top == "case" and _case_word(code, i) == "esac":
            closers.pop()
            spans.pop()
            i += len("esac")
            continue
        if top and top != "case" and ch == top[-1]:
            closers.pop()
            if span := spans.pop():
                span[1] = i
            i += 1
            continue
        # Review note: `$(` and `${` inside `$'...'` or backticks are text here, so
        # `IFS=$'$('` is one word and the `read` after it is found.
        if top in ("`", "$'"):
            i += 1
            continue
        # `$'...'` ends at a `'` no backslash escapes, as in `$'it\'s'`.
        if code.startswith("$'", i) and _unquoted(closers):
            closer, i = "$'", i + 1
        # `$((` is arithmetic only as a bare `((` is, else a subshell in a substitution.
        elif code.startswith(("$(", "${"), i):
            closer = ")" if code[i + 1] == "(" else "}"
            if closer == ")" and not (
                code.startswith("(", i + 2) and _arithmetic(code, i + 1)
            ):
                start = i + 2
            i += 1
        # `<(...)` and `>(...)` put a path into the word, but are text inside `"`.
        elif ch in "<>" and code.startswith("(", i + 1) and _unquoted(closers):
            closer, start, i = ")", i + 2, i + 1
        # A `'` opens a quote except where a `"` holds it, as in `"${x:-'}"`.
        elif ch in '"`' or (ch == "'" and _unquoted(closers)):
            closer, start = ch, i + 1 if ch == "`" else None
        elif top in (")", "case") and _case_word(code, i) == "case":
            closer, i = "case", i + len("case") - 1
        elif top in (")", "case") and ch == "(":
            closer = ")"
        elif not top and (ch.isspace() or ch in ";&|()<>"):
            return i
        else:
            i += 1
            continue
        # A `${x:+$(cmd)}` operand may never expand, so it starts no command.
        span = None if start is None or "}" in closers else [start, len(code)]
        closers.append(closer)
        spans.append(span)
        opened += [span] if span else []
        i += 1
    return i


def _case_word(code: str, i: int) -> str:
    """The `case` or `esac` at *i* where a command starts in a substitution, else ""."""
    word = CASE_WORD.match(code, i)
    return word[1] if word and _starts_command(code[:i]) else ""


def _unquoted(closers: list[str]) -> bool:
    """Whether no `"` sits inside the innermost `$(...)` or backtick, so `'` quotes."""
    for closer in reversed(closers):
        if closer in ")`":
            return True
        if closer == '"':
            return False
    return True


def _command_start(code: str, i: int, pattern: bool) -> int:
    """Where the command at *i* starts, past the words opening compounds around it, a
    `case WORD in` and the case pattern leading it (*pattern* if one leads at once)."""
    while True:
        if pattern and (patterned := _pattern_end(code, i)) is not None:
            i, pattern = patterned, False
        elif opened := OPENER.match(code, i):
            i = opened.end()
        elif (
            (word := LEADING_WORD.match(code, i))
            and word[1] == "case"
            and (end := _word_end(code, start := _skip_space(code, word.end()))) > start
            and (head := CASE_IN.match(code, end))
        ):
            i, pattern = head.end(), True
        else:
            return i


def _outcome(
    code: str,
    pattern: bool,
    failed: bool | None,
    substituted: bool | None,
    known: frozenset[str],
    pipefail: bool,
) -> bool | None:
    """Whether *code* fails (True), succeeds (False) or is unknown (None): its last
    pipeline's last command decides, or any with *pipefail*, and `!` inverts it."""
    stages = _stages(code, _command_start(code, 0, pattern))
    k = len(stages) - 1
    while stages[k][1]:
        k -= 1
    negated = NEGATED.match(code, stages[k][0])
    # A `!` before a compound inverts its close, not the first command in it.
    opens = negated and (code[negated.end() :].split() or [""])[0] in COMPOUND_DEPTH
    inverts = bool(negated) and not opens
    statuses = [
        _status(code, start, start == stages[-1][0], failed, substituted, known)
        for start in [negated.end() if negated else stages[k][0]]
        + [start for start, _ in stages[k + 1 :]]
    ]
    status = statuses[-1]
    # With pipefail a known failure anywhere fails, and an unknown command leaves the
    # status unknown.
    if pipefail and len(statuses) > 1:
        status = True if True in statuses else (None if None in statuses else False)
    # `! true` and `! false | false` fail, `! false` succeeds, and `! cmd` is unknown.
    return None if status is None else status is not inverts


def _status(
    code: str,
    i: int,
    last: bool,
    failed: bool | None,
    substituted: bool | None,
    known: frozenset[str],
) -> bool | None:
    """Whether the command at *i* is known to fail (True) or succeed (False): `false`
    and `true` or `:` if in *known*, a compound's closer as *failed*; else None."""
    words = _words(code, _command_start(code, i, False))
    # A command of only assignments and redirections exits as its last substitution
    # did (*substituted*), and an `&` with nothing after it succeeds.
    if not words:
        return substituted if last and code[i:].strip() else None
    if words[0] in CLOSERS:
        return failed
    if words[0] in SUBSHELL_STATUS:
        return SUBSHELL_STATUS[words[0]]
    # Bash runs `'false'` as `false`.
    name = WORD_QUOTING.sub(_unquote, words[0])
    return name == "false" if name in known else None


def _stages(code: str, i: int) -> list[tuple[int, bool]]:
    """Where each command of *code* from *i* starts, past a lone `|`, `|&` or `&`, and
    whether a `|` pipes the one before into it."""
    stages = [(i, False)]
    while i < len(code):
        redirect = REDIRECTION.match(code, i)
        end = _word_end(code, redirect.end() if redirect else i)
        if end > i:
            i = end
        elif code.startswith(("||", "&&"), i):
            i += 2
        elif code[i] in "|&":
            piped = code[i] == "|"
            i += 1 + code.startswith("|&", i)
            stages.append((i, piped))
        else:
            i += 1
    return stages


def _last_pipeline(code: str, pattern: bool) -> tuple[int, int]:
    """Where the last command in *code* starts, and where its pipeline does; what
    follows a lone `&` runs as its own command."""
    stages = _stages(code, _command_start(code, 0, pattern))
    k = len(stages) - 1
    while stages[k][1]:
        k -= 1
    return stages[-1][0], stages[k][0]


def _words(code: str, i: int) -> list[str]:
    """The words of the command at *i*, past its leading assignments and without its
    redirections."""
    words: list[str] = []
    i = _skip_space(code, i)
    while i < len(code):
        redirect = REDIRECTION.match(code, i)
        end = _word_end(code, redirect.end() if redirect else i)
        if end <= i:
            break
        if not redirect and (words or not ASSIGNMENT.match(code, i)):
            words.append(code[i:end])
        i = _skip_space(code, end)
    return words


def _set_options(
    code: str, pattern: bool, errexit: bool, pipefail: bool
) -> tuple[bool, bool]:
    """Whether `-e` and pipefail are on after *code*: a `set` turns each on with `-e`,
    `-o errexit` or `-o pipefail` and off with `+`; any other command keeps both."""
    words = _own_words(code, pattern)
    if words[:1] != ["set"]:
        return errexit, pipefail
    return _flags(words[1:], errexit, pipefail)


def _own_words(code: str, pattern: bool) -> list[str]:
    """The unquoted words of the last command in *code* when it runs in this shell,
    else none: a subshell or a pipeline of more than one command runs apart."""
    stage, start = _last_pipeline(code, pattern)
    negated = NEGATED.match(code, stage)
    # As in `(set -o pipefail)`, a subshell this text closes ends what ran in it, and
    # so does a pipeline of more than one command, as in `: | set -e`.
    if _closes(code, stage) or stage != start:
        return []
    return [
        WORD_QUOTING.sub(_unquote, word)
        for word in _words(
            code, _command_start(code, negated.end() if negated else stage, False)
        )
    ]


def _call_words(code: str, pattern: bool) -> list[str]:
    """The words of the last command in *code* when it runs in this shell, past the
    function heads and `{` leading it, as `f x` in `g() { f x`; else none."""
    i = 0
    while head := FUNCTION_HEAD.match(code, i) or OPENER.match(code, i):
        i, pattern = head.end(), False
    return _own_words(code[i:], pattern)


def _redefined(heads: list[str]) -> frozenset[str]:
    """The builtins with a known status that the function *heads* (marked `()`)
    define, as `false() {` does."""
    return frozenset(
        m[1] or m[2] for head in heads if (m := REDEFINED.search(head[2:]))
    )


def _flags(words: list[str], errexit: bool, pipefail: bool) -> tuple[bool, bool]:
    """Whether `-e` and pipefail are on after the option *words*, read in order: `-e`
    and `-o errexit` or `-o pipefail` turn one on, `+` off; others, and files, pass."""
    options = iter(words)
    for word in options:
        if word[:1] not in "-+" or len(word) < 2 or word == "--":
            break
        if word.startswith("--"):
            next(options, "") if word in FILE_OPTIONS else None
            continue
        # Each `o` or `O` in a bundle such as `-eo` takes the next word as its name.
        for flag in word[1:]:
            named = next(options, "") if flag in "oO" else ""
            if flag == "e" or (flag == "o" and named == "errexit"):
                errexit = word[0] == "-"
            if flag == "o" and named == "pipefail":
                pipefail = word[0] == "-"
    return errexit, pipefail


def _closes(code: str, i: int) -> bool:
    """Whether a `)` after *i* closes a subshell that opened before it."""
    depth = 0
    while i < len(code):
        redirect = REDIRECTION.match(code, i)
        end = _word_end(code, redirect.end() if redirect else i)
        if end > i:
            i = end
            continue
        depth += {"(": 1, ")": -1}.get(code[i], 0)
        if depth < 0:
            return True
        i += 1
    return False


def _exits(frames: list[_Frame], kept: str, exempt: bool) -> bool:
    """Whether a failed command that `;` or a newline ends stops a `set -e` shell: one
    that ran at the top level, or a top-level compound it closes, unless *exempt*."""
    # Bash ignores -e in a compound a later line makes a condition or joins to `&&` or
    # `||`, so only the top level is judged here.
    frame = frames[0]
    if len(frames) > 1 or frame.parens or frame.depth or kept.lstrip().startswith("||"):
        return False
    return not exempt


def _arithmetic(run: str, i: int) -> bool:
    """Whether the `((` at *i* opens arithmetic: its inner `(` closes right before a
    `)`, quotes and substitutions read whole, else bash reads two subshells."""
    depth, k = 0, i + 1
    while k < len(run):
        # A word such as `$(printf '(')` holds no paren of the arithmetic's own.
        if (end := _word_end(run, k)) > k:
            k = end
            continue
        depth += {"(": 1, ")": -1}.get(run[k], 0)
        if depth == 0:
            return run.startswith(")", k + 1)
        k += 1
    return False


def _skip_space(code: str, i: int) -> int:
    """The index of the first character at or after *i* that is not whitespace."""
    # Review note: this is absolute, not a count, since `code[i:].lstrip()` is what
    # remains after `i` and the spaces there; `_skip_space("case x in", 4)` is 5.
    return len(code) - len(code[i:].lstrip())


def _pattern_end(code: str, i: int) -> int | None:
    """Where a case pattern at *i* ends, after its `)`, each alternative read as one
    shell word with its `$(...)` and quotes; None at an `esac`, closing the case."""
    i = _skip_space(code, i)
    if ESAC.match(code, i):
        return None
    i += code.startswith("(", i)
    while True:
        i = _skip_space(code, _word_end(code, _skip_space(code, i)))
        if code.startswith(")", i):
            return i + 1
        if not code.startswith("|", i):
            return None
        i += 1


def _leading(code: str, pattern: bool) -> list[str]:
    """A command's leading reserved words (`if`, `then`, `{`, `fi`, `done` and the
    like), past an `||`, then each later stage's, after a `|` mark if piped into."""
    words = _stage_leading(code, 0, pattern)
    for start, piped in _stages(code, _command_start(code, 0, pattern))[1:]:
        later = _stage_leading(code, start, False)
        # A function defined in a pipeline is defined apart from this shell.
        words += ["|", *(w for w in later if w[:2] != "()")] if piped else later
    return words


def _stage_leading(code: str, i: int, pattern: bool) -> list[str]:
    """The leading reserved words of the command at *i*, as `_leading` reads them."""
    words: list[str] = []
    while True:
        # A case pattern (`for)`, `(a|b)`) is text, and a compound may follow it.
        if pattern and (patterned := _pattern_end(code, i)) is not None:
            i, pattern = patterned, False
            continue
        # A function's body is a compound after its head (`f() {`), marked `()`.
        if head := FUNCTION_HEAD.match(code, i):
            words.append("()" + head[0])
            i = head.end()
            continue
        # A subshell's `(` opens no compound, and the words after it lead its command.
        if code.startswith("(", start := _skip_space(code, i)):
            i = start + 1
            continue
        if not (word := LEADING_WORD.match(code, i)):
            return words
        i = word.end()
        if word[1] in COMPOUND_DEPTH or word[1] in COMMAND_KEYWORDS:
            words.append(word[1])
            # `case WORD in` comes before the first pattern.
            if word[1] == "case":
                start = _skip_space(code, i)
                end = _word_end(code, start)
                if end > start and (head := CASE_IN.match(code, end)):
                    i, pattern = head.end(), True
        elif word[1] != "||":
            return words


def _guard(
    frames: list[_Frame],
    code: str,
    failed: bool,
    succeeded: bool = False,
    inner: bool = False,
) -> tuple[str, bool, bool | None]:
    """A command as kept, `||` in front when skipped or opened by a skipped one, whether
    it closes a skipped body (status 0), and the status of a compound it closes."""
    frame, lead = frames[0], code.lstrip().startswith("||")
    opened = len(frames) - 1 + sum(f.parens for f in frames)
    held = frame.held > 0 or 0 <= frame.held_open < frame.start_open
    words = _leading(code, frame.start_pattern)
    frame.depth = max(0, frame.depth + sum(COMPOUND_DEPTH.get(w, 0) for w in words))
    cleared = False
    # An `elif` or `else` ends a body skipped for its condition, and a `then` or `do`
    # after an `if`, `elif` or `while` condition that failed starts one.
    taken = (
        held and frame.branch and frame.held == 1 and words[:1] in (["elif"], ["else"])
    )
    if taken:
        frame.held, frame.branch, held = 0, False, False
    # After a branch known to run, every later `elif` and `else` is skipped to its `fi`.
    elif (
        not (held or lead or inner)
        and words[:1] in (["elif"], ["else"])
        and [body[:2] for body in frame.bodies[-1:]] == [("if", True)]
    ):
        frame.held, frame.branch, held = 1, False, True
    elif (
        not (held or lead)
        and failed
        and words[:1] in (["then"], ["do"])
        and frame.condition in SKIPPED_WHEN_FAILED
    ):
        frame.held, frame.branch, held = 1, True, True
    # Words in a substitution (*inner*) open nothing on the line.
    closer = _bodies(frame, words, succeeded, taken, failed) if not inner else failed
    for word in words:
        if word in CONDITION_WORDS or word in ("then", "do"):
            frame.condition = word if word in CONDITION_WORDS else ""
    if held or lead:
        depth = sum(COMPOUND_DEPTH.get(word, 0) for word in words)
        frame.held = max(0, frame.held + depth)
        # An `if` or `while` whose skipped body ends without an `else` exits 0.
        cleared = frame.branch and frame.held == 0
        frame.branch = frame.branch and frame.held > 0
        if frame.held_open < 0 and opened > frame.start_open:
            frame.held_open = frame.start_open
    if opened <= frame.held_open:
        frame.held_open = -1
    # The next command is a case pattern by the innermost frame, where it is read.
    frame.start_open, frame.start_pattern = opened, frames[-1].pattern
    return ("|| " + code if held and not lead else code), cleared, closer


def _bodies(
    frame: _Frame, words: list[str], succeeded: bool, taken: bool, failed: bool
) -> bool | None:
    """The status a compound the leading *words* close leaves: a group's, and an
    `if`'s whose taken branch is known, is *failed*; a function definition's is 0."""
    closer: bool | None = failed
    function, mode = False, ""
    for word in words:
        top = frame.bodies[-1] if frame.bodies else ("", False, "")
        # A `!` before a pipe wins, since bash ignores -e in all of a negated pipeline.
        if word in ("|", "!"):
            mode = mode or word
        elif word.startswith("()"):
            function = True
        # Any compound after a function head is its body, as in `f() while ...`.
        elif word in COMPOUND_DEPTH and word not in CLOSERS:
            kind = "()" if function else word
            frame.bodies.append((kind, word in ("if", "{"), mode))
            # A compound inside it runs plain, as the inner `{` of `true | { {`.
            function, mode = False, ""
        # A branch is known to run after a condition known to succeed, or an `elif`
        # or `else` after every earlier condition is known to fail.
        elif top[0] == "if" and word in ("then", "elif", "else"):
            ran = top[1] and succeeded if word == "then" else top[1] or taken
            frame.bodies[-1] = ("if", ran, top[2])
        elif word in CLOSERS and frame.bodies:
            kind, ran, mode = frame.closed = frame.bodies.pop()
            closer = False if kind == "()" else (failed if ran else None)
            # `!` inverts the compound's status as it closes: `! { true; false; }`.
            closer = closer if closer is None or mode != "!" else not closer
    return closer


def _commands(run: str, errexit: bool = False, pipefail: bool = False) -> list[str]:
    """A step's shell commands, one per line once continuations and quotes spanning
    lines are joined, without comments or heredoc bodies, with the shell's options."""
    lines: list[str] = []
    code, i, n = "", 0, len(run)
    # The bottom frame is the line itself.
    frames = [_Frame()]
    # Where `code` ends on an escaped character or a closed substitution, whose next
    # character continues the same word, so a `#` there starts no comment.
    glued = -1
    # Whether the last command run in the current list failed.
    failed = False
    # A command ending inside a substitution cuts the enclosing one from `code`: its
    # text then, where in `code` it resumes, and the last substitution's status.
    head: tuple[str, int] | None = None
    substituted: bool | None = None
    # A builtin the step defines as a function has no known status from there on, and
    # one a function defines, from when it is called; the function being defined.
    known = KNOWN_STATUS
    # Each function's own builtin definitions and the commands it runs in order, a
    # call looked up when it runs, since bash finds a function as defined then.
    own: dict[str, frozenset[str]] = {}
    calls: dict[str, tuple[tuple[str, ...], ...]] = {}
    defining: str | None = None
    # Whether the last command run in the current list is known to succeed, and
    # whether it failed where -e is ignored: before `&&` or `||`, or under `!`.
    succeeded = False
    exempt = False
    # Each open subshell's scope, and each closed one's span, own pipefail and the
    # builtins known in it, as in `(false() { :; }; false) || apply`.
    scopes: list[_Scope] = []
    spans: list[tuple[int, int, bool, frozenset[str], int, int | None]] = []
    # The line a `set -e` shell exits before, after a failed command.
    exited: int | None = None
    # Failures -e met in compounds, judged at their close (`&&` or `||` voids them): the
    # line after each, its depth, and where its skip ends (None: the shell exits).
    deferred: list[tuple[int, int, int | None]] = []
    # The operator that ended the previous command ("" at the start).
    prior = ""

    def status_text(source: str | None = None) -> str:
        """The current command's text (or *source*, laid out as `code`), rejoined
        across the substitutions in it."""
        source = code if source is None else source
        return head[0] + source[head[1] :] if head else source

    def command_text(source: str | None = None) -> str:
        """The text of the command an operator ends: in a substitution where no command
        ended yet, the substitution's own text, else the current command's."""
        inner = frames[-1]
        if len(frames) > 1 and not inner.arithmetic and not inner.split:
            return (code if source is None else source)[inner.start :]
        return status_text(source)

    def called(name: str) -> frozenset[str]:
        """The builtins calling *name* now redefines, through the functions it calls
        as they are defined now."""
        found: frozenset[str] = frozenset()
        seen: set[str] = set()
        todo = [name]
        while todo:
            if (function := todo.pop()) in own and function not in seen:
                seen.add(function)
                found |= own[function]
                todo.extend(words[0] for words in calls[function])
        return found

    def options(
        name: str, errexit: bool, pipefail: bool, seen: frozenset[str] = frozenset()
    ) -> tuple[bool, bool]:
        """-e and pipefail after calling *name*: each `set` its body runs, in order,
        through the functions it calls as they are defined now."""
        for words in () if name in seen else calls.get(name, ()):
            if words[0] == "set":
                errexit, pipefail = _flags(list(words[1:]), errexit, pipefail)
            else:
                errexit, pipefail = options(words[0], errexit, pipefail, seen | {name})
        return errexit, pipefail

    def masked(closer: bool | None, leads: bool, ignored: bool) -> str:
        """`code` with each closed subshell read under its own options and replaced,
        at the same length, by a word with that status, failed where -e ended it."""
        shown = code
        for start, end, inner_pipefail, inner_known, _, stop in spans:
            inner = shown[start : end - 1]
            first = leads and not start
            status = _outcome(
                inner, first, closer, substituted, inner_known, inner_pipefail
            )
            status = True if stop is not None and not ignored else status
            word = next(w for w, s in SUBSHELL_STATUS.items() if s is status)
            shown = shown[:start] + word.ljust(end - start) + shown[end:]
        return shown

    def close() -> _Frame:
        """Close the innermost substitution, back to the enclosing command's status."""
        nonlocal head, substituted, failed
        closed = _close(frames)
        if not closed.arithmetic and not closed.process:
            inner = code if closed.split else code[closed.start :]
            # Review note: a substitution in a skipped command keeps the status it
            # found, so `true || echo $(:; false) || apply` skips the apply as in bash.
            skipped = inner.lstrip().startswith("||")
            # A compound the substitution's last command closes was opened in it.
            closer = _bodies(closed, _leading(inner, False), succeeded, False, failed)
            substituted = (
                (True if failed else False if succeeded else None)
                if skipped
                else _outcome(inner, False, closer, None, known, pipefail)
            )
        # One in a `${x:+...}` operand may never run, so its status is unknown.
        substituted = None if closed.optional else substituted
        if closed.split:
            head = (closed.outer + "x", len(code) + 1)
        failed = closed.failed
        return closed

    def ended() -> None:
        """Mark every open substitution as one a command in it ended."""
        nonlocal head, substituted
        for opened in frames[1:]:
            opened.split = True
        head, substituted = None, None

    def split(leads: bool, operator: str) -> None:
        """End the current command at *operator* (`;` is "", a newline "\\n"): keep it,
        then take its status, its `set -e` change and whether -e exits on it."""
        nonlocal failed, succeeded, known, errexit, pipefail, exited, defining, exempt
        nonlocal scopes, spans, deferred, prior
        words = _leading(code, frames[0].start_pattern)
        # The status the previous command left, which `&&` and `||` run on.
        before = (failed, succeeded)
        nested = len(frames) > 1
        # A definition runs only outside a function body, and a head after the first
        # is in its body, as in `f() { false() { :; }; }`.
        outside = all(k != "()" for k, *_ in frames[0].bodies)
        # Until a command ends in its outermost `$(...)`, `code` starts with the outer
        # command, as in `if x=$(a; b)`, whose leading words open its compounds.
        outer = head is None and not (nested and frames[1].split)
        # Whether the body an `elif`, `else` or case pattern here ends was known to run.
        ending = (frames[0].bodies or [("", True, "")])[-1][1]
        kept, cleared, closer = _guard(frames, code, failed, succeeded, not outer)
        # A substitution's own compounds are tracked on its frame, from its own text.
        if nested and head is None:
            subwords = _leading(command_text(), False)
            closer = _bodies(frames[-1], subwords, succeeded, False, failed)
        # Bash ignores -e in a subshell joined to `&&` or `||`, negated or a condition;
        # elsewhere one -e stopped skips the rest of it, as in `(false; apply)`.
        current = command_text()
        negation = NEGATED.match(current, _last_pipeline(current, leads)[1])
        ignored = bool(operator in ("&&", "||") or negation or frames[0].condition)
        stopped = [
            (start, end, depth, stop)
            for start, end, _, _, depth, stop in spans
            if stop is not None and not ignored
        ]
        offset = len(kept) - len(code)
        for start, end, _, stop in stopped if not frames[0].depth else []:
            lines[stop:] = [_skip(line) for line in lines[stop:]]
            kept = (
                kept[: offset + start]
                + " " * (end - 1 - start)
                + kept[offset + end - 1 :]
            )
        lines.extend([hidden(kept)] if code.strip() else [])
        for _, _, depth, stop in stopped if frames[0].depth else []:
            deferred.append((stop, depth, len(lines)))
        # A failure in a branch not known to run ends with it, as a later one may run.
        branch = bool(code.strip()) and (leads or words[:1] in (["elif"], ["else"]))
        if branch and not ending:
            depth, end = frames[0].depth, len(lines) - 1
            deferred = [
                (at, d, end if d == depth and stop is None else stop)
                for at, d, stop in deferred
            ]
        if any(depth > frames[0].depth for _, depth, _ in deferred):
            closer = settle(closer, operator)
        if (code.strip() or operator != "\n") and not kept.lstrip().startswith("||"):
            text = command_text(masked(closer, leads, ignored))
            status = _outcome(text, leads, closer, substituted, known, pipefail)
            failed, succeeded = status is True, status is False
            # A compound ending on such a failure ends exempt (`{ false && :; }`), but
            # not a subshell or one stage of several, as in `{ false && :; } | false`.
            stage, start = _last_pipeline(text, leads)
            negated = NEGATED.match(text, start)
            whole = stage == start and frames[0].closed[2] != "|"
            closes = bool(set(words) & CLOSERS) and whole
            exempt = bool(exempt if closes else negated) or operator in ("&&", "||")
            exempt = exempt or (closes and frames[0].closed[2] == "!")
            # A definition in a substitution runs in a child shell, not this one.
            heads = [] if nested else [word for word in words if word.startswith("()")]
            if outside and heads:
                known -= _redefined(heads[:1])
                defining = heads[0][2:].split("(")[0].split()[-1]
                own[defining], calls[defining] = frozenset(), ()
            # A call in a subshell, a pipeline or a substitution redefines nothing here.
            runs = [] if nested else _call_words(text, leads)
            name = (runs or [""])[0]
            if outside and not heads:
                known -= called(name)
            elif defining:
                own[defining] |= _redefined(heads[outside:])
                calls[defining] += (tuple(runs),) if runs else ()
            # A `set` in a function body runs only when it is called.
            if len(frames) == 1 and all(k != "()" for k, *_ in frames[0].bodies):
                errexit, pipefail = _set_options(text, leads, errexit, pipefail)
                errexit, pipefail = options(name, errexit, pipefail)
            # An `exit` known to run, outside a subshell, pipeline or function body,
            # ends the step whatever -e is, as in `exit 0; apply`.
            certain = prior in ("", "\n") or {"&&": before[1], "||": before[0]}.get(
                prior, False
            )
            if (
                runs[:1] == ["exit"]
                and "exit" not in own
                and certain
                and not nested
                and not frames[0].parens
                and len(_stages(text, 0)) == 1
                and all(k != "()" and r and m != "|" for k, r, m in frames[0].bodies)
                and exited is None
            ):
                exited = len(lines)
            if operator in ("", "\n") and errexit and failed and exited is None:
                exited = len(lines) if _exits(frames, kept, exempt) else None
                # In a compound, -e stops the step only as its close shows: bash ignores
                # it in one joined to `&&` or `||`, as in `{ false; apply; } || :`.
                apart = nested or exempt or frames[0].parens or frames[0].condition
                scope = scopes[-1] if scopes and not nested else None
                if scope and not (exempt or frames[0].condition) and scope.stop is None:
                    at_level = frames[0].depth == scope.depth
                    scope.stop = len(lines) if at_level else None
                held = any(end is None for *_, end in deferred)
                if exited is None and not (held or apart) and frames[0].depth:
                    deferred.append((len(lines), frames[0].depth, None))
        failed, succeeded = failed and not cleared, succeeded or cleared
        for scope in scopes:
            scope.start = None
        spans, frames[0].closed = [], ("", False, "")
        prior = operator
        ended()

    def settle(closer: bool | None, operator: str) -> bool | None:
        """Judge the failures held in the compound that closed, and return its status:
        a piped or background one ends only its own subshell."""
        nonlocal deferred, exited
        kind, ran, mode = frames[0].closed
        stages = _stages(command_text(), 0)[1:]
        depth = frames[0].depth
        inner = [entry for entry in deferred if entry[1] > depth]
        deferred = [entry for entry in deferred if entry[1] <= depth]
        if operator in ("&&", "||") or mode == "!" or kind == "()":
            return closer
        for at, _, end in inner:
            if end is None and (mode == "|" or stages or not ran):
                # Whether or not the shell goes on, nothing after the failure runs.
                end = len(lines) - 1
                # One known to run in a pipeline fails, unless sent to the background.
                piped = mode == "|" or any(p for _, p in stages)
                closer = True if ran and piped and all(p for _, p in stages) else closer
            if depth:
                deferred.append((at, depth, end))
            elif end is None:
                exited = at
            else:
                lines[at:end] = [_skip(line) for line in lines[at:end]]
        return closer

    def hidden(kept: str) -> str:
        """*kept* as a skipped line when it is in a function body, which runs only
        when called; an apply there counts nowhere."""
        inside = any(k == "()" for f in frames for k, *_ in f.bodies)
        return _skip(kept) if inside else kept

    while i < n:
        ch, frame = run[i], frames[-1]
        quote = frame.quote
        # A substitution opened in a `${...}` operand may never run.
        optional = frame.optional or frame.braces > 0 or frame.quoted > 0
        # An unquoted newline ends a command at any `$(` depth, since bash runs each
        # line inside one, and the heredocs opened in that frame follow it in turn.
        if ch == "\n" and quote is None and frame.optional:
            code, i = code + ch, i + 1
            for heredoc in frame.heredocs:
                i = _heredoc_end(run, i, *heredoc)
            frame.heredocs = []
            continue
        if ch == "\n" and quote is None:
            # A newline right after `||` keeps its list going, so the `||` stays, and
            # one after a lone `|` or `|&` keeps its pipeline going.
            pending = code if code.strip() == "||" or PIPED_ON.search(code) else ""
            # A later line's `}`, `then` or `do` reads the status this line left.
            if not pending:
                split(frames[0].start_pattern, "\n")
            code, i, glued = pending, i + 1, -1
            for heredoc in frame.heredocs:
                i = _heredoc_end(run, i, *heredoc)
            frame.heredocs = []
            continue
        # Inside backticks bash pairs `\`` and `\\` first, even within quotes.
        backticked = run[i + 1 : i + 2] in ("`", "\\") and any(
            f.closer == "`" for f in frames
        )
        if ch == "\\" and (quote != "'" or backticked):
            # Bash drops a backslash-newline outside single quotes, joining the lines;
            # inside `$'...'` a backslash escapes the next character, `'` included.
            joined = run.startswith("\n", i + 1)
            code += " " if joined else run[i : i + 2]
            glued = -1 if joined else len(code)
            i += 2
            continue
        if ch == "$" and quote in (None, '"') and run.startswith("{", i + 1):
            frame.braces += quote is None
            frame.quoted += quote is not None
            code, i = code + "${", i + 2
            continue
        if ch == "$" and quote is None and run.startswith("'", i + 1):
            frame.quote = "$'"
            code, i = code + "$'", i + 2
            continue
        # `$((`, and a bare `((` closed by `))`, open arithmetic, closed by its frame's
        # last `)`; any other bare `((` is two subshells.
        if ch == "$" and quote in (None, '"') and run.startswith("(", i + 1):
            frames.append(
                _Frame(
                    arithmetic=run.startswith("(", i + 2) and _arithmetic(run, i + 1),
                    closer=")",
                    optional=optional,
                    outer=status_text(),
                    failed=failed,
                    start=len(code) + 2,
                )
            )
            code, i = code + "$(", i + 2
            continue
        # `<(...)` and `>(...)` put a path into the word they are part of.
        if (
            ch in "<>"
            and quote is None
            and not frame.arithmetic
            and run.startswith("(", i + 1)
        ):
            frames.append(
                _Frame(
                    closer=")",
                    outer=status_text(),
                    failed=failed,
                    start=len(code) + 2,
                    process=True,
                    optional=optional,
                )
            )
            code, i = code + run[i : i + 2], i + 2
            continue
        if (
            ch == "("
            and quote is None
            and not frame.arithmetic
            and run.startswith("(", i + 1)
            and _arithmetic(run, i)
        ):
            frames.append(_Frame(arithmetic=True, closer=")", command=True))
            code, i = code + "(", i + 1
            continue
        # A backtick substitution, unquoted or in `"..."`, ends at the next backtick.
        if ch == "`" and (frame.closer == "`" or quote in (None, '"')):
            closing = frame.closer == "`"
            if closing:
                close()
            else:
                frames.append(
                    _Frame(
                        closer="`",
                        outer=status_text(),
                        failed=failed,
                        start=len(code) + 1,
                        optional=optional,
                    )
                )
            code, i = code + ch, i + 1
            glued = len(code) if closing else glued
            continue
        # In a `${...}` inside `"`, a `"` opens a quote of its own and `}` closes it.
        if quote == '"' and ch in '"}' and frame.quoted > (frame.nested or [0])[-1]:
            if ch == '"':
                frame.nested.append(frame.quoted)
            else:
                frame.quoted -= 1
        elif quote == '"' and ch == '"' and frame.nested:
            frame.nested.pop()
        # An unpaired `'` (`echo it's`) takes later lines into one string in bash too,
        # so quote state carries across lines and such a step hides its apply from both.
        elif quote:
            frame.quote = None if ch == quote[-1] else quote
            frame.quoted = 0 if frame.quote is None else frame.quoted
        elif ch in "'\"":
            frame.quote = ch
        elif ch == "}" and frame.braces:
            frame.braces -= 1
        # A pattern's `)` ends the pattern, and its optional leading `(` pairs nothing.
        elif ch == ")" and frame.pattern:
            frame.pattern = False
        elif ch == "(" and not frame.pattern:
            frame.parens += 1
            # The line's own `{` or `if` before it counts, as in `{ (false; true); }`.
            words = _leading(code, frame.start_pattern)
            depth = frame.depth + sum(COMPOUND_DEPTH.get(w, 0) for w in words)
            if len(frames) == 1:
                scopes.append(
                    _Scope(
                        errexit,
                        pipefail,
                        known,
                        dict(own),
                        dict(calls),
                        defining,
                        len(code),
                        max(0, depth),
                    )
                )
        elif ch == ")" and frame.parens:
            frame.parens -= 1
            if len(frames) == 1 and scopes:
                scope = scopes.pop()
                # A function head's empty `()` is no subshell.
                if scope.start is None or code[scope.start + 1 :].strip():
                    span = (scope.start or 0, len(code) + 1, pipefail, known)
                    spans.append((*span, scope.depth, scope.stop))
                errexit, pipefail, known = scope.errexit, scope.pipefail, scope.known
                own, calls, defining = scope.own, scope.calls, scope.defining
        # Inside an open `case`, an unpaired `)` ends a pattern, not the substitution.
        elif ch == ")" and frame.closer == ")" and not frame.cases:
            glued = -1 if close().command else len(code) + 1
        # `;;`, `;&` and `;;&` end a case clause, so a pattern comes next.
        elif ch == ";" and frame.cases and run.startswith((";;", ";&"), i):
            frame.pattern = True
        elif (
            ch == "#"
            and len(code) != glued
            and (not code or code[-1].isspace() or code[-1] in ";|&()<>")
        ):
            end = run.find("\n", i)
            end = n if end < 0 else end
            # Bash finds a backtick substitution's end (a backtick no backslash
            # escapes) first, so it ends a comment too.
            tick = UNESCAPED_TICK.search(run, i, end) if frame.closer == "`" else None
            i = end if tick is None else tick.end() - 1
            continue
        # `[[` opens a test where a command starts, and a `]]` word (after a space
        # or a grouping `)`) closes it.
        elif (
            quote is None
            and not frame.arithmetic
            and (bracket := TEST_BRACKET.match(run, i))
            and (_starts_command(code) if bracket[1] == "[[" else frame.conditional)
            and (
                bracket[1] == "[[" or not code or code[-1].isspace() or code[-1] == ")"
            )
        ):
            frame.conditional = bracket[1] == "[["
        # In a pattern `case` is text and `esac` closes; elsewhere each counts only
        # where a command starts, never in arithmetic, where `case` is a variable.
        elif (
            not frame.arithmetic
            and (cased := CASE_WORD.match(run, i))
            and (cased[1] == "esac" if frame.pattern else _starts_command(code))
        ):
            opening = cased[1] == "case"
            frame.cases = max(0, frame.cases + (1 if opening else -1))
            frame.pattern = opening
        # Inside arithmetic, `<<` is a shift, never a heredoc.
        elif (
            ch == "<"
            and not frame.arithmetic
            and (opened := SHELL_HEREDOC.match(run, i))
        ):
            # Any quoting in the word, a backslash included, keeps the body as written.
            word = opened.group(2)
            marker = WORD_QUOTING.sub(_unquote, word)
            # Bash keeps `\x01` and `\x7f` in a marker with `'` or `"` quoting as its
            # own quote bytes, so no line closes it; no line holds a newline either.
            if set(marker) & {"\x01", "\x7f"} and re.search("['\"]", word):
                marker = "\n"
            frame.heredocs.append((marker, bool(opened.group(1)), marker != word))
        # Bash runs the commands `;`, `&&` and `||` join in turn, so each is a line.
        if (
            quote is None
            and not frame.arithmetic
            and not frame.braces
            and not frame.optional
            and (ch == ";" or run.startswith(("&&", "||"), i))
            and not (frame.conditional and ch != ";")
        ):
            # Bash runs what `&&` joins after a success and `||` after a failure; only
            # `false` is known to fail, and a skipped command keeps the status it found.
            operator = "" if ch == ";" else run[i : i + 2]
            split(frames[0].start_pattern, operator)
            # Review note: any other command counts as succeeding, so an apply after
            # `cmd ||` stays skipped; it runs only when `cmd` fails, never every run.
            skipped = (operator == "||") != failed if operator else False
            code, glued = ("|| " if skipped else ""), -1
            i += 1 if ch == ";" else 2
            continue
        code += ch
        i += 1
    if code.strip():
        split(frames[0].start_pattern, "\n")
    # Nothing after a command `set -e` exits on runs.
    if exited is not None:
        lines[exited:] = [_skip(line) for line in lines[exited:]]
    return lines


def _skip(line: str) -> str:
    """*line* as a skipped line, which runs nothing: an `||` in front, once."""
    return line if line.lstrip().startswith("||") else "|| " + line


def _read_loop(line: str) -> tuple[list[str], str] | None:
    """A `while ... read` opener on *line*: the assignment and redirection words before
    its `read` command (so `FOO=read` is no `read`), and the rest of its line."""
    for opened in WHILE.finditer(line):
        i, words = opened.end(), []
        while not (read := READ.match(line, i)):
            redirect = REDIRECTION.match(line, i)
            start = redirect.end() if redirect else i
            end = _word_end(line, start)
            if end == start or not (redirect or ASSIGNMENT.match(line, i)):
                break
            words.append(line[i:end])
            i = _skip_space(line, end)
        if read:
            return words, line[read.end() :]
    return None


def _read_prefix(words: list[str]) -> tuple[str | None, list[str]]:
    """A read's prefix words: the characters its line splits at (the `IFS` it assigns
    last, else whitespace, None when that expands) and its redirections."""
    split: str | None = None
    redirections: list[str] = []
    assigned = False
    for word in reversed(words):
        if not (assignment := ASSIGNMENT.match(word)):
            # A `<(...)` or `>(...)` operand is the path bash passes in its place.
            redirect = REDIRECTION.match(word)
            if redirect and word[redirect.end() :][:2] in ("<(", ">("):
                word = word[: redirect.end()] + "/dev/fd/63"
            redirections.insert(0, word)
        elif assignment[1] == "IFS" and not assigned:
            value, assigned = word[assignment.end() :], True
            expands = EXPANSION.search(LITERAL_PART.sub("", value)) or (
                TILDE_PREFIX.search(WORD_QUOTING.sub("\0", value))
            )
            split = None if expands else WORD_QUOTING.sub(_unquote, value)
    return (split if assigned else " \t\n"), redirections


def _unquote(part: re.Match[str]) -> str:
    """One quoted part of a word as bash reads it, with `$'...'` escapes decoded."""
    ansi, *rest = part.groups()
    return "".join(filter(None, rest)) if ansi is None else _ansi_c(ansi)


def _ansi_c(text: str) -> str:
    """The text of a `$'...'` string with its escapes (`\\x4f`, `\\n`) decoded and
    every other character, non-ASCII included, kept as written."""
    # Bash builds the string as bytes, so `\\xc3\\xa9` is the UTF-8 `é`.
    decoded, end = b"", 0
    for match in ANSI_ESCAPE.finditer(text):
        decoded += text[end : match.start()].encode() + _ansi_escape(match)
        end = match.end()
    return (decoded + text[end:].encode()).decode("utf-8", "surrogateescape")


def _ansi_escape(match: re.Match[str]) -> bytes:
    """One `$'...'` escape as the bytes bash gives it: `\\x` and octal one byte each,
    `\\u` and `\\U` a character in UTF-8; an unknown one keeps its backslash."""
    wide = match["hex4"] or match["hex8"]
    octal, control, other = match["oct"], match["ctl"], match[0]
    if match["hex"] or octal:
        return bytes([int(match["hex"], 16) if match["hex"] else int(octal, 8) & 0xFF])
    if wide:
        code = int(wide, 16)
        return (chr(code) if code <= 0x10FFFF else other).encode(
            "utf-8", "surrogatepass"
        )
    if control:
        return b"\x7f" if control == "?" else bytes([ord(control) & 0x1F])
    letter = other[1]
    return ANSI_SIMPLE.get(letter, letter if letter in "\\'\"?" else other).encode()


def _starts_command(code: str) -> bool:
    """Whether a word after *code* starts a command: first on its line, or after an
    operator or a keyword such as `then` that itself starts a command."""
    before = code.rstrip()
    if not before or before[-1] in ";|&()`":
        return True
    # A keyword glued to an operator (`true;then`) is a word of its own.
    last = re.split(r"[\s;|&()`]", before)[-1]
    return last in COMMAND_KEYWORDS and _starts_command(before[: -len(last)])


def _heredoc_end(run: str, i: int, marker: str, tabs: bool, quoted: bool) -> int:
    """The index after the exact marker line (`<<-` strips tabs) closing a heredoc whose
    body starts at *i*; an unquoted body joins backslash-newlines before that test."""
    line = ""
    while i < len(run):
        end = run.find("\n", i)
        end = len(run) if end < 0 else end
        line, i = line + run[i:end], end + 1
        if not quoted and (len(line) - len(line.rstrip("\\"))) % 2:
            line = line[:-1]
            continue
        if (line.lstrip("\t") if tabs else line) == marker:
            return i
        line = ""
    return len(run)


def _read_names(opener: tuple[list[str], str] | None, roots: list[str]) -> set[str]:
    """The variables a `while ... read` opener assigns (else `REPLY`), skipping options
    and redirections; none when it reads another file or descriptor than the loop's."""
    if opener is None:
        return set()
    # A descriptor number touching its `<` or `>` becomes `@N`, set apart from a
    # numeric word, which shlex would otherwise read the same.
    split, redirections = _read_prefix(opener[0])
    # Bash applies a redirection before `read` as it does one after it.
    text = IO_NUMBER.sub(r"@\1", " ".join([*redirections, opener[1]]))
    # shlex reads `$'\n'` as `$\n`, so decode it into a plain quoted string first.
    text = ANSI_C.sub(lambda m: shlex.quote(_ansi_c(m[1])), text)
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        words = iter(list(lexer))
    except ValueError:
        return set()
    longest = max(map(len, roots), default=0)
    names: list[str] = []
    previous, array = "", ""
    for word in words:
        if word and set(word) <= set(lexer.punctuation_chars):
            # A redirection (`<&0`, `2>/dev/null`) takes its operand; any other
            # operator ends the command.
            if not set(word) & set("<>"):
                break
            operand = next(words, "")
            # One replacing its input (no descriptor, or 0) other than `<&0` reads
            # something other than the listing.
            stdin = previous == "@0" or not previous.startswith("@")
            if "<" in word and stdin and (word, operand) != ("<&", "0"):
                return set()
            previous = ""
            continue
        if word.startswith("-"):
            # The first option letter taking an argument takes the rest of the word,
            # or the next word when it ends this one (`-pRoot`, `-rp Root`).
            taking = next((k for k, c in enumerate(word) if c in READ_ARGUMENT), None)
            if taking is not None:
                argument = word[taking + 1 :] or next(words, "")
                letter = word[taking]
                # `-N`, a short `-n`, a `-d` other than newline and a `-u` other than 0
                # (another descriptor) read no whole listed root.
                if (
                    letter == "N"
                    or (
                        letter == "n"
                        and not (argument.isdigit() and int(argument) > longest)
                    )
                    or (letter == "d" and not argument.startswith("\n"))
                    or (letter == "u" and argument != "0")
                ):
                    return set()
                # Only the last `-a` array is filled, which `$roots` names too.
                if letter == "a" and READ_NAME.fullmatch(argument):
                    array = argument
        elif READ_NAME.fullmatch(word):
            names.append(word)
        previous = word
    # Bash splits a line at IFS characters: `-a` gives each word its own element,
    # and the first of several names takes one word, so a root split there fits neither.
    spaced = any(split is None or set(root) & set(split) for root in roots)
    if array:
        return set() if spaced else {array, f"{array}[0]"}
    if spaced and len(names) > 1:
        return set()
    return set(names[:1]) or {"REPLY"}


def _applies_listing(lines: list[str], roots: list[str]) -> bool:
    """Whether a step applies each listed root: a `while read` loop fed the listing,
    piped or by its `done <` from the file it wrote, applies the root it reads."""
    for k, line in enumerate(lines):
        listed = LISTED.search(line)
        # A skipped line (`|| ...`) writes and pipes no listing.
        if not listed or line.lstrip().startswith("||"):
            continue
        out, piped, body = listed.group(1), line[listed.end() :], k + 1
        # A line ending in `|` continues on the next, which then opens the loop.
        if out is None and not piped.strip() and body < len(lines):
            piped, body = lines[body], body + 1
        # A piped listing feeds the loop it goes into; a written one, a later loop.
        first = _leading(piped, False)[:1] == ["while"]
        opener = _read_loop(piped) if out is None and first else None
        if out is None and not opener:
            continue
        inside, applies, names = out is None, False, _read_names(opener, roots)
        nested = 0
        for later in lines[body:]:
            if not inside:
                runs = out is not None and not later.lstrip().startswith("||")
                opener = _read_loop(later) if runs else None
                inside, names = opener is not None, _read_names(opener, roots)
                continue
            done = DONE.match(later)
            # A loop opened in the read loop ends at its own `done`.
            if done is None or nested:
                applies |= bool(_apply_root_names(later) & names)
                opens = sum(word in LOOPS for word in _leading(later, False))
                nested += opens - (done is not None)
            elif applies and done.group(1) == out:
                return True
            else:
                inside, applies = False, False
    return False


def _line_applies(line: str) -> bool:
    """Whether *line* runs an apply: at its start, or after a lone `|`, `|&` or `&`;
    a skipped line (`|| ...`) runs none."""
    if line.lstrip().startswith("||"):
        return False
    return any(_apply_at(line[:end], start) for start, end in _starts(line))


def _starts(line: str) -> list[tuple[int, int]]:
    """Where each command on *line* starts and where its text ends: each in its
    pipeline, and in a `$(...)`, backtick or `<(...)`, up to its closer."""
    opened = [[0, len(line)]]
    todo = [(0, len(line))]
    while todo:
        i, end = todo.pop()
        found: list[list[int]] = []
        while i < end:
            i = max(_word_end(line[:end], i, found), i + 1)
        # A backtick's text is a script of its own, so a `$(` in it opens a command.
        opened += found
        todo += [(start, stop) for start, stop in found if line[start - 1] == "`"]
    # Review note: a pipeline inside a substitution ends at its closer, so the text
    # after `echo "$(true) | terraform apply"` stays quoted and runs nothing.
    return [(start, end) for at, end in opened for start, _ in _stages(line[:end], at)]


def _apply_root_names(line: str) -> set[str]:
    """The variables each apply on *line* takes as its root, read at that apply, as in
    `terraform_apply_root.sh "$root"`, never from another command in its pipeline."""
    if line.lstrip().startswith("||"):
        return set()
    applies = [_apply_at(line[:end], start) for start, end in _starts(line)]
    roots = [
        VARIABLE_ROOT.match(line, apply.end() - len(APPLY_SCRIPT))
        for apply in applies
        if apply
    ]
    return {root["braced"] or root["bare"] for root in roots if root}


def _apply_at(line: str, i: int) -> re.Match[str] | None:
    """The apply command at *i*, past its leading keywords, case pattern, redirections
    and assignments, each one shell word, as in `X=$(echo apply) true`."""
    while True:
        if lead := APPLY_LEAD.match(line, i):
            i = lead.end()
        elif redirect := REDIRECTION.match(line, _skip_space(line, i)):
            i = _word_end(line, redirect.end())
        elif (
            ASSIGNMENT.match(line, start := _skip_space(line, i))
            and (end := _word_end(line, start)) > start
        ):
            i = end
        else:
            return APPLY.match(line, i)


def _shell_options(shell: str | None) -> tuple[bool, bool]:
    """Whether a step's shell starts with `-e` and with pipefail, from the flags of
    the line GitHub runs: its own for a named shell, else the custom command's."""
    return _flags(SHELL_LINES.get(shell, shell or "").split()[1:], False, False)


def _off(node: dict[str, Any]) -> bool:
    """Whether a job's or step's `if:` turns it off."""
    return re.sub(r"\s", "", str(node.get("if", ""))).lower() in OFF


def _runs_apply(
    name: str, spec: dict[str, Any], roots: list[str], shell: str | None = None
) -> bool:
    """Whether a job that is on runs an apply command in a step that is on (*shell* is
    the workflow's default); the terraform job's must apply the listed roots."""
    if _off(spec):
        return False
    shell = ((spec.get("defaults") or {}).get("run") or {}).get("shell") or shell
    steps = [
        _commands(step.get("run") or "", *_shell_options(step.get("shell") or shell))
        for step in spec.get("steps") or []
        if not _off(step)
    ]
    if name == TERRAFORM_JOB:
        return any(_applies_listing(lines, roots) for lines in steps)
    return any(_line_applies(line) for lines in steps for line in lines)


def _job_root(spec: dict[str, Any]) -> str | None:
    """A job's TF_ROOT as a repo path: set in its env, or exported to $GITHUB_ENV by a
    step that plans an archived copy (the gateway job, since PR 3040)."""
    root = (spec.get("env") or {}).get("TF_ROOT")
    if root:
        return str(root)
    for step in spec.get("steps") or []:
        exported = EXPORTED_ROOT.search(step.get("run") or "")
        if exported:
            return exported.group(1)
    return None


def _entries(repo: Path) -> list[dict[str, str]]:
    """The registry's [[roots]] entries, in file order."""
    return list(tomllib.loads((repo / REGISTRY).read_text()).get("roots", []))


def _block(text: str, start: int) -> str:
    """The brace-balanced block whose opening brace ends at *start*."""
    depth = 1
    for i in range(start, len(text)):
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        if depth == 0:
            return text[start:i]
    return text[start:]


def _string_end(text: str, i: int) -> int:
    """The index after the quoted string opening at `text[i]`, stepping over `${...}`
    and `%{...}` templates and the strings, heredocs and comments in them."""
    n = len(text)
    i += 1
    while i < n and text[i] not in '"\n':
        if text[i] == "\\" or text.startswith(("$${", "%%{"), i):
            i += 2 if text[i] == "\\" else 3
        elif text.startswith(("${", "%{"), i):
            i, depth = i + 2, 1
            while i < n and depth:
                if text[i] == '"':
                    i = _string_end(text, i)
                    continue
                opened = HCL_HEREDOC.match(text, i)
                if opened:
                    marker = re.escape(opened[1])
                    # Review said a plain `<<EOT` closes only on an unindented marker,
                    # but HCL trims the line before comparing, and Terraform 1.x closes
                    # `<<EOT` on an indented `  EOT`, so both forms allow the spaces.
                    ending = re.compile(rf"^[ \t]*{marker}[ \t]*$", re.M)
                    found = ending.search(text, opened.end() + 1)
                    i = n if found is None else found.end()
                    continue
                if text.startswith("/*", i):
                    close = text.find("*/", i + 2)
                    i = n if close < 0 else close + 2
                    continue
                if text.startswith(("//", "#"), i):
                    close = text.find("\n", i)
                    i = n if close < 0 else close + 1
                    continue
                depth += {"{": 1, "}": -1}.get(text[i], 0)
                i += 1
        else:
            i += 1
    return i + 1


def _strip_comments(text: str) -> str:
    """The HCL text with every comment blanked to spaces (newlines kept), skipping
    strings and heredoc bodies, so offsets and lines still match the file."""
    out, i, n, heredoc = list(text), 0, len(text), None
    while i < n:
        line_end = text.find("\n", i)
        line_end = n if line_end < 0 else line_end
        if heredoc is not None:
            heredoc = None if text[i:line_end].strip() == heredoc else heredoc
            i = line_end + 1
            continue
        ch = text[i]
        if ch == '"':
            i = _string_end(text, i)
            continue
        if ch == "#" or text.startswith("//", i):
            end = line_end
        elif text.startswith("/*", i):
            close = text.find("*/", i + 2)
            end = n if close < 0 else close + 2
        else:
            if ch == "\n":
                opened = HEREDOC.search("".join(out[text.rfind("\n", 0, i) + 1 : i]))
                heredoc = opened.group(1) if opened else None
            i += 1
            continue
        for j in range(i, end):
            if out[j] != "\n":
                out[j] = " "
        i = end
    return "".join(out)


def _own_lines(body: str) -> str:
    """The lines of a comment-free block body at its own depth, without nested
    objects, lists or heredocs, so only the resource's own attributes are read."""
    kept: list[str] = []
    depth, heredoc = 0, None
    for line in body.splitlines():
        if heredoc:
            heredoc = None if line.strip() == heredoc else heredoc
            continue
        if depth == 0:
            kept.append(line)
        depth += sum(map(line.count, "{[(")) - sum(map(line.count, "}])"))
        opened = HEREDOC.search(line)
        heredoc = opened.group(1) if opened else None
    return "\n".join(kept)


def _destroyed_secret_versions(repo: Path, directory: str) -> list[str]:
    """Each secret version in *directory* that an apply replacing it would destroy."""
    found = []
    for tf in sorted((repo / directory).glob("*.tf")):
        text = _strip_comments(tf.read_text())
        for match in SECRET_VERSION.finditer(text):
            if not KEPT.search(_own_lines(_block(text, match.end()))):
                where = tf.relative_to(repo).as_posix()
                name = f"google_secret_manager_secret_version.{match.group(1)}"
                found.append(
                    f"{where}: {name} strands a revision mounting it when replaced; "
                    'set deletion_policy = "ABANDON"'
                )
    return found


def problems(repo: Path = REPO_ROOT) -> list[str]:
    """Each way the registry and infra/ disagree, or a version strands its revision."""
    roots = find_roots(repo)
    entries = _entries(repo)
    applies = _applied_roots(repo)
    named = {entry.get("path", "") for entry in entries}
    found = [
        f"{root} is a Terraform root that {REGISTRY} does not name"
        for root in sorted(roots - named)
    ]
    for entry in entries:
        path = entry.get("path", "")
        job, exempt = entry.get("job"), str(entry.get("exempt", "")).strip()
        if path not in roots:
            found.append(f"{path} is in {REGISTRY} but is not a Terraform root")
        elif job and exempt:
            found.append(f"{path} names both a job and exempt")
        elif not job and not exempt:
            found.append(f"{path} names neither a job nor exempt with its reason")
        elif job and applies is not None and not _applies(applies, job, path):
            found.append(f"{path} names job {job}, which does not apply it")
    for directory in sorted(_tf_dirs(repo)):
        found += _destroyed_secret_versions(repo, directory)
    return found


def _applies(applies: dict[str, str | None], job: str, path: str) -> bool:
    """Whether *job* applies *path*: the terraform job applies every root it is named
    for, and any other job applies only the one root its TF_ROOT names."""
    return job in applies and (job == TERRAFORM_JOB or applies[job] == path)


def deployed(repo: Path = REPO_ROOT) -> list[str]:
    """The roots Deploy's terraform job applies, in registry order."""
    entries = _entries(repo)
    return [
        e["path"] for e in entries if e.get("job") == TERRAFORM_JOB and e.get("path")
    ]


def main(argv: list[str] | None = None) -> int:
    """`check` prints an error annotation per problem; `deploy` lists the roots."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["check", "deploy"])
    parser.add_argument("--repo", type=Path, default=REPO_ROOT)
    args = parser.parse_args(argv)
    if args.command == "deploy":
        print("\n".join(deployed(args.repo)))
        return 0
    found = problems(args.repo)
    for problem in found:
        print(f"::error title=Terraform root not deployed::{problem}")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
