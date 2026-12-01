---
type: runbook
title: "Coverage map"
description: "Run every suite under coverage on demand, time every test, and list tests that cover no line another test misses."
resource: "scripts/coverage_map.py"
tags: [runbook, testing, tooling]
timestamp: "2026-11-30T21:30:00Z"
status: stable
sources:
  - "scripts/coverage_map.py"
  - "cli/tests/test_coverage_map.py"
  - "scripts/run_zero_tests.py"
  - "services/zero/package.json"
  - "Makefile"
related:
  - "okf/runbooks/pre-push-reviews.md"
---

`make coverage` runs the pytest, web Vitest and Zero suites under coverage, then
`make coverage-map` summarizes them once all three finish, even under `make -j`. Reports
go to `COVERAGE_DIR`, which defaults to `~/.cache/ge-coverage/<worktree folder>`, so two
worktrees never share one, and never the repo; a relative value is made absolute first. Each suite's recipe clears its own output first, so a failed run leaves no stale
report. `coverage-map` summarizes whichever suites ran. Coverage is report-only: no push, merge or gate
reads it, and nothing sets a threshold (Dave, STA-107, 2026-11-30).

## Targets

| Target | What it runs | Writes |
|---|---|---|
| `coverage-py` | `bounded_suite.py gate --suite-lock packages services cli` with `make test-py`'s markers | `py/.coverage.*`, one file per process |
| `coverage-web` | `vitest run` with the V8 provider over `web/src` and `web/scripts` | `web/coverage-summary.json` |
| `coverage-zero` | `scripts/run_zero_tests.py --script test:coverage` under one suite-lock slot, on the Zero gate's migrated database | `zero/lcov.info` |
| `coverage-map` | `scripts/coverage_map.py report` | `report.json` |

A red test does not stop the other suites (the recipes ignore the test command's exit
status), and Vitest writes its report on failure. Read the run's own output for failures.

## Times

Each recipe writes its suite's wall-clock seconds to `<suite>/wall_seconds`. The pytest
run passes `--durations=0 --durations-min=0` and keeps its output in `py/run.log`; Vitest
adds its JSON reporter as `web/results.json`. `report.json` gives each suite a `times`
section: total test seconds, seconds and test count per file (slowest first), and every
test's seconds, slowest first. A test's seconds add its setup, call and teardown, and a chunk the runner
repeats a file at a time keeps the repeat's times. Zero gets its wall time only.
`coverage-map` prints each suite's wall time and its 20 slowest files.

## How the Python run is measured

pytest-cov alone cannot measure a lane run: every five-file chunk is its own pytest
process, and pytest-cov rewrites one `.coverage` file at each process's end.
`coverage_map.py rc` instead writes a config with `parallel = true`, and the target passes
it in `COVERAGE_PROCESS_START`. coverage's own `a1_coverage.pth` then starts measuring
in every Python process, chunks and their subprocesses alike, and each writes its own data file.
`report` combines them.

The config's `source` list is every `src/` tree under `packages/`, `services/` and `cli/`
that holds a Python module, found on disk, so a new package is measured with no edit.
Files no test imports count as uncovered.

## Redundancy

The config sets `dynamic_context = test_function`, so the data records which test ran each
line. `report.json`'s `python` section lists:

- `no_unique_lines`: tests whose every covered line is covered by some other test too.
- `identical_footprints`: groups of tests that cover exactly the same lines.
- `no_unique_by_file`: the first list counted per test file.

A test on either list is a candidate, not a duplicate: it may assert a different outcome
on the same lines. Read it beside the tests it overlaps before deleting it. A context is
named by its module, any class and the function, so parametrized cases share one entry.
The report takes the test file from the dotted part that names one (`tests.test_x.fn` is
`test_x`), drops contexts of source functions whose names only start with `test`, and
reports a stem two test files share as `ambiguous: <stem>`. Lines run at import time belong
to no test.
