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
#: script without its read-only `--check`, after any keyword, `case WORD in`, case
#: pattern (`a)`) or `NAME=value` assignment.
APPLY = re.compile(
    r"^\s*(?:(?:then|do|else|elif|if|while|until|!|\{)\s+|\(?[^\s()]+\)\s*"
    r"|case\s+(?:\"[^\"]*\"|'[^']*'|[^\s\"'])+\s+in\s+"
    r"|[A-Za-z_]\w*=(?:\"[^\"]*\"|'[^']*'|[^\s\"'])*\s+)*"
    r"(?:terraform(?:\s+-chdir=\S+)?\s+apply\b"
    r"|\S*terraform_apply_root\.sh\b(?!.*--check))"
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
#: The words closing a compound, which ends with the status its last command left.
CLOSERS = {"}", "fi", "done", "esac"}
#: A function definition's head (`f()`, `function f`), whose body runs only when called.
FUNCTION_HEAD = re.compile(
    r"\s*(?:function\s+[^\s;&|()<>]+(?:\s*\(\s*\))?|[^\s;&|()<>]+\s*\(\s*\))"
)
#: The builtins whose status the scan knows: `false` fails, `true` and `:` succeed.
KNOWN_STATUS = frozenset({"false", "true", ":"})
#: A function a step defines with one of those names, whose status is then unknown.
REDEFINED = re.compile(
    r"(?<![^\s;&|(){}])"
    r"(?:function\s+(false|true|:)(?![^\s;&|()<>])|(false|true|:)\s*\(\s*\))"
)
#: A `!` leading a pipeline, as a whole word.
NEGATED = re.compile(r"\s*!(?![^\s;&|()<>])")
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
    # Open `${...}` expansions, whose `;` ends no command.
    braces: int = 0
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


def _close(frames: list[_Frame]) -> _Frame:
    """Close the innermost substitution; heredocs it opened with no newline inside it
    have their bodies read after the enclosing line."""
    closed = frames.pop()
    frames[-1].heredocs += closed.heredocs
    return closed


def _word_end(code: str, i: int) -> int:
    """Where the shell word at *i* ends: each quote, `$(...)`, `${...}` and backtick
    waits for its own closer, so what is text inside one never closes another."""
    closers: list[str] = []
    while i < len(code):
        ch, top = code[i], closers[-1] if closers else ""
        if top == "'" or (ch == "\\" and top != "'"):
            i += 1 if top == "'" else 2
            if top == "'" and ch == "'":
                closers.pop()
            continue
        if top and ch == top[-1]:
            closers.pop()
        # Review note: `$(` and `${` inside `$'...'` or backticks are text here, so
        # `IFS=$'$('` is one word and the `read` after it is found.
        elif top in ("`", "$'"):
            pass
        # `$'...'` ends at a `'` no backslash escapes, as in `$'it\'s'`.
        elif code.startswith("$'", i) and _unquoted(closers):
            closers.append("$'")
            i += 1
        elif code.startswith(("$(", "${"), i):
            closers.append(")" if code[i + 1] == "(" else "}")
            i += 1
        # `<(...)` and `>(...)` put a path into the word, but are text inside `"`.
        elif ch in "<>" and code.startswith("(", i + 1) and _unquoted(closers):
            closers.append(")")
            i += 1
        # A `'` opens a quote except where a `"` holds it, as in `"${x:-'}"`.
        elif ch in '"`' or (ch == "'" and _unquoted(closers)):
            closers.append(ch)
        elif top == ")" and ch == "(":
            closers.append(")")
        elif not top and (ch.isspace() or ch in ";&|()<>"):
            return i
        i += 1
    return i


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


def _fails(
    code: str,
    pattern: bool,
    failed: bool,
    substituted: bool = False,
    known: frozenset[str] = KNOWN_STATUS,
    pipefail: bool = False,
) -> bool:
    """Whether *code* fails: its last pipeline does when its last command fails, or
    any one with *pipefail*, and a `!` before it inverts a known status."""
    stages = _stages(code, _command_start(code, 0, pattern))
    k = len(stages) - 1
    while stages[k][1]:
        k -= 1
    negated = NEGATED.match(code, stages[k][0])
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
    return status is False if negated else status is True


def _status(
    code: str,
    i: int,
    last: bool,
    failed: bool,
    substituted: bool,
    known: frozenset[str],
) -> bool | None:
    """Whether the command at *i* is known to fail (True) or succeed (False): `false`
    and `true` or `:` if in *known*, a compound's closer as *failed*; else None."""
    words = _words(code, _command_start(code, i, False))
    # A command of only assignments and redirections exits as its last substitution
    # did (*substituted*), and an `&` with nothing after it succeeds.
    if not words:
        return True if last and substituted and code[i:].strip() else None
    if words[0] in CLOSERS:
        return failed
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
    stage, _ = _last_pipeline(code, pattern)
    words = [
        WORD_QUOTING.sub(_unquote, word)
        for word in _words(code, _command_start(code, stage, False))
    ]
    if words[:1] != ["set"]:
        return errexit, pipefail
    options = iter(words[1:])
    for word in options:
        if word[:1] not in "-+" or len(word) < 2 or word == "--":
            break
        named = next(options, "") if "o" in word[1:] else ""
        if "e" in word[1:] or named == "errexit":
            errexit = word[0] == "-"
        if named == "pipefail":
            pipefail = word[0] == "-"
    return errexit, pipefail


def _exits(frames: list[_Frame], kept: str, code: str, pattern: bool) -> bool:
    """Whether a failed command that `;` or a newline ends stops a `set -e` shell: one
    that ran at the top level, unnegated, that closes no compound."""
    # Bash ignores -e in a compound a later line makes a condition or joins to `&&` or
    # `||`, so only the top level is judged here.
    frame = frames[0]
    if len(frames) > 1 or frame.parens or frame.depth or kept.lstrip().startswith("||"):
        return False
    _, start = _last_pipeline(code, pattern)
    return not (NEGATED.match(code, start) or set(_leading(code, pattern)) & CLOSERS)


def _arithmetic(run: str, i: int) -> bool:
    """Whether the `((` at *i* opens arithmetic: its inner `(` closes right before a
    `)`, else bash reads two subshells, as in `((cd a; x) && y)`."""
    depth = 0
    for k in range(i + 1, len(run)):
        depth += {"(": 1, ")": -1}.get(run[k], 0)
        if depth == 0:
            return run.startswith(")", k + 1)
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
    like), past an `||`; *pattern* if a case pattern leads."""
    words: list[str] = []
    i = 0
    while True:
        # A case pattern (`for)`, `(a|b)`) is text, and a compound may follow it.
        if pattern and (patterned := _pattern_end(code, i)) is not None:
            i, pattern = patterned, False
            continue
        # A function's body is a compound after its head (`f() {`).
        if head := FUNCTION_HEAD.match(code, i):
            i = head.end()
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


def _guard(frames: list[_Frame], code: str, failed: bool) -> tuple[str, bool]:
    """A command as the scan keeps it, where what a skipped command opens (`true ||
    {...}`) and a body after a condition that failed (*failed*) keep an `||` in front,
    and whether it closes such a body, which leaves a status of 0."""
    frame, lead = frames[0], code.lstrip().startswith("||")
    opened = len(frames) - 1 + sum(f.parens for f in frames)
    held = frame.held > 0 or 0 <= frame.held_open < frame.start_open
    words = _leading(code, frame.start_pattern)
    frame.depth = max(0, frame.depth + sum(COMPOUND_DEPTH.get(w, 0) for w in words))
    cleared = False
    # An `elif` or `else` ends a body skipped for its condition, and a `then` or `do`
    # after an `if`, `elif` or `while` condition that failed starts one.
    if held and frame.branch and frame.held == 1 and words[:1] in (["elif"], ["else"]):
        frame.held, frame.branch, held = 0, False, False
    elif (
        not (held or lead)
        and failed
        and words[:1] in (["then"], ["do"])
        and frame.condition in SKIPPED_WHEN_FAILED
    ):
        frame.held, frame.branch, held = 1, True, True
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
    return ("|| " + code if held and not lead else code), cleared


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
    substituted = False
    # A builtin the step redefines as a function no longer has a known status.
    known = KNOWN_STATUS - {m[1] or m[2] for m in REDEFINED.finditer(run)}
    # The line a `set -e` shell exits before, after a failed command.
    exited: int | None = None

    def status_text() -> str:
        """The current command's text, rejoined across the substitutions in it."""
        return head[0] + code[head[1] :] if head else code

    def command_text() -> str:
        """The text of the command an operator ends: in a substitution where no command
        ended yet, the substitution's own text, else the current command's."""
        inner = frames[-1]
        if len(frames) > 1 and not inner.arithmetic and not inner.split:
            return code[inner.start :]
        return status_text()

    def close() -> _Frame:
        """Close the innermost substitution, back to the enclosing command's status."""
        nonlocal head, substituted, failed
        closed = _close(frames)
        if not closed.arithmetic and not closed.process:
            inner = code if closed.split else code[closed.start :]
            # Review note: a substitution in a skipped command keeps the status it
            # found, so `true || echo $(:; false) || apply` skips the apply as in bash.
            skipped = inner.lstrip().startswith("||")
            substituted = (
                failed
                if skipped
                else _fails(inner, False, failed, False, known, pipefail)
            )
        if closed.split:
            head = (closed.outer + "x", len(code) + 1)
        failed = closed.failed
        return closed

    def ended() -> None:
        """Mark every open substitution as one a command in it ended."""
        nonlocal head, substituted
        for opened in frames[1:]:
            opened.split = True
        head, substituted = None, False

    def split(leads: bool, operator: str) -> None:
        """End the current command at *operator* (`;` is "", a newline "\\n"): keep it,
        then take its status, its `set -e` change and whether -e exits on it."""
        nonlocal failed, errexit, pipefail, exited
        kept, cleared = _guard(frames, code, failed)
        lines.extend([kept] if code.strip() else [])
        if (code.strip() or operator != "\n") and not kept.lstrip().startswith("||"):
            text = command_text()
            failed = _fails(text, leads, failed, substituted, known, pipefail)
            if len(frames) == 1:
                errexit, pipefail = _set_options(text, leads, errexit, pipefail)
            if operator in ("", "\n") and errexit and failed and exited is None:
                exited = len(lines) if _exits(frames, kept, text, leads) else None
        failed = failed and not cleared
        ended()

    while i < n:
        ch, frame = run[i], frames[-1]
        quote = frame.quote
        # An unquoted newline ends a command at any `$(` depth, since bash runs each
        # line inside one, and the heredocs opened in that frame follow it in turn.
        if ch == "\n" and quote is None:
            # A newline right after `||` keeps its list going, so the `||` stays.
            pending = code if code.strip() == "||" else ""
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
        if ch == "$" and quote is None and run.startswith("{", i + 1):
            frame.braces += 1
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
                    arithmetic=run.startswith("(", i + 2),
                    closer=")",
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
                    )
                )
            code, i = code + ch, i + 1
            glued = len(code) if closing else glued
            continue
        # An unpaired `'` (`echo it's`) takes later lines into one string in bash too,
        # so quote state carries across lines and such a step hides its apply from both.
        if quote:
            frame.quote = None if ch == quote[-1] else quote
        elif ch in "'\"":
            frame.quote = ch
        elif ch == "}" and frame.braces:
            frame.braces -= 1
        # A pattern's `)` ends the pattern, and its optional leading `(` pairs nothing.
        elif ch == ")" and frame.pattern:
            frame.pattern = False
        elif ch == "(" and not frame.pattern:
            frame.parens += 1
        elif ch == ")" and frame.parens:
            frame.parens -= 1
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
    lines += [_guard(frames, code, failed)[0]] if code.strip() else []
    # Nothing after a command `set -e` exits on runs.
    if exited is not None:
        lines[exited:] = [
            line if line.lstrip().startswith("||") else "|| " + line
            for line in lines[exited:]
        ]
    return lines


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
        if not listed:
            continue
        out, piped, body = listed.group(1), line[listed.end() :], k + 1
        # A line ending in `|` continues on the next, which then opens the loop.
        if out is None and not piped.strip() and body < len(lines):
            piped, body = lines[body], body + 1
        # A piped listing feeds the loop it opens; a written one, a later loop.
        opener = _read_loop(piped) if out is None else None
        if out is None and not opener:
            continue
        inside, applies, names = out is None, False, _read_names(opener, roots)
        for later in lines[body:]:
            if not inside:
                opener = _read_loop(later) if out is not None else None
                inside, names = opener is not None, _read_names(opener, roots)
                continue
            done = DONE.match(later)
            if done is None:
                root = VARIABLE_ROOT.search(later)
                named = root and (root["braced"] or root["bare"])
                applies |= bool(_line_applies(later) and named in names)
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
    return any(APPLY.search(line[start:]) for start, _ in _stages(line, 0))


def _shell_options(shell: str | None) -> tuple[bool, bool]:
    """Whether a step's shell starts with `-e` and with pipefail: GitHub's default and
    `sh` set `-e`, its `bash` both, and a custom command its own flags."""
    custom = shell or ""
    return (
        shell in (None, "bash", "sh") or bool(re.search(r"\s-[a-z]*e", custom)),
        shell == "bash" or bool(re.search(r"\s-[a-z]*o\s+pipefail\b", custom)),
    )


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
    return [
        entry["path"] for entry in _entries(repo) if entry.get("job") == TERRAFORM_JOB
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
