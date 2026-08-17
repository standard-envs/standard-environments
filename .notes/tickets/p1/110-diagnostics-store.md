---
id: 110
title: The diagnostics store — versioned, joined by digest, built to be sold
spec: "§8.4f, §8.1a, §7.1 category B, D19"
depends_on: [010]
estimate: M
---

## Context
§8.4f is the commercial thesis in one line: "anyone can sell task files; the diagnostics are
what say the files measure something." §8.1a lists the four artifacts that make a delivered
package worth more than its files — hint curve, failure attribution, calibration, gate and
discrimination history — "all per task *version*, joined by digest so they cannot describe a
task that has since changed."

Two of the four have somewhere to live. Calibration has real tables
(`calibration_points`, `calibration_summaries`,
`services/api/src/ge_api/db/tables/grading.py:98` and `:140`) and gate results have one row
per task version (`ValidityGateResult`, `db/tables/tasks.py:189`) — though only the *current*
one, keyed on `task_id`, so history is overwritten rather than accumulated. Hint curves and
failure attribution have nothing at all.

This ticket builds the store before 111 and 112 build the instruments, because the alternative
is two features each inventing their own persistence and a third pass to reconcile them. It
is deliberately the boring half.

## Scope
In:
- **Digest is the join key, everywhere.** §8.4f: diagnostics attach "to the exact task version
  they describe, never to a mutable name." Every table here keys on the bundle digest, and a
  foreign key to `tasks.task_id` is an optimization on top of that, never the identity.
  A revised task gets fresh diagnostics rather than inheriting stale ones — which is the same
  property 109 depends on for forks.
- `hint_curve_points` — per `(digest, rung, model, agent)`: n runs, the per-run scores, the
  aggregate, and the run ids so a number is always traceable back to trials. 111 writes it.
- `hint_curve_summaries` — per `(digest, model)`: the classified curve shape from §8.4e's
  table (`oracle_below_one | baseline_passes | flat_ceiling | flat_floor | monotonic |
  step | non_monotonic`) plus the two scalars §8.4e says to record beyond pass/fail:
  **rung-at-first-pass** (an ordinal difficulty value, fittable to an IRT model before you
  have a population of agents) and **cross-agent variance at L2** (a discrimination proxy).
- `failure_attributions` — per trial: bucket (`task | agent | harness`), mode from §8.4d's
  taxonomy, reasoning, and the cross-model agreement that drove it. 112 writes it.
- `gate_history` — append-only, per `(digest, checked_at)`, so §8.4f's stated purpose holds:
  "a reviewer sees whether a task got better or merely got resubmitted." `ValidityGateResult`
  stays as the current-state row it is; this is the log beside it.
- `discrimination` — per `(digest, model_set)`: how well the task separates stronger from
  weaker models. §8.4f: "a task every model passes or every model fails carries no
  information regardless of how well-authored it is."
- All of it **category B and fully normalized** (§7.1). These are records we write, constrain,
  and join on, so the jsonb heuristic does not apply — and §7.1 is blunt that misapplying
  jsonb here is how `world_settings` happened.
- A read API: `GET /tasks/{task_id}/diagnostics` returning everything measured for that
  version, with explicit "not measured" rather than nulls-that-look-like-zeros. The
  difference matters at the point of sale.
- Export shape. §8.1a puts `diagnostics/<digest>.json` in the delivered package; define that
  serialization here, next to the tables, so the sellable artifact and the stored one cannot
  drift.

Not in:
- Producing any of it. 111 writes hint curves, 112 writes attributions, 107 writes gate
  history, and calibration is P1's review half. This ticket ships empty tables, their
  constraints, and the reader.
- Pricing, listing, or delivery (§8.1, P2). The export *shape* is here; shipping a package is
  not.
- Rewriting `ValidityGateResult`. It works and 009/010 just landed on it.

## Acceptance
```
uv run pytest services/api/tests/test_diagnostics.py services/api/tests/test_migrations.py -q
```
passes, including:
- `test_diagnostics_join_by_digest_not_name` — two versions of the same `org/name` with
  different digests each carry their own diagnostics, and querying by name alone is either
  impossible or explicitly returns both. A silent "latest wins" is the bug this whole design
  exists to prevent.
- `test_revised_task_does_not_inherit_diagnostics` — new digest, empty diagnostics.
- `test_gate_history_is_append_only` — an UPDATE raises. Follow the ledger's precedent
  (`db/tables/ledger.py`, trigger `trg_ledger_entries_append_only`) rather than trusting
  application discipline; the docstring there explains why, and the same reasoning applies.
- `test_not_measured_is_distinguishable_from_zero` — the read API's shape, asserted on the
  response body.
- `test_hint_curve_point_requires_its_trials` — a curve point with no trial ids is refused.
  §8.4e's n≥3–5 floor is only enforceable if a number can be traced to the runs behind it.

```
psql -U ge -d ge -c "\d hint_curve_points" -c "\d failure_attributions" -c "\d gate_history"
```
shows real columns, real enums, real foreign keys, and no jsonb.

The migration round-trip test (`services/api/tests/test_migrations.py`) passes both
directions — this is the ticket in the wave most likely to have a bad downgrade.

## Notes
- Existing category B precedent to copy for docstring register and constraint style:
  `services/api/src/ge_api/db/tables/grading.py` (calibration) and
  `db/tables/ledger.py` (append-only trigger, `LEDGER_APPEND_ONLY_TRIGGER`).
- `ValidityGateResult` is keyed on `task_id` and carries `digest` as a column
  (`db/tables/tasks.py:209-214`), so gate history can be derived from a digest join without
  changing that table.
- `digest_check(...)` already exists as a shared constraint helper — see its uses in
  `db/tables/tasks.py:207` and `db/tables/catalog.py`. Use it rather than hand-rolling the
  `sha256:` format check per table.
- §8.1a's four-artifact table is the acceptance criterion for "is this store complete":
  every row there must have somewhere to live after this ticket.

## Spec gap
**§8.4f says what to persist and never says how to aggregate.** A hint curve is measured
across n≥3–5 runs per rung, and no section states whether a rung's score is the mean, the
median, or the pass rate — three answers that classify curve shapes differently, especially
near the `flat_floor` / `non_monotonic` boundary where the classification triggers a human
review or a blocker. This ticket stores the per-run scores *and* an aggregate with the method
recorded alongside it, so the decision is visible and revisable rather than baked into one
column. Product owes the actual choice.

Second: §8.4f lists discrimination as a stored diagnostic but §8.4e's "open opportunity"
paragraph says the real formalization is the 2PL item-discrimination parameter, which needs
multiple agents and is explicitly named as a gap nobody has filled. The column here holds
whatever 112 computes; the psychometric version is not specified anywhere and should not be
invented in a schema ticket.
