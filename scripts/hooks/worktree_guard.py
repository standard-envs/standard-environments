#!/usr/bin/env python3
"""PreToolUse hook for Claude Code and Codex: refuse worktrees outside `.worktrees/`.

Reads the hook event on stdin and prints a deny decision, or nothing to allow.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

# `git worktree add` options that take a value, so their value is not the path.
_VALUED_OPTIONS = {"-b", "-B", "--reason"}
# git's global options written with their value as the next word.
_VALUED_GLOBALS = {"-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}
_SHELLS = {"sh", "bash", "zsh"}
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_HEREDOC = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z0-9_.-]+)\2")
# Words that run the command after them, so `command git …` and `then git …` are git.
_PREFIXES = {"env", "command", "exec", "nohup", "time", "builtin", "nice", "!", "{"}
_PREFIXES |= {"if", "then", "else", "elif", "while", "until", "do"}
# `env` options that take the next word, as `env --help` lists them.
_ENV_VALUED = {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}


def _command_text(event: dict[str, object]) -> str:
    """The shell command an event runs, whichever tool sent it; empty if none."""
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return ""
    command = tool_input.get("command", tool_input.get("cmd"))
    if isinstance(command, list):
        return shlex.join(str(part) for part in command)
    return command if isinstance(command, str) else ""


def _main_checkout(directory: Path) -> Path | None:
    """The repository's main checkout for *directory*, or None outside a repo."""
    result = subprocess.run(
        [
            "git",
            "-C",
            str(directory),
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return Path(result.stdout.strip()).parent if result.returncode == 0 else None


def _resolve(word: str, here: Path) -> Path | None:
    """*word* as an absolute path from *here*; None if only the shell can resolve it."""
    for name, value in (("PWD", str(here)), ("HOME", str(Path.home()))):
        word = word.replace("${" + name + "}", value).replace("$" + name, value)
    if "$" in word or "`" in word:
        return None
    try:
        return (here / Path(word).expanduser()).resolve()
    except RuntimeError:  # an unknown `~user` stays literal in bash too
        return (here / word).resolve()


def _git_arguments(words: list[str]) -> list[str] | None:
    """The words after `git` when *words* runs git, past `VAR=value` and prefixes."""
    index = 0
    while index < len(words) and (
        _ASSIGNMENT.match(words[index]) or words[index] in _PREFIXES
    ):
        index += 1
        if words[index - 1] != "env":
            continue
        while index < len(words) and words[index].startswith("-"):
            index += 2 if words[index] in _ENV_VALUED else 1
    if index < len(words) and Path(words[index]).name == "git":
        return words[index + 1 :]
    return None


def _skip_heredocs(command: str, index: int, pending: list[tuple[bool, str]]) -> int:
    """The index past the heredoc bodies that start at the line break at *index*."""
    for strip_tabs, delimiter in pending:
        while index < len(command):
            end = command.find("\n", index + 1)
            line = command[index + 1 : len(command) if end < 0 else end]
            index = len(command) if end < 0 else end
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                break
    pending.clear()
    return index


def _strip_comments(command: str) -> str:
    """*command* without comments or heredoc bodies, which bash never runs."""
    kept: list[str] = []
    quote = ""
    heredocs: list[tuple[bool, str]] = []
    arithmetic = 0  # open `$((`, where `<<` is a shift, not a heredoc
    index = 0
    while index < len(command):
        char = command[index]
        if not quote and command.startswith("$((", index):
            arithmetic += 1
        elif not quote and arithmetic and command.startswith("))", index):
            arithmetic -= 1
        if char == "\n" and not quote and heredocs:
            index = _skip_heredocs(command, index, heredocs)
            kept.append("\n")
            index += 1
            continue
        heredoc = None if quote or arithmetic else _HEREDOC.match(command, index)
        if heredoc and not command.startswith("<<<", index):
            heredocs.append((heredoc.group(1) == "-", heredoc.group(3)))
            index = heredoc.end()
            continue
        if char == "\\" and quote != "'" and index + 1 < len(command):
            # A backslash-newline joins the lines, as bash does outside single quotes.
            if command[index + 1] != "\n":
                kept.append(command[index : index + 2])
            index += 2
            continue
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char == "#" and (not kept or kept[-1][-1:] in " \t\n;&|()"):
            end = command.find("\n", index)
            index = len(command) if end < 0 else end
            continue
        kept.append(char)
        index += 1
    return "".join(kept)


def _segments(command: str) -> list[list[str]]:
    """The simple commands in *command*, split at operators; `(` and `)` stand alone."""
    lexer = shlex.shlex(
        _strip_comments(command).replace("\n", " ; "),
        posix=True,
        punctuation_chars=";&|()",
    )
    lexer.whitespace_split = True
    lexer.commenters = ""
    segments: list[list[str]] = [[]]
    try:
        for token in lexer:
            if token and set(token) <= set(";&|()"):
                for char in token:
                    segments.extend([[char], []] if char in "()" else [[]])
            else:
                segments[-1].append(token)
    except ValueError:  # bash still runs the complete lines before a broken one
        segments.pop()
    return [words for words in segments if words]


# This catches an agent's mistaken placement, not deliberate evasion: forms no one
# writes by mistake (`--git-dir` from outside the repo, a `cd` into a missing
# `.worktrees/`, a symlinked `.worktrees/`, a redirection before the path) are left
# to the rule itself.
def _worktree_targets(command: str, cwd: Path) -> list[tuple[Path | None, Path]]:
    """Each `git worktree add` target in *command*: (resolved path, git's directory)."""
    targets: list[tuple[Path | None, Path]] = []
    outer: list[Path] = []
    for words in _segments(command):
        # A `cd` inside `( … )` ends with the subshell.
        if words == ["("]:
            outer.append(cwd)
            continue
        if words == [")"]:
            cwd = outer.pop() if outer else cwd
            continue
        # A `bash -lc '<script>'` wrapper (how Codex runs commands) is its script.
        if (
            len(words) >= 3
            and Path(words[0]).name in _SHELLS
            and words[1].startswith("-")
            and "c" in words[1]
        ):
            targets.extend(_worktree_targets(words[2], cwd))
            continue
        if words[:1] == ["cd"] and len(words) > 1:
            cwd = _resolve(words[1], cwd) or cwd
            continue
        rest = _git_arguments(words)
        if rest is None:
            continue
        here: Path | None = cwd
        while rest and rest[0].startswith("-"):
            option, rest = rest[0], rest[1:]
            if option == "-C" and rest:
                here, rest = _resolve(rest[0], here) if here else None, rest[1:]
            elif option in _VALUED_GLOBALS and rest:
                rest = rest[1:]
        if rest[:2] != ["worktree", "add"]:
            continue
        if (
            here is None
        ):  # a shell-built `-C` cannot be checked, like a shell-built path
            targets.append((None, cwd))
            continue
        arguments = iter(rest[2:])
        for word in arguments:
            if word in _VALUED_OPTIONS:
                next(arguments, None)
            elif not word.startswith("-"):
                targets.append((_resolve(word, here), here))
                break
    return targets


def decide(event: dict[str, object]) -> str | None:
    """The refusal reason for a misplaced `git worktree add`, or None to allow it."""
    cwd = Path(str(event.get("cwd") or Path.cwd()))
    for target, here in _worktree_targets(_command_text(event), cwd):
        checkout = _main_checkout(here)
        if checkout is None:
            continue
        allowed = (checkout / ".worktrees").resolve()
        if target is None:
            return (
                f"Worktrees go only under {allowed}/ (CLAUDE.md Git rule 1); "
                "a path built by the shell ($var, $(...)) cannot be checked, "
                "so write it literally."
            )
        if target != allowed and allowed not in target.parents:
            return (
                f"Worktrees go only under {allowed}/ (CLAUDE.md Git rule 1); "
                f"use {allowed}/{target.name} instead of {target}."
            )
    return None


def main() -> int:
    """Read one hook event from stdin and print a deny decision when it is refused."""
    try:
        event = json.load(sys.stdin)
        reason = decide(event) if isinstance(event, dict) else None
    except Exception:  # noqa: BLE001 - a guard that cannot judge a call lets it run
        return 0
    if reason:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": reason,
                    }
                }
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
