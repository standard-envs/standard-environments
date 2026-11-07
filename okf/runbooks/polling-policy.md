---
type: runbook
title: "Source and configuration polling inventories"
description: "Review recurring source waits and deployment configuration."
resource: "scripts/polling_policy.py"
tags: [runbook, testing, polling]
sources:
  - "scripts/polling_policy.py"
  - "scripts/polling_policy.json"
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
---

This stage scans indexed runtime files in one selected language and compares
candidates with the reviewed rows in `scripts/polling_policy.json`. Run
`uv run python scripts/polling_policy.py --language python --inventory` to print
candidates, or choose `--language javascript` for JavaScript, TypeScript and Astro.
Omit `--inventory` to compare the selected language with the ledger. The explicit
language is required. Git HEAD never supplies an allowance; new, increased and
removed sites require a reviewed ledger change. Comparison aggregates by path,
symbol, kind and count: changing a Python wait or configuration setting's delay
without changing that identity is not detected and requires manual review.
Temporary CLI checks copy the scanner package from the checkout, so they include
all modules imported by the executable.

Automatic whole-runtime pre-push enforcement remains pending. The shell scanner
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
Generator body aliases are resolved syntactically, not at later consumption.
Armed signal timers with nonzero recurring intervals are also candidates.

JavaScript candidates include intervals, direct recursive timeouts, loop waits and
enabled refetch intervals. Template expressions retain executable code while
literal text, comments and simple TypeScript type bodies are masked without
moving offsets. Astro scans frontmatter and script blocks, excluding HTML
comments. Paired JSX text is masked, while brace expressions remain executable.
Simple unbraced loop bodies, repeated loop headers, generic owners, optional timer
calls and direct recursive calls are recognized. Class and object names qualify
method owners; class-qualified self-calls require a static method, and bounded
nested destructuring is recognized in parameters. Deferred callbacks do not inherit the registering
loop; Promise executors, directly invoked functions and callbacks on array literals
run immediately. Unknown callback receivers, complex unbraced statements, indirect
recursion, dynamic bindings and complex JSX require manual review. Shorthand query
intervals in object values are candidates unless an adjacent constant is visibly
disabled; method-form options are candidates, while arguments and destructuring only
read an option. Literal Astro script types follow browser JavaScript and module
types; dynamic types remain candidates for review. Complex type annotations,
bindings and parameter nesting remain manual review. The configuration selection
owns non-Python settings, including retained Zero authorization settings.

Explicit `addEventListener` callbacks do not inherit an enclosing owner's direct
recursion. Other deferred callbacks can contain retry cycles, so their relationship
to an enclosing owner remains a candidate for manual review.

`--language shell` selects shell loops in shell scripts, extensionless shell hooks,
Makefiles and shell-form Docker RUN/CMD/ENTRYPOINT instructions, including bare
RUN heredoc scripts. It also selects
non-docstring Python literals with their function owner and JavaScript template
literals with an embedded-shell owner, excluding comments and Astro HTML text.
Python/JavaScript language selections keep their own syntax candidates separate.
Quoted data, shell arithmetic and exec-form Docker arguments are excluded;
command substitutions retain their executable loops. Here-document bodies with
literal identifier delimiters are data, except `$()` expansions in unquoted bodies
and bodies directly passed to literal `sh` or `bash` commands. Direct local helper
calls from loops include their waits under the helper owner; indirect call chains,
dynamic command names, backtick expansions and other delimiters require manual review.
Shell commands fed to another program through a Docker heredoc remain data.
Docker instruction options and continued comment lines follow the instruction parser.
Decoded TOML/YAML commands and deployment schedules belong to the configuration selection.

`--language config` selects non-Python settings, decoded TOML tasks and YAML
workflow/Compose commands, Terraform `.tf` scheduler resources, `.timer`
systemd units, and Compose and Docker health probes. YAML is composed as nodes
without constructing objects; recursive aliases stop at a cycle, and unparseable
YAML stops the check.
Literal workflow job steps and composite action steps use their selected shell;
Python runs use the Python scanner. Other YAML `run` fields remain data. Workflow
expressions are masked, not evaluated. Make exported
conditional settings and literal environment values are included.
Literal scalar and list Compose entrypoints are combined with command arguments;
an entrypoint's own shell script takes precedence over those arguments.
Null entrypoints use the omitted-entrypoint path; image-provided entrypoints need
manual review. Literal Bash `--noprofile`, `--norc`, `--posix`, `--login`,
`--restricted` flags followed by short `-e`, `-u`, `-x` flags before `-c` are
recognized; other invocation option forms need manual review.
Literal `post_start`, `pre_stop` and `pre_start` hook commands are scanned
independently of the service entrypoint; Compose version support varies by hook.
Compose runs post-start and pre-stop hook argument vectors directly, so a bare
scalar does not imply a shell; hook image-provided entrypoints need manual review.
Shell setting candidates require an assignment or export position, including Bash
declarations with `-x` and combined `-rx`, `-xr`, `-gx` or `-xg`. Other declaration
option forms require manual review. Literal `env` supports `-i`, `--ignore-environment`,
`-u NAME`, `--unset NAME`, `--unset=NAME` and a terminal `--`; other options require
manual review. Dotenv settings allow spaces around `=`; JavaScript
environment settings include literal logical assignments.

Schedule and health-probe identities include their recorded cadence and probe,
including Compose startup cadence. Dockerfile healthchecks use the last declaration
in each build stage; image-inherited checks need manual review. Literal workflow
service health flags are recorded; options with unknown separate arguments or dynamic
expressions need manual review. Literal fixed-date calendar deadlines, including
named zones, are excluded; other calendar expressions are reviewed as schedules. Systemd timer
drop-ins and Terraform JSON files require manual review.
Terraform provisioner commands also require manual review; no tracked `.tf` file
currently uses `local-exec` or `remote-exec`.
Terraform scheduler identities contain cron text but not `time_zone`; changing a
timezone changes execution times and requires manual review.
Settings such as `pollInterval` and Zero authorization intervals use aggregate
site and count identities: changing their value without changing that identity is
not detected and requires manual review. A matching row does not authorize an
outstanding implementation. Configuration rows do not remove Zero guards.

TOML task `run_windows`, custom shells and shebang-selected interpreters require
manual review; decoded `run` strings are currently scanned as shell. Dynamic
expressions, custom workflow shells, and Terraform schedule values
computed elsewhere require manual review. A GitHub cron trigger alone does not
establish polling: review the scheduled job's actual state reads. The inventory
cannot establish absence of polling through generated code or dependencies.
