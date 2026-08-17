---
id: 002
title: Pin Harbor 0.21.0 and assert our digest against Harbor's own output
spec: "§3.1, §1.6, D11, open question 2"
depends_on: [001]
estimate: S
---

## Context
`bundles.collect_hashed_files` is a hand reimplementation of Harbor's
`publisher/packager.py`, chosen so the API need not import all of Harbor to index a bundle.
That buys independence and owes a conformance check: if Harbor changes the algorithm, our
`tasks.digest` silently stops matching what Harbor writes into every trial's `lock.json`,
and trials stop resolving to tasks. The spec asks for exactly this ("pin the Harbor version
in CI, run the full example-task suite against each upgrade").

## Scope
In:
- Pin the Harbor version in one place (a `harbor` optional extra or a constant plus a
  documented pin) and record it in `README.md`.
- A conformance test that, when `harbor` is importable, imports Harbor's own packager and
  asserts it produces the same digest as ours over at least three fixture trees
  (empty-ish task, task with `steps/`, task with a `.gitignore`); skipped with a clear
  reason when Harbor is absent.
- A version-drift assertion: the test fails loudly if the installed Harbor version differs
  from the pin, rather than passing against an unpinned Harbor.

Not in:
- Vendoring or forking Harbor (open question 2, not this wave).
- Running Harbor's full example task suite in CI — record it as a follow-up.

## Acceptance
```
uv run pytest services/api/tests/test_bundles.py -q -k harbor_conformance
```
passes with Harbor installed, and reports `SKIPPED (harbor not installed)` without it —
never silently passes. `uv run python -c "import harbor; print(harbor.__version__)"` must
print the pinned version, and the pinned value must appear in exactly one place in the repo
(`grep -rn "0\.21\.0" --include=pyproject.toml --include=*.py .` returns the pin plus the
test that reads it, and nothing else).

## Notes
- The existing pin-against-reality test is `test_digest_matches_harbors_own` in
  `services/api/tests/test_bundles.py` — it compares against a digest Harbor wrote once.
  This ticket upgrades that from a frozen fixture to a live cross-check.
- Harbor source for comparison: `/Users/djb/Projects/datasets/harbor`, `harbor/publisher/packager.py`.
- Installed Harbor's version can also be read from any corpus `lock.json` — see
  `services/api/src/ge_api/services/ingest.py:628` (`detect_harbor_version`).

## Review

- **The "pin" was a range.** `harbor>=0.21.0,<0.22` would silently accept 0.21.4. What we
  actually depend on is Harbor's content-digest algorithm, and a patch release changing it
  makes `tasks.digest` stop matching what Harbor writes into every lock.json — with no error
  anywhere. Now `harbor==0.21.0`.
- **Ticket assumption corrected:** `Packager` is not instantiable (`Packager() takes no
  arguments`). `collect_files` and `compute_content_hash` are staticmethods taking `task_dir`.
- **Improved on the ticket's scope.** Harbor exposes `compute_content_hash`, so the test
  compares the *actual digest* as well as the file set, not just the file set. The set
  comparison is kept because it names which file diverged; a bare hash comparison cannot.
- **The pin is read, never restated.** The test parses it from `ge-core/pyproject.toml` via
  tomllib. A hardcoded constant in a test keeps asserting the old number after a bump, so the
  drift check would pass while drifting.
- Harbor's optional extra is now installed in the workspace. Assumption stated: a conformance
  test that always skips proves nothing, so the extra must be present for CI to mean anything.
  `importorskip` still degrades cleanly where it is absent.
- Deferred (outside this ticket's diff): running Harbor's full example-task suite on upgrade,
  which the ticket itself records as a follow-up.
