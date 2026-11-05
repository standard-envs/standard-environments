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
The scanner and gate share `polling_runtime_source` in the existing gate module;
the shared-root gate imports no new scanner module. JSX and extensionless Git
hooks are included. Unscanned root configuration, documentation and tests do not
select this guard, including when its tests mention those paths as examples.

Python AST traversal finds loop sleeps, timed loop waits, callback timers and
Temporal schedule declarations; it records each named worker sweep separately.
Comprehension bodies, later iterables and filters are loop contexts; obtaining
their outer iterable once is not. Timed contexts use the APIs' `delay` and `when`
keywords as well as positional arguments.
Lambda defaults use the enclosing loop context; each lambda body starts without
it and can introduce its own comprehension loop.
An indefinite event wait and a deadline outside a loop do not count as polling.
A per-item deadline inside a loop is a candidate whose `blocking` row explains it.
Shell scanning finds literal `while`, `until` and `for` loops with sleeps, including
commands embedded in Python strings, JavaScript templates and configuration.
JavaScript scanning masks comments and strings, then finds intervals, direct
recursive timeouts and timeout calls in block loops. It also counts forced
watchfiles polling and Zero authorization interval settings.
This includes quoted `refetchInterval` keys, assigned function expressions and
`sleep` calls in JavaScript loops. A separately declared nested callback does not
inherit an outer loop's timer classification. Python docstrings, commented
settings, JavaScript example strings and literal `None` timeouts are excluded.
Deployment settings also recognize adjacent `name`/`value` environment entries
and Docker's space-separated `ENV` form. Production `*.Dockerfile` files have the
same scanner and gate coverage as the default name. Quoted shell hashes remain
data, so they cannot hide later waits. Quoted shell loop keywords are also data,
including across newlines; `$()` command substitutions keep their own quote
context so executed waits remain visible. YAML literal blocks keep quote context
within their indented body; surrounding scalar lines are masked separately.
An assigned function's literal internal
name remains available for direct recursion; flat destructured parameters are
recognized for functions and arrows.
Zero 1.11.1 treats a defined zero interval as due now, so zero remains a security
candidate. Its environment options are numeric and default to 300 seconds when
absent; the word `undefined` is invalid environment input. Passing actual
JavaScript `undefined` to its runtime constructor is a separate API. Reasons must be
nonempty strings, and validated policy state retains only the positive counts.

This syntax guard does not prove that polling is absent. Dynamic aliases,
interprocedural waits, indirect or mutually recursive timers, generated commands,
non-block JavaScript loops and timer APIs not named in the scanner still need
review. Shell here-documents, backtick substitutions and `case` patterns are not
parsed as shell grammar. Nested destructuring and computed JavaScript names also
remain outside this lexical scanner. A replacement wait at the same owner and kind can preserve its count;
review must assess behavior as well as the inventory diff.
