# Next steps

Written at the end of the P0 night so the thread survives a cold start. Read `PROGRESS.md`
for status, `CLAUDE.md` for the rules and the principal's standing intuitions, and
`questions/DECISIONS.md` plus SPEC §11 for what is already ruled and must not be re-litigated.

## Immediately actionable — no decisions needed

1. **022 — allowlist the environment inherited by Harbor jobs.** This is the security boundary
   020 cannot provide: a contributor controls `task.toml`, while `_child_env` currently passes
   every host variable except the provider denylist. A bundle can interpolate an unrelated host
   secret and use it before artifact scrubbing runs. Land 022 before broader contributed-bundle
   or scale runs.
2. **Close 020 — scrub credentials before storage.** `07b7921` and `b05d43e` wire scrubbing into
   production ingest and static extraction, and the full suite is green on the preceding
   snapshot. It is not DONE until the ticket records acceptance against stored bytes, decides
   what happens to historical unsafe artifacts, and carries an independent xhigh review.
3. **Finish 021 — authoritative server gate rows.** `108757b` adds a batch path that queues the
   free nop rung. Run workers against a bounded sample first, then the corpus; record which tasks
   earn a paid oracle before spending. Delete `deriveGateFromTrials` only after the rows are real
   and the acceptance query is green.
4. **Finish the two original P0 gaps.** 016 judge-failure hardening is mandatory before any scale
   run; 011 still owes the CLI loop against the pinned real Harbor rather than only wrapper tests.
5. **Reclaim ~70 GB.** `.ge-data/blobs` is 82 GB against a layered package of 11.33 GB — the
   pre-layers tarballs are still there. 005 deferred this until the new path was proven; it is
   proven. Verify every live `archive_digest` resolves BEFORE deleting anything.
6. **Commit atomicity.** `20ce19f` does not build standalone (call site changed without the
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
