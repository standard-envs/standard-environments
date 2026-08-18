---
id: 021
title: Populate the validity-gate rows, and delete the client-side derivation
spec: "§3.4, D19, GateOutcome"
depends_on: [010]
estimate: M
---

## Context
481 of 484 `validity_gate_results` rows have never been checked. Real gate evidence exists for
five tasks only.

Because of that, the UI carries `deriveGateFromTrials`, which reads nop/oracle out of `trials`
instead. SPEC's `GateOutcome` docstring is explicit that clients must not re-derive the
outcome, and the function documents that it defers to the server whenever a real gate row
exists — but it should not need to exist at all.

010 built the gate as a ladder (nop free first, oracle only behind a clean nop), so running it
across the corpus is cheap on the free rung and only spends on tasks that earn it.

## Scope
In:
- Run the gate over the indexed corpus and populate the rows.
- Delete `deriveGateFromTrials` and its call sites once the rows are real.
- Keep the "unmeasured is not passing" invariant the UI now enforces: a reading must never cite
  a rung's score unless that rung produced one.

Not in:
- Paying for oracle across all 480 without a cost decision. nop is free; oracle is not.

## Acceptance
`SELECT count(*) FROM validity_gate_results WHERE checked_at IS NULL` returns 0 for every task
the gate was run against, the UI reads server rows only, and the corpus-wide test asserting no
reading cites an unmeasured rung still passes.
