---
id: 009
title: Void is not zero — record exceptions in the validity gate
spec: "§3.4, §5.3a, §8.4b"
depends_on: []
estimate: S
---

## Context
The spike found that an exception is categorically different from a 0.0 score: no reward
file was produced, so the trial is **void, not failed**. §8.4b makes this one of four
distinct meanings the gate must surface separately. `validity_gate_results` today records
`nop_reward` and `oracle_reward` as nullable floats and nothing else, so "the nop run
crashed" and "the nop run has not been executed" are both NULL, and "the oracle scored 0.0"
and "the oracle voided" are indistinguishable once a number is written.

## Scope
In:
- Columns on `validity_gate_results` for the void case: `nop_exceptions INT NULL`,
  `oracle_exceptions INT NULL`, and a nullable text `gate_error` for the harness-level
  failure that produced no trial at all.
- The generated `passed` column must require zero exceptions on both rungs in addition to
  the existing five checks.
- A read model that maps the stored row to the four §8.4b outcomes by name, so callers
  (API, CLI, web) do not each re-derive them:
  `not_run | nop_positive | oracle_below_one | void | passing`.
- Make `ge_core.models.task.ValidityGateResult.passed` agree with the database's generated
  expression — the existing docstring is emphatic that a divergence there means the answer
  depends on who is asked.

Not in:
- Running the gate. That is 010.
- Any UI. The read model is API-side.

## Acceptance
```
uv run pytest services/api/tests/ -q -k gate
```
includes:
- `test_void_trial_is_not_a_zero` — a gate row with `nop_reward = NULL, nop_exceptions = 1`
  reports outcome `void` and `passed = false`.
- `test_exceptions_block_pass` — `nop_reward = 0.0, oracle_reward = 1.0, canary, schema,
  quality all true` but `oracle_exceptions = 1` yields `passed = false` in Postgres (assert
  by reading the generated column back, not by computing it in Python).
- `test_never_run_is_distinguishable_from_failed` — `checked_at IS NULL` reports `not_run`.

```
psql -U ge -d ge -c "\d validity_gate_results"
```
shows the new columns and the updated `passed` generation expression.

## Notes
- Table and current generated expression: `services/api/src/ge_api/db/tables/tasks.py:189`
  (the `COALESCE(...)` comment there explains why NULL handling is spelled out — extend it,
  do not replace the reasoning).
- Gate writer: `services/api/src/ge_api/services/bundles.py:444` (`_write_gate`), which
  deliberately leaves nop/oracle NULL because they cost a metered trial.
- Spike evidence for the void case: SPEC §5.3a ("Exceptions 0" and
  `RewardFileNotFoundError`), and the four-row table in §8.4b is the exact vocabulary to use.

## Review

**Acceptance met.** Both commands run verbatim against the real database.

```
$ uv run pytest services/api/tests/ -q -k gate
.....................................                                    [100%]
37 passed, 175 deselected in 2.35s
```

```
$ psql -U ge -d ge -c "\d validity_gate_results"
 nop_exceptions       | integer                  |           |          |
 oracle_exceptions    | integer                  |           |          |
 gate_error           | gate_error               |           |          |
 gate_error_detail    | text                     |           |          |
 passed               | boolean                  | not null | generated always as (
   gate_error IS NULL
   AND COALESCE(nop_exceptions, 0) = 0
   AND COALESCE(oracle_exceptions, 0) = 0
   AND COALESCE(nop_reward = 0.0::double precision, false)
   AND COALESCE(oracle_reward = 1.0::double precision, false)
   AND canary_present AND schema_valid AND quality_check_passed) stored
Check constraints:
    "ck_validity_gate_results_gate_error_detail_requires_code" CHECK (gate_error IS NOT NULL OR gate_error_detail IS NULL)
    "ck_validity_gate_results_nop_exceptions_non_negative" CHECK (nop_exceptions >= 0)
    "ck_validity_gate_results_oracle_exceptions_non_negative" CHECK (oracle_exceptions >= 0)
```

All 294 existing rows still read `passed = false`, with `nop_exceptions` and `gate_error`
NULL on every one — the migration changes what the column *means*, not what any row says.

```
$ make check
uv run ruff check .
All checks passed!
uv run ruff format --check .
217 files already formatted
uv run pytest packages services cli -q -m "not docker"
624 passed, 1 warning in 19.55s
```

`554` before this ticket; `+34` here, the remainder from 005, 007, and 012 landing in the
same working tree. The one warning is alembic's "Computed default on
validity_gate_results.passed cannot be modified", which is the reason
`test_generated_passed_matches_ge_core` exists.

**Shared-worktree note.** Every agent in this wave worked in one working tree on `main`
rather than separate worktrees, so `db/tables/tasks.py`, `schemas.py`,
`ge_core/models/task.py`, and `openapi.json` carry more than one ticket's changes and the
`009:` commit necessarily includes 007's model columns without 007's migration file. The
tip of `main` is green; that single commit in isolation would fail `test_schema_matches_models`
on drift. Two transient red runs during the wave were also tree effects, not 009: a second
alembic head while 012's migration was written against the pre-wave parent, and a rotating
single-test error consistent with R31 (two suites against the shared database at once).

### Decisions taken, and why

- **`gate_error` is a taxonomy, not free text** (Q9.1, overriding the harvest's recommendation
  of free text). SPEC 8.4d requires void trials to be *excluded from metrics*, which means
  counted, and a count over free text is a `LIKE '%image%'` that stops being true the first
  time someone rewords an exception. Nine labels, every one sourced: `reward_file_missing`
  (§5.3a `RewardFileNotFoundError`), `image_unresolvable` / `verifier_failed` /
  `artifact_missing` (§8.4b's three named causes), `judge_unavailable` (§5.3a — a judge API
  error voids the whole trial), `timeout` / `container_crashed` / `credentials_failed`
  (§8.4d harness-attributable), and `harness_error` as an honest catch-all so an unrecognised
  failure is not forced into the nearest wrong bucket.
- **`gate_error_detail TEXT` was added beyond the ticket's column list.** A taxonomy without a
  message throws away the only thing that makes a void debuggable, and `harness_error` in
  particular is useless alone. A CHECK (`gate_error IS NOT NULL OR gate_error_detail IS NULL`)
  stops it becoming the free-text column the taxonomy replaced.
- **`COALESCE(nop_exceptions, 0) = 0`**, per Q9.2, matching the existing `COALESCE(nop_reward =
  0.0, false)` idiom. 010 should write `0` explicitly when a rung ran and threw nothing, so the
  COALESCE stays a safety net rather than the mechanism.
- **`gate_error IS NULL` is a conjunct of `passed` too**, which the ticket's scope did not ask
  for. It is redundant in every row a correct runner can produce (a harness failure leaves both
  rewards NULL), and it is stated anyway so "void implies not passed" is an invariant of the
  table rather than a property of whoever writes to it.
- **Precedence puts `void` above `not_run`**, not below it as the harvest's Q9.3 Option A
  proposed. The ticket's own first acceptance test specifies a row with `nop_exceptions = 1`
  and says nothing about `checked_at`; under the harvest ordering that row reads `not_run`.
  A recorded exception is positive evidence a trial happened and produced nothing, and a NULL
  `checked_at` is only the absence of evidence — presence outranks absence. The full order is
  written once, in `GATE_OUTCOME_PRECEDENCE`, with the reasoning attached.

### Amendments to the ticket

1. **The read model has six values, not five.** With only `not_run | nop_positive |
   oracle_below_one | void | passing`, a row that ran cleanly on both rungs but failed
   `canary_present`, `schema_valid`, or `quality_check_passed` has no name, and the fall-through
   would have to call it `passing` while the database calls it failed — the exact divergence
   this ticket exists to prevent. Added `checks_failed` for that remainder.
   `test_precedence_covers_every_outcome_exactly_once` keeps the vocabulary and the ordering
   from drifting apart.
2. **`test_exceptions_block_pass` writes a row the runner cannot produce**, as the harvest
   noted: `oracle_reward = 1.0` beside `oracle_exceptions = 1` is not a legal state, because a
   trial that threw wrote no reward file. Kept as written, with the docstring saying so — the
   value is that *Postgres* refuses to call it passed, so no future writer can construct a row
   claiming a gate it did not clear.
3. **The `COALESCE` reasoning is at `db/tables/tasks.py:233-248`, not `:189`.** Extended in
   place, as instructed; `:189` is the class declaration.

### Findings not fixed

- **`passing` is unreachable for the whole wave** (Q9.4). `quality_check_passed` is `false` on
  all 294 rows and 010 explicitly declines to run `harbor check`, so no gate can pass — and
  `open_submission` refuses to submit a task whose gate has not passed. The review pipeline is
  therefore closed end to end until the quality check is implemented. This is not a 009 defect;
  009 is where it becomes visible, and the read model reports it honestly rather than lowering
  the bar to a four-check variant.
- **`alembic check` cannot see a divergence in the generated expression.** It warns "Computed
  default on validity_gate_results.passed cannot be modified" and reports no drift, so the
  database and `ge_core.gate_passed` could silently disagree.
  `test_generated_passed_matches_ge_core` writes thirteen representative rows through Postgres
  and compares both `passed` and `outcome` against the Python model. That parity test is the
  only thing holding the two definitions together — do not delete it.
- **Downgrade bug caught by the existing round-trip test.** `op.drop_constraint` re-applies the
  `ck_%(table_name)s_%(constraint_name)s` convention to a name that already carries the prefix,
  truncates the result at 63 characters, and fails on a constraint that does not exist. Fixed
  with `op.f()`; worth knowing before the next migration drops a named constraint.
- **`_write_gate` left alone**, per the harvest. It writes NULL exceptions and NULL
  `gate_error`, which is correct: writing `0` would have the row claim two trials ran and threw
  nothing when none ran at all. `test_ingest_leaves_the_exception_columns_unstated` calls the
  real function and asserts the row reads `not_run`.
- **`services/api/openapi.json` regenerated** (`ValidityGateRead` gains four fields plus
  `outcome`). Nothing in CI or the suite gates on it, so it can drift; that gap belongs to 019.
- **No CLI or web consumer exists yet**, so `gate_outcome` currently has one caller. It lives in
  `ge_core` regardless, because the CLI cannot import `ge_api` and 011 would otherwise re-derive
  the vocabulary.
