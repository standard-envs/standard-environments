---
id: 208
title: RETIRED — superseded by P1 110 (the diagnostics store)
spec: "§8.4f (D19), §8.1a"
depends_on: []
estimate: —
---

## Retired

This ticket was written before P1's numbering was settled and duplicates **P1 110**
(`../p1/`) — the diagnostics store: hint-curve points and
summaries, failure attributions, gate history, and discrimination, all category B, joined by
digest, plus the `diagnostics/<digest>.json` export shape §8.1a puts in a delivered package.
P1's 111 (graded hinting) and 112 (failure-mode analysis) write into it.

Nothing was lost. Everything 208 scoped is inside 110, including the two invariants that
matter commercially: diagnostics join on **digest**, and a new version — or a fork — inherits
none (§5.3d, §8.4g).

**Depend on 110 instead.** In this wave that is [207](207-delivery-package-and-skus.md) (the
diagnostics SKU) and [210](210-benchmark-suite-composition.md) (diagnostics required for
benchmark eligibility), both repointed.

The number is left standing rather than reused, so that a later 208 cannot quietly mean
something else in anyone's notes.
