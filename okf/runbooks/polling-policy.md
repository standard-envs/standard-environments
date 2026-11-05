---
type: runbook
title: "Runtime polling inventory"
description: "Reject new recurring waits while existing polling is replaced with events."
resource: "scripts/polling_policy.py"
tags: [runbook, testing, polling]
sources:
  - resource: "scripts/polling_policy.py"
  - resource: "scripts/polling_policy.json"
  - resource: "cli/tests/test_polling_policy.py"
  - resource: "scripts/run_touched_tests.py"
---

The affected-surface gate selects `cli/tests/test_polling_policy.py` when runtime
source or deployment configuration changes. Its inventory test compares current
source with `scripts/polling_policy.json`; Git HEAD never supplies an allowance.
A new owner, an increased count or a removed wait with a stale row fails the test.
When removing a wait, retire its row in the same change.

Each row names a file, enclosing declaration, wait kind, count, category and reason.
`outstanding` records work still to remove or audit; it grants no approval of its
architecture. Other categories name failure retries, leases and expiry, resource
sampling, blocking deadlines or the shared recovery/event batch contract.
Zero authorization revalidation remains under `security` until secure revocation
hooks have end-to-end proof. Changing the ledger requires code review.

Run `uv run python scripts/polling_policy.py --inventory` to inspect candidates.
This command prints counts and never writes allowances. Run the focused tests
with `uv run pytest cli/tests/test_polling_policy.py -q`.

The scanner covers tracked production Python, JavaScript and TypeScript, operational
shell scripts and configuration under services, packages, CLI source, scripts,
infrastructure, images, web, landing, ramp-up and Git hooks/workflows, plus the root
Makefile and mise configuration. Tests, task/eval fixtures and dependency trees are
outside this runtime inventory. Existing worker architecture tests and web ESLint
remain in force.

Python AST traversal finds loop sleeps, timed loop waits, callback timers and
Temporal schedule declarations; it records each named worker sweep separately.
An indefinite event wait and a deadline outside a loop do not count as polling.
A per-item deadline inside a loop is a candidate whose `blocking` row explains it.
Shell scanning finds literal `while`, `until` and `for` loops with sleeps, including
commands embedded in Python strings, JavaScript templates and configuration.
JavaScript scanning masks comments and strings, then finds intervals, direct
recursive timeouts and timeout calls in block loops. It also counts forced
watchfiles polling and Zero authorization interval settings.

This syntax guard does not prove that polling is absent. Dynamic aliases,
interprocedural waits, indirect or mutually recursive timers, generated commands,
non-block JavaScript loops and timer APIs not named in the scanner still need
review. A replacement wait at the same owner and kind can preserve its count;
review must assess behavior as well as the inventory diff.
