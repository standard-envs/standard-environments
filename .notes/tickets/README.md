# P0 tickets — closing the loop

One wave. Scope: get **one task running end to end through our own stack**, plus the known
defects. Everything is carved from `../studio/.notes/NEXT-GEN/SPEC.md`; every ticket cites
the sections it implements.

Numbered in dependency order — 001 can start immediately, and nothing depends on a higher
number.

## Tickets

| id | title | depends on | est |
|----|-------|-----------|-----|
| [001](001-packer-determinism-harness.md) | Pin bundle-packer determinism with an executable harness | — | S |
| [002](002-pin-harbor-and-digest-conformance.md) | Pin Harbor 0.21.0 and assert our digest against Harbor's own output | 001 | S |
| [003](003-corpus-manifest-drift.md) | Reconcile the drifted corpus — refresh `dataset.toml`, repair the 294 rows | 001 | M |
| [004](004-trust-manifest-spot-check.md) | Trust the manifest digest, spot-check a sample | 003 | M |
| [005](005-store-bundles-by-reference.md) | Store ingested bundles by reference, not by copying bytes | 001 | L |
| [006](006-full-corpus-ingest.md) | Ingest all 480 apex tasks — resumable, idempotent, measured | 003, 004, 005 | M |
| [007](007-task-visibility.md) | Task visibility (D17) — private by default, enforced in the query layer | — | M |
| [008](008-fork-lineage-column.md) | Fork lineage column — parent digest on tasks | 007 | S |
| [009](009-void-vs-zero-gate.md) | Void is not zero — record exceptions in the validity gate | — | S |
| [010](010-server-side-validity-gate.md) | Run the validity gate server-side and persist the result | 009 | M |
| [011](011-cli-loop-against-real-harbor.md) | Prove `ng task init/validate/run/grade` against real Harbor | 009 | M |
| [012](012-base-image-contract-check.md) | Certify a base image against the five-verb contract | — | M |
| [013](013-job-trial-ingest-backfill.md) | Backfill Harbor job runs, close the trial-ingest gaps | 006 | S |
| [014](014-worker-end-to-end-minimal.md) | One task through our own queue — submit, run, ingest | 010, 013 | M |
| [015](015-apex-task-end-to-end.md) | **P0 exit** — one apex task ingested, run, graded, in Postgres | 006, 012, 013, 014 | L |
| [016](016-judge-failure-hardening.md) | Harden judge failures — a transient API error must not void the trial | 015 | M |
| [017](017-image-origin-and-families.md) | Image origin — imported vs platform vs composed | 012 | S |
| [018](018-composed-image-builder.md) | Build a task's agent image on demand from its MCP selection | 012, 017 | L |
| [019](019-test-suite-and-ci.md) | Test suite across the whole repo, enforced by CI | — | M |

Five can start on day one with no dependencies: **001, 007, 009, 012, 019**.

## Post-wave safety and correctness follow-ups

Real runs and the first UI pass exposed three issues after the original P0 list was carved. They
stay in this directory because they protect the execution foundation rather than adding P1
product scope.

| id | title | depends on | est |
|----|-------|------------|-----|
| [020](020-scrub-credentials-at-ingest.md) | Scrub credentials before artifacts are stored | 101 | M |
| [021](021-run-the-gate-server-side.md) | Populate authoritative gate rows and remove client derivation | 010 | M |
| [022](022-allowlist-runner-environment.md) | Allowlist the host environment inherited by untrusted jobs | 101 | M |

020 is defence in depth after execution. 022 is the execution boundary and therefore blocks
broader contributed-bundle and scale runs even if 020 is complete.

## Definition of done — applies to every ticket

A ticket is not done when its acceptance block passes. It is done when all four hold:

1. **Acceptance passes** as written in the ticket, with the command output as evidence.
2. **Tests exist and run** under the repo entry point (019). A ticket that adds behaviour and
   no test is not done, whatever its acceptance block says.
3. **A review has been run at `xhigh`** on the ticket's diff, using either `/code-review` or
   `/pr-review-toolkit:review-pr`. Findings are recorded in the ticket file under a
   `## Review` heading, including the ones not fixed.

   **Model policy:** Opus only. Never Haiku, never Sonnet, at any step, including cheap ones
   like summarizing or eligibility checks. `/pr-review-toolkit:review-pr` pins no models and
   inherits the session model, so it satisfies this by default. `/code-review` hardcodes
   Haiku at five steps and Sonnet at one (`commands/code-review.md` lines 11, 12, 13, 14, 20,
   27) — use it only with those steps overridden to Opus, or prefer `review-pr`.
4. **Reasonable findings are fixed** before the ticket closes.

### What "reasonable" means, so nobody has to judge it twice

Fix it when the change is inside the ticket's own diff, is understood, and is covered by a
test that fails before and passes after.

Do **not** fix it in this ticket — record it and open a follow-up — when any of these are
true: it needs a schema change the ticket did not already plan; it touches a file the ticket
does not own (see the collision table before dispersal); it changes an API contract or a
digest computation; or the reviewer's confidence is low and reproducing it would take longer
than the original ticket. "Won't break" is demonstrated by a green suite, not asserted.

Findings that are wrong get a one-line rebuttal in `## Review` rather than a silent dismissal.

**Who runs it:** `/code-review` is user-triggered. Agents prepare the diff and stop; they do
not self-certify a review they cannot run.

## 017–019: the image-count correction

017 and 018 exist because §5.3e generalized badly. It was written against one corpus and says
"one shared image"; the real shape is **one imported image per corpus**, plus platform images
we maintain, plus images composed per contributor from an MCP selection. Every dataset we
convert adds at least one of the first kind, and the authoring flow in §8.4 mints the third
kind on demand. The schema already supports N images — `environment_images` is keyed on
`(reference, digest)` with a many-to-many join to tasks — so this is a provenance and build
problem, not a modelling one.

018 is the load-bearing half: unless composed images are content-addressed on their build
spec, image count grows with task count and we repeat 005's storage mistake one layer up.

019 is cross-cutting and should land early. Python has 24 suites; `web/` has zero tests and
the repo has no CI, so nothing enforces any of it today.

## Critical path

```
001 ──▶ 003 ──▶ 004 ──┐
  └───▶ 005 ──────────┴──▶ 006 ──▶ 013 ──┐
                                          ├──▶ 014 ──▶ 015 ──▶ 016
009 ──▶ 010 ──────────────────────────────┘
012 ─────────────────────────────────────────────────▶ 015
```

Longest chain: **001 → 005 → 006 → 013 → 014 → 015 → 016** (S + L + M + S + M + L + M).
005 is the schedule risk — it is the only L before the exit criterion, and 006 cannot run
until it lands without spending another ~50 GB of disk.

007, 008, 011, and 012 are off the critical path and can run in parallel throughout.

## What we found while carving these

**The "packer determinism bug" is not a packer bug.** Root-caused before writing 001:

- The packer is deterministic. `harbor_content_digest` over
  `apex-agents/cw134-aditi-01` returns the same value on repeated calls, and the digest it
  returns now matches the v2 row exactly.
- The two ingests differ because **the corpus changed between them**. Extracting the two
  stored archives (`sha256:65d842ca…` for v1, `sha256:320cd34c…` for v2) and diffing shows
  exactly two files changed: `tests/test.sh` and `tests/.lib/apex_finalize.py`, which gained
  the codex sandbox policy and blind-judge detection.
- `tasks/dataset.toml` was not regenerated, so it is now stale for the **whole corpus**:
  a random sample of 6 manifest entries matched 0 recomputed digests. All 480 trees carry
  the new harness (`grep -l danger-full-access tasks/*/tests/test.sh | wc -l` → 480).
- The index therefore holds 294 rows for 244 names, with 50 at `version = 2` — which under
  §5.3d's versioning rule is *correct behaviour* (new content, new digest, new version), not
  corruption. The bug is the missing "regenerate the manifest" step in the corpus workflow.

001 still ships, because the only reason this took an investigation is that nothing asserted
the packer's stability.

**Storage volume is worse than the spec anticipated.** `.ge-data/blobs` is **72 GB** for 294
of 480 tasks — the corpus is 11 GB on disk and ~168 GB logical, because the conversion
hardlinks shared world files and tar expands them. Content addressing was supposed to
deduplicate exactly those bytes; packing per task defeats it. That is 005, and it is the
largest single item in the wave.

**More is already built than the brief assumed.** Verified by reading the code, not the
README: job/trial ingest (`services/api/src/ge_api/services/{ingest,results}.py`) already
handles category-A payloads, promoted columns, `trial_rewards` flattening with per-step
namespacing, incomplete trial dirs, and cost attribution; the CLI already implements
`init/validate/run/grade`; environment images and task→image links pinned by resolved digest
already exist (migration `20260817_2130`). Tickets 011 and 013 are therefore *prove it and
close the gaps*, not *build it*.

## Gaps found in the spec

1. **No manifest-regeneration step is specified anywhere.** §5.3d says import takes Harbor's
   digest from `dataset.toml` and spot-checks a sample — which is only safe if the manifest
   is refreshed whenever the corpus is edited. That step exists in neither the spec nor the
   repo, and its absence is the entire cause of the drift above. 003 invents it; it should
   be written back into the spec.
2. **The gate has no vocabulary for a void trial in storage.** §5.3a and §8.4b are clear that
   an exception is categorically different from 0.0, but §7.1's schema sketch gives
   `validity_gate_results` no place to record it. 009 adds columns the spec does not name.
3. **`credential_source` is specified but unplaced.** §5.3c says `cost_attribution` needs the
   column and that a `byo_*` trial is ineligible for delivery, "checked at submission" — but
   no submission path is specified to check it. 013 adds the column; the check has no home yet.
4. **Contract certification (D16/§5.3f) has no data model.** The spec says a base image "is
   certified against this contract… mechanically" at review, but §7.1 gives no table or
   column for the certification result. 012 proposes fields on `environment_images`.
5. **§4 lists `ng task submit` and `ng component publish` with no server contract.** The
   bundle upload route exists (`routers/bundles.py`), but submission target selection (RFQ vs
   catalog) is P2 surface referenced from a P0 CLI. Deliberately left out of this wave.
6. **Two spellings of the profile table.** SPEC §3.2 declares `[ng] profile_version`; the
   repo uses `[ge]` (`services/api/src/ge_api/services/bundles.py:71` names `ge_core` as the
   authority). Harmless today, a format-migration event later. Pick one and amend the spec —
   §0's naming note already says `ng` is a placeholder.
7. **Numbering collision in the spec itself:** §1 has two items numbered 5 ("Strategic risk"
   and "Harbor's nop/oracle gate"), so §1's item numbers cannot be cited unambiguously.
