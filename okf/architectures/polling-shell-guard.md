---
type: architecture
title: "Shell polling inventory helpers"
description: "Bounded source helpers identify literal repeated shell waits for manual review."
resource: "scripts/polling_guard/shell.py"
tags:
  - architecture
  - tooling
timestamp: "2026-11-07T00:20:00Z"
status: draft
sources:
  - resource: "scripts/polling_guard/shell.py"
  - resource: "scripts/polling_guard/common.py"
covers:
  - "scripts/polling_guard/shell.py"
  - "cli/tests/test_polling_guard_shell_core.py"
---

`shell_sites` reports literal sleep commands inside shell loops, retaining the source
path and caller-supplied owner in each shared `Site` identity. Directly invoked literal
helpers contribute their waits to the calling loop; dynamic names and indirect helper
chains require manual review.

Escaped command characters are normalized before command lookup; leading literal
redirections retain command position, including quoted operands and descriptor copies.
Physical line continuations and quoted newlines retain command context; arithmetic
`for` headers accept compact spelling and a directly following `do`.

Quoted arguments, parameter-expansion data and heredoc data are masked while executable
command substitutions and supported shell-stdin heredocs remain visible. An unquoted
here-document body retains its backtick and `$()` substitutions as the raw text a shell
would run; any quoting in the delimiter word (`<<'E.O.F'`, `<<E'OF'`) suppresses that
expansion. A `$'...'` delimiter decodes its escapes one segment at a time: the named
single-character escapes, `\xHH` and octal below `\x80`. Any other escape (`\u`, `\U`,
`\c`, `\E`, a bare `\x`, a NUL or a byte above `\x7f`) makes the delimiter unreadable,
and the workflow timeout guard refuses the step for a plain delimiter. Literal YAML
command blocks start separate quoting contexts so metadata cannot
quote later commands. Literal path-qualified sh and bash commands can consume stdin
heredocs.
Literal `env` prefixes recognize `-i`, `--ignore-environment`, `-u NAME`,
`--unset NAME`, their attached unset forms, and `--`; other option grammars and dynamic
operands require manual review.

`docker_shell_sites` inspects shell-form RUN, CMD and ENTRYPOINT instructions and
executable RUN heredocs, with backslash continuation handling. Header continuations
and comments are folded outside heredoc bodies; body lines and delimiters stay raw.
JSON exec instructions and custom Docker escape directives require separate
execution-aware review.

These helpers supply candidates to `scripts/polling_guard/inventory.py`, which composes
every scanner for the push check in `okf/runbooks/pre-push-reviews.md`. Python string
literals other than docstrings, and JavaScript template literals, are scanned as embedded shell. A missing candidate does not prove the absence
of polling; dynamic syntax and unsupported shell grammar require manual review.
`shell_commands` reads a step script's own command positions for the CI timeout guard in
`cli/tests/test_ci_timeout_guard.py`; substitutions, inline `case` arms, `[[ ... ]]`
conditions, nested shell strings and forms it cannot place fall to manual review there,
while `shell_sites` keeps the boundaries described above. A command word whose quoted parts are plain
characters (no expansion, escape, newline or operator) contributes those characters
literally - `time"stamp"` reads as `timestamp`, and a `2>"build.log"` target stays its
filename - while a masked word never gains whitespace inside it: a parameter expansion,
a quoted escape, a quoted newline and a quoted space each stay part of their word (the
space with its own marker, so `"time out"` is not read as `timeout`), a parameter
expansion is one opaque word even inside double quotes (its nested quotes are tracked, so
`X="${x:-"a b"}"` keeps its assignment), the `$` of a `$'...'` word is kept in every
masking mode, and a quoted wrapper option is read as the option it is (`command "-v"
timeout` is a lookup). A redirect operator is its own word: `>|` and a descriptor
duplication glued to a redirect keep their operands, an escaped `<`, `>` or `&` is a
filename rather than an operator, `env`'s quoted assignment operands (including ones whose
value is only an expansion or a backtick substitution) are read as assignments, a `#`
comment inside a command substitution hides its `)`, and a wrapper's options are read
across a redirect placed among them. A quoted command
word with an expansion (`"$CMD"`) and a quote nested inside a `$(...)` keep main's
masking and stay manual-review boundaries (#2284). Backtick substitutions, concatenated quoted
command words and process substitutions remain manual review boundaries for `shell_sites`.
Execution prefixes such as exec, nice, nohup, timeout and sudo, including their option
operands, require manual review; ONBUILD and HEALTHCHECK require configuration composition.
Raw indented YAML block scalars require decoding before shell scanning. Multiple stdin
heredoc redirections require manual review of which file descriptor actually supplies
the shell; the helper does not select the effective redirection.
