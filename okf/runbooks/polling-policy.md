---
type: runbook
title: "Python polling inventory"
description: "Review recurring Python waits during the staged polling guard rollout."
resource: "scripts/polling_policy.py"
tags: [runbook, testing, polling]
sources:
  - "scripts/polling_policy.py"
  - "scripts/polling_policy.json"
  - "scripts/polling_guard/common.py"
  - "scripts/polling_guard/python.py"
  - "cli/tests/test_polling_guard_python.py"
  - "cli/tests/test_polling_guard_contract.py"
---

This stage scans indexed runtime Python files and compares candidates with the
reviewed rows in `scripts/polling_policy.json`. Run
`uv run python scripts/polling_policy.py --language python --inventory` to print
candidates, or omit `--inventory` to compare them with the ledger. The explicit
language is required. Git HEAD never supplies an allowance; new, increased and
removed sites require a reviewed ledger change.
Equal-count wait changes within an owner require implementation review; the
counter does not distinguish individual occurrences.

This is not an automatic pre-push guard and does not cover JavaScript, shell or
deployment configuration. Python string literals are collected with their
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
Loop-else uses entry bindings after a guaranteed straight-line break; complex
branch and continue paths remain conservative. Generator body aliases are
resolved syntactically, not at later consumption.
Armed signal timers with nonzero recurring intervals are also candidates.
