---
type: runbook
title: "Python and JavaScript polling inventories"
description: "Review recurring Python, JavaScript, TypeScript and Astro waits."
resource: "scripts/polling_policy.py"
tags: [runbook, testing, polling]
sources:
  - "scripts/polling_policy.py"
  - "scripts/polling_policy.json"
  - "scripts/polling_guard/common.py"
  - "scripts/polling_guard/python.py"
  - "scripts/polling_guard/javascript.py"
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
Equal-count wait changes within an owner require implementation review; the
counter does not distinguish individual occurrences.

The ledger compares aggregate counts by path, recognized owner and kind. A
same-owner, same-count replacement or interval-value edit still needs code review.

Automatic pre-push enforcement, shell and deployment configuration remain pending. Python string literals are collected with their
owner for a later shell scanner; docstrings are excluded. A matching row does not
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
bindings and parameter nesting remain manual review. Embedded shell literals
and environment settings remain outside this stage, including production Zero
authorization configuration.

Explicit `addEventListener` callbacks do not inherit an enclosing owner's direct
recursion. Other deferred callbacks can contain retry cycles, so their relationship
to an enclosing owner remains a candidate for manual review.
