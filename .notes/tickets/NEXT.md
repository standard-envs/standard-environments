# Next steps

Written at the end of the P0 night so the thread survives a cold start. Read `PROGRESS.md`
for status, `CLAUDE.md` for the rules and the principal's standing intuitions, and
`questions/DECISIONS.md` plus SPEC §11 for what is already ruled and must not be re-litigated.

## Immediately actionable — no decisions needed

1. **020 — scrub credentials at ingest.** A confirmed leak: the served `/trials/<id>.json`
   carries a raw token, and `scrubber.py` is dead code with no production caller. The UI masks
   at render time only and says so honestly. Also fix the ordering defect at `scrubber.py:188`.
2. **021 — run the gate server-side.** 481 of 484 `validity_gate_results` rows have never been
   checked, which is the only reason the UI carries `deriveGateFromTrials`, a derivation the
   spec forbids. nop is free, so most of this costs nothing. Delete the derivation after.
3. **Reclaim ~70 GB.** `.ge-data/blobs` is 82 GB against a layered package of 11.33 GB — the
   pre-layers tarballs are still there. 005 deferred this until the new path was proven; it is
   proven. Verify every live `archive_digest` resolves BEFORE deleting anything.
4. **Commit atomicity.** `20ce19f` does not build standalone (call site changed without the
   def). Harmless now, but per-commit bisectability is gone for that stretch. Decide whether
   this repo cares; if it does, the shared-checkout habit is what to change.

## The obvious next build — P1, the authoring loop

The demo wave landed 101 (vault), 015 (real run), and the trajectory/diagnostics UI. What that
unlocks, in order:

- **102** — which models a user may run, derived from what they stored. The vault now makes
  this real rather than a hardcoded list.
- **103** — `credential_source` eligibility. A run can now record something better than
  `unknown`, so the delivery-eligibility check has something to check.
- **104, 105, 106** — launch a run from the platform, live trajectory stream, verifier phase
  and criterion results. The UI already renders all three from real data; these make them live
  rather than extracted.
- **The MCP selector** (P1 per R11) — the piece 018 explicitly excluded. 018 builds an image
  from a selection; nothing yet lets a user make one.
- **Hint sweeps.** The seven curve shapes are implemented and tested and are waiting on DATA,
  not code: `harbor sweeps --hints-file` at n>=3 per rung. That is a run, not a build.
- **The failure-modes analysis backend** — the dashed "not derivable from artifacts" box is
  the LLM pass in §8.4i. Everything around it is built.

## What is gated on the principal, not on build time

P2 is business design: RFQ mechanics, the qualification bar, pricing, what is packaged and
sold. Throughput there is a function of how fast decisions land. P3's security review is
genuinely undesigned and does not parallelise.

## The known cliff

P4. The port assessment was blunt: storage is nearly config-only, but **identity, runner, and
meter all need building, not swapping**. `tasks.contributor_id` is `ON DELETE RESTRICT` while
`users` rows are written only by `testing.py`, so the first real login that authors anything
fails on a foreign key. `GKEEnvironment` needs five kwargs nothing carries; `external_ref` is a
PID; `cancel` is `os.killpg`, which on GKE kills the client and orphans the pods. The seam saved
the refactor, not the implementation.

Good news: private-by-default is already one flip — `default_visibility_for_new_tasks()` reads
`identity.backend`, so turning on OIDC turns it on in the same act.
