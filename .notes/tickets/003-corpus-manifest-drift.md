---
id: 003
title: Reconcile the drifted corpus — refresh dataset.toml and repair the 294 indexed rows
spec: "§5.3d, §2, D15"
depends_on: [001]
estimate: M
---

## Context
The index currently holds **294 task rows for 244 distinct task names**: 244 ingested at
16:08 on 2026-08-17, then 50 re-ingested at 16:39 under *different* digests as `version = 2`.
The cause is not the packer. Between the two runs the corpus-wide verifier harness was
edited — `tests/test.sh` and `tests/.lib/apex_finalize.py` gained the codex-sandbox policy
and blind-judge detection — which changed the content, and therefore the digest, of every
task. `tasks/dataset.toml` was not regenerated, so **all 480 manifest digests are now stale**
(sampled 6 at random: 0 match). Until the manifest is refreshed, every future ingest either
aborts on systematic mismatch or has to be forced with `--allow-digest-drift`, which is the
flag that produced the duplicate rows in the first place.

## Scope
In:
- Regenerate `dataset.toml` from the current trees so manifest digests describe the bytes
  on disk. Prefer Harbor's own manifest writer; if it is not exposed, write the refresher in
  `services/api/src/ge_api/services/ingest.py` and mark clearly that it must be replaced by
  Harbor's when `harbor` becomes a real dependency (same note as `dataset_content_hash`).
- A `ge-ingest dataset --verify` mode that reports, without writing: n entries, n matching,
  n drifted, n missing directories, and the first three drifted names with both digests.
  (`--dry-run` today still ingests-in-simulation; `--verify` is the cheap manifest audit.)
- Decide and implement the disposition of the 50 v2 rows. Recommended: keep them — new
  content is a new version by design (§5.3d) — and instead mark the 194 v1-only rows as
  stale so the corpus is re-ingested cleanly under 006. Whatever is chosen, the resulting
  invariant must be asserted: no two rows share `(org, name, version)` and every row's
  digest recomputes from the tree it claims.
- Document the procedure in `notes/` or the README: *edit the corpus → regenerate the
  manifest → re-ingest*. The missing step is what caused this.

Not in:
- Changing `_abort_on_systematic_mismatch` thresholds. They worked exactly as intended.
- Deleting blobs from `.ge-data` (that is 005's storage rework).

## Acceptance
```
uv run python -m ge_api.cli dataset /Users/djb/Projects/datasets/data/harbor/apex-agents/tasks --verify
```
prints `480 entries, 480 matching, 0 drifted, 0 missing` after the manifest refresh (it
prints `480 entries, 0 matching, 480 drifted` before it — capture both in the PR).

And:
```
psql -U ge -d ge -c "select count(*) from tasks" \
  -c "select org,name,count(*) from tasks group by 1,2 having count(*)>1"
```
returns a row count matching the documented decision, and the duplicate query returns zero
rows for any `(org, name, version)` collision.

## Notes
- Evidence trail, reproducible: v1 blob
  `sha256:65d842ca91ba…` and v2 blob `sha256:320cd34cb2c7…` for `apex-agents/cw134-aditi-01`
  differ in exactly two files — `tests/test.sh` and `tests/.lib/apex_finalize.py`. Extract
  both from `.ge-data/blobs/sha256/<aa>/<bb>/<hex>` and `diff -rq` to see it.
- All 480 trees now carry the new harness: `grep -l danger-full-access tasks/*/tests/test.sh | wc -l` → 480.
- Manifest reader: `services/api/src/ge_api/services/ingest.py:368` (`read_dataset_manifest`).
  Abort logic: `:892` (`_abort_on_systematic_mismatch`). The `DigestMismatchError` docstring
  at `:206` already names this exact failure mode as cause #1 — it was right.
- `--allow-digest-drift` should stay, but its help text should point at `--verify` and the
  refresh procedure as the correct first response.
