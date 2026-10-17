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
    except RuntimeError:
        return None


def _git_arguments(words: list[str]) -> list[str] | None:
    """The words after `git` when *words* runs git, past `VAR=value` and `env`."""
    index = 0
    while index < len(words) and (
        _ASSIGNMENT.match(words[index]) or words[index] == "env"
    ):
        index += 1
    if index < len(words) and Path(words[index]).name == "git":
        return words[index + 1 :]
    return None


def _segments(command: str) -> list[list[str]]:
    """The simple commands in *command*, split at shell operators outside quotes."""
    lexer = shlex.shlex(
        command.replace("\n", " ; "), posix=True, punctuation_chars=";&|"
    )
    lexer.whitespace_split = True
    # A word starting with `#` begins a comment that ends at the line break, as in bash.
    lexer.commenters = ""
    segments: list[list[str]] = [[]]
    in_comment = False
    try:
        for token in lexer:
            if token and set(token) <= set(";&|"):
                segments.append([])
                in_comment = False
            elif in_comment or token.startswith("#"):
                in_comment = True
            else:
                segments[-1].append(token)
    except ValueError:
        return []
    return [words for words in segments if words]


def _worktree_targets(command: str, cwd: Path) -> list[tuple[Path, Path]]:
    """Each `git worktree add` target in *command*: (resolved path, git's directory)."""
    targets: list[tuple[Path, Path]] = []
    for words in _segments(command):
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
        while rest and rest[0].startswith("-") and here is not None:
            option, rest = rest[0], rest[1:]
            if option == "-C" and rest:
                here, rest = _resolve(rest[0], here), rest[1:]
            elif option in _VALUED_GLOBALS and rest:
                rest = rest[1:]
        if here is None or rest[:2] != ["worktree", "add"]:
            continue
        arguments = iter(rest[2:])
        for word in arguments:
            if word in _VALUED_OPTIONS:
                next(arguments, None)
            elif not word.startswith("-"):
                target = _resolve(word, here)
                if target is not None:
                    targets.append((target, here))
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
