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
