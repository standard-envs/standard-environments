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
