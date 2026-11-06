---
type: runbook
title: "Source and configuration polling inventories"
description: "Review recurring source waits and deployment configuration."
resource: "scripts/polling_policy.py"
tags: [runbook, testing, polling]
sources:
  - "scripts/polling_policy.py"
  - "scripts/polling_policy.json"
  - "scripts/run_touched_tests.py"
  - "scripts/polling_guard/common.py"
  - "scripts/polling_guard/python.py"
  - "scripts/polling_guard/javascript.py"
  - "scripts/polling_guard/shell.py"
  - "scripts/polling_guard/config.py"
  - "cli/tests/test_polling_guard_config.py"
  - "cli/tests/test_polling_guard_shell.py"
  - "cli/tests/test_polling_guard_javascript.py"
  - "cli/tests/test_polling_guard_python.py"
  - "cli/tests/test_polling_guard_contract.py"
  - "cli/tests/test_polling_guard_inventory.py"
---

This guard scans indexed runtime files in the selected domains and compares
candidates with the reviewed rows in `scripts/polling_policy.json`. Run
`uv run python scripts/polling_policy.py --language python --inventory` to print
candidates, or choose `--language javascript` for JavaScript, TypeScript and Astro.
Choose `--language all` to compose all four domains, or omit `--inventory` to
compare the selected language with the ledger. The explicit language is required. Git HEAD never supplies an allowance; new, increased and
removed sites require a reviewed ledger change.

The pre-push gate selects the whole-inventory test for admitted runtime and
configuration changes and the scanner component tests for their own readers.
It loads the runtime classifier from each outbound committed tree when present.
Deleting the inventory test, or changing runtime while it is missing and the policy
is present, fails the gate. The shell scanner
checks Python string literals under their owner; docstrings are excluded.
A matching row does not approve an outstanding polling implementation. Reasons identify removal debt,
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
comments. Paired JSX text is masked while brace expressions remain executable.
Simple unbraced loop bodies, repeated loop headers, generic owners and direct
recursive calls are recognized. Deferred callbacks do not inherit the registering
loop; Promise executors, directly invoked functions and callbacks on array literals
run immediately. Unknown callback receivers, complex unbraced statements, indirect
recursion, dynamic bindings and complex JSX require manual review. Shorthand query
intervals are candidates unless an adjacent constant is visibly disabled. The
configuration selection owns non-Python settings, including Zero authorization settings.

`--language shell` selects shell loops in shell scripts, extensionless shell hooks,
Makefiles and shell-form Docker RUN/CMD/ENTRYPOINT instructions, including bare
RUN heredoc scripts. It also selects
non-docstring Python literals with their function owner and JavaScript template
literals with an embedded-shell owner, excluding comments and Astro HTML text.
Python/JavaScript language selections keep their own syntax candidates separate.
Quoted data, shell arithmetic and exec-form Docker arguments are excluded.
Command substitutions retain their executable loops. Here-document bodies with
literal identifier delimiters are data, except `$()` expansions in unquoted bodies.
Backtick expansions and other delimiter forms require manual review. Shell commands
fed to another program through a Docker heredoc remain data. Decoded TOML/YAML commands
and deployment schedules belong to the configuration selection.

`--language config` selects non-Python environment settings, decoded TOML task and
YAML run/Compose commands, Terraform scheduler resources, repeating systemd timers
and Compose health probes. Quoted descriptions and examples do not enable settings;
actual quoted keys and executable command substitutions remain visible. Disabled
probes are excluded. Each schedule/probe identity retains its cadence so changing
it requires review. These are syntax candidates: state-checking timers remain
outstanding debt, while resource sampling and isolated proof controls retain
source-specific reasons. Configuration rows do not remove production Zero guards.

YAML folded or multiline quoted commands and escapes outside the JSON string
subset require manual review, as do dynamic setting construction and Terraform
schedule values computed elsewhere. The inventory records syntax candidates and
cannot establish the absence of polling through generated code or dependencies.
