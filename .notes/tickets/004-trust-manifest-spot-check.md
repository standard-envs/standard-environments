---
id: 004
title: Trust the manifest digest, spot-check a sample instead of rehashing the corpus
spec: "§5.3d, §2"
depends_on: [003]
estimate: M
---

## Context
Ingest currently recomputes `harbor_content_digest` for every task, which means reading the
full logical content of the corpus (11 GB on disk, ~168 GB logical once hardlinks are
expanded) to re-derive numbers Harbor already computed and wrote into `dataset.toml`. The
spec is explicit that import should not pay this: "we take Harbor's digest from
`dataset.toml` and spot-check a sample rather than recomputing 11 GB, which keeps
determinism requirements off the import path entirely."

## Scope
In:
- Default import path takes `entry.digest` from the manifest as the task's identity.
- Spot-check mode: recompute a configurable sample (default max(10, 5% of entries), chosen
  deterministically from a seed so a re-run checks the same tasks) and abort the import if
  any sampled digest disagrees. A sampled mismatch is a manifest problem, not a per-task
  problem, so it aborts the run rather than skipping one task.
- `--verify-all` retains today's behaviour for when full verification is actually wanted.
- A manifest entry with no digest still gets recomputed — trusting an absent value is not
  trusting the manifest.
- Report must state which mode ran and how many were checked, so a report never implies
  more verification than happened.

Not in:
- Removing `harbor_content_digest`. It is still the authority for authored bundles
  (`ingest_bundle`), where there is no manifest to trust.

## Acceptance
```
time uv run python -m ge_api.cli dataset \
  /Users/djb/Projects/datasets/data/harbor/apex-agents/tasks --dry-run
```
completes in under 60 seconds (today's full-hash dry run over 480 tasks is minutes of
IO — record both numbers in the PR), and its report line reads
`digests: sample-checked 24/480 (manifest trusted)`.

```
uv run pytest services/api/tests/test_corpus_ingest.py -q -k sample
```
includes `test_sampled_mismatch_aborts_the_run` — a fixture dataset whose manifest is right
for 9 of 10 tasks and wrong for the tenth must raise `DigestMismatchError` when the tenth is
in the sample, and the sample selection must be seeded so the test is not flaky.

## Notes
- Entry point: `services/api/src/ge_api/services/ingest.py:413` (`ingest_dataset`) and
  `:545` (`_ingest_one_task`, where `harbor_content_digest` is called at `:566`).
- The existing skip-if-already-indexed check at `:585` becomes cheaper too: with the
  manifest digest in hand, resumption costs one indexed SELECT and no file IO at all.
- Keep `DigestMismatchError`'s three-causes message. Under sampling, cause 1 (stale
  manifest) is the near-certain one, so the message should lead with `--verify` from 003.

## Review

**Acceptance met, with both numbers measured on the real 480-task corpus:**

| mode | wall clock | report line |
|---|---|---|
| sampled (new default) | **6.8s** | `digests: sample-checked 24/480 (manifest trusted)` |
| `--verify-all` (previous behaviour) | **65.7s** | `digests: verified 480/480 (all rehashed)` |

Under the 60s bar with 53s of margin; 9.7x faster. Sample size is `max(10, 5%)` = 24 of 480.

- **`digest_checked` would have lied.** Copying `entry.digest` into `computed_digest` makes
  the existing `digest_checked` property true for every task, so a sampled run would have
  reported 480/480 verified. Added `TaskOutcome.digest_trusted`, which that property now
  excludes. A report claiming 480 checks when 24 ran is worse than no report — it is a false
  statement made of true numbers.
- **Sample selection is seeded** (`Random(seed).sample`), so a re-run checks the same tasks.
  Unseeded, a passing import would be unreproducible and an intermittent mismatch would read
  as a flaky packer, which is exactly the confusion ticket 001 exists to end.
- **A missing digest is always recomputed**, per scope. Trusting an absent value is not
  trusting the manifest, it is inventing one. Covered by
  `test_entry_without_a_digest_is_always_recomputed`.
- **Small datasets are unaffected**: the floor of 10 means every existing fixture corpus
  (3-10 tasks) is still fully verified, which is why all 37 prior corpus tests pass unchanged.
- Deferred, outside this diff: `--no-images` was needed for the timing runs because image
  resolution shells out to docker. Not a defect; noted because the acceptance command in the
  ticket omits it and would otherwise include docker time in the measurement.
