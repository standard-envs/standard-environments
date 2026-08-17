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
