---
type: runbook
title: "Source polling inventories"
description: "Review recurring Python, JavaScript, TypeScript, Astro and shell waits."
resource: "scripts/polling_policy.py"
tags: [runbook, testing, polling]
sources:
  - "scripts/polling_policy.py"
  - "scripts/polling_policy.json"
  - "scripts/polling_guard/common.py"
  - "scripts/polling_guard/python.py"
  - "scripts/polling_guard/javascript.py"
  - "scripts/polling_guard/shell.py"
  - "cli/tests/test_polling_guard_shell.py"
  - "cli/tests/test_polling_guard_javascript.py"
  - "cli/tests/test_polling_guard_python.py"
  - "cli/tests/test_polling_guard_contract.py"
---

This stage scans indexed runtime files in one selected language and compares candidates with the
reviewed rows in `scripts/polling_policy.json`. Run
`uv run python scripts/polling_policy.py --language python --inventory` to print
candidates, or choose `--language javascript` for JavaScript, TypeScript and Astro.
Omit `--inventory` to compare the selected language with the ledger. The explicit
language is required. Git HEAD never supplies an allowance; new, increased and
removed sites require a reviewed ledger change.

Automatic pre-push enforcement and deployment configuration remain pending. The Shell
scanner checks Python string literals under their owner; docstrings are excluded. A matching row does not
approve an outstanding polling implementation. Reasons identify removal debt,
retry, expiry, resource sampling, event batching, security or blocking work.
F-string interpolations use placeholders; their runtime values are not reconstructed.

Python AST traversal recognizes named schedules, loop sleeps and timed waits.
Function, lambda and comprehension bindings shadow timing imports; defaults and
outer iterables execute in the enclosing scope. One-shot callback deadlines are
excluded; callback timers inside loops and direct self-rescheduling remain
candidates, as do waits in directly recursive functions. Dynamic aliases and
indirect callback cycles require manual review. The scanner is a syntax guard,
not proof that an implementation avoids polling.
Armed signal timers with nonzero recurring intervals are also candidates.

JavaScript candidates include intervals, direct recursive timeouts, loop waits and
enabled refetch intervals. Template expressions retain executable code while
literal text, comments and simple TypeScript type bodies are masked without
moving offsets. Astro scans frontmatter and script blocks, excluding HTML
comments. Simple unbraced loop bodies and generic arrow owners are recognized.
Deferred callbacks do not inherit the loop that registers them; Promise executors
and directly invoked arrows run immediately. This lexical scan does not parse
complex unbraced control statements or indirect recursion. Environment settings
remain outside this stage, including production Zero authorization configuration.

`--language shell` selects shell loops in shell scripts, extensionless shell hooks,
Makefiles and shell-form Docker RUN/CMD/ENTRYPOINT instructions, including bare
RUN heredoc scripts. It also selects
non-docstring Python literals with their function owner and JavaScript template
literals with an embedded-shell owner, excluding comments and Astro HTML text.
Python/JavaScript language selections keep their own syntax candidates separate.
Quoted data, shell arithmetic and exec-form Docker arguments are excluded;
command substitutions retain their executable loops. Here-document bodies with
literal identifier delimiters are data, except `$()` expansions in unquoted bodies.
Backtick expansions and other delimiter forms require manual review.
Shell commands fed to another program through a Docker heredoc remain data.
The Docker instruction is removed before its shell prefix is scanned.
Decoded TOML/YAML commands and deployment schedules arrive with the configuration stage.
