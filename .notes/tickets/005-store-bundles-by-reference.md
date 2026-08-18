---
id: 005
title: Layers — per-file content-addressed storage, shared bytes stored once
spec: "D23, §12, §2, §5.3d, §5.3e"
depends_on: [001]
estimate: L
---

## Context
`ingest_bundle` re-packs every task into a deterministic tar.gz and writes it into the blob
store. For the apex corpus that is catastrophic: the conversion **hardlinks** shared world
files across tasks, so 11 GB on disk is ~168 GB logical, and tar expands every hardlink.
294 of 480 tasks have already produced a **72 GB** `.ge-data/blobs` — a full ingest would
land somewhere north of 120 GB to store a corpus that occupies 11 GB. Content addressing is
supposed to deduplicate the shared world bytes, and packing per task defeats exactly that.

## Scope
In:
- A reference-in-place storage mode for corpus import: record the bundle's location and
  digest without materialising an archive. Two viable shapes — pick one and say why in the
  PR:
  1. **Per-file CAS.** Store each file once under its own sha256 (hardlink into the blob
     store where the filesystem allows it, copy otherwise) plus a manifest blob listing
     `relpath → file digest`. This is the shape that actually deduplicates the shared world
     files, and it is the same manifest Harbor's digest is already computed over.
  2. **External reference.** Store only `(harbor_digest, source_path, verified_at)` and
     leave bytes on disk, with export materialising the archive on demand.
- `tasks.archive_digest` must stay meaningful or become explicitly nullable-with-reason;
  it is already documented as "an address, not an identity".
- Export must still be able to produce the byte-identical archive `archive_dir` produces
  today, from whichever representation is chosen — otherwise 001's determinism guarantee
  stops covering what we hand a buyer.
- Authored-bundle submits (`POST` upload path) keep archiving as they do now. A contributor
  upload has no on-disk tree to reference.

Not in:
- GCS/cloud object storage. `ObjectStorage` already abstracts it; this is the local adapter.
- Deleting the existing 72 GB of blobs — do that only after the new path is proven and the
  index is re-derivable.

## Acceptance
```
du -sh .ge-data/blobs           # before
uv run python -m ge_api.cli dataset /Users/djb/Projects/datasets/data/harbor/apex-agents/tasks --limit 100
du -sh .ge-data/blobs           # after
```
The delta for 100 apex tasks must be **under 5 GB** (today the first 294 cost 72 GB, i.e.
~245 MB/task; the target is dominated by unique per-task content, not by re-copied world
files).

```
uv run pytest packages/ge-core/tests/test_local_storage.py services/api/tests/test_corpus_ingest.py -q
```
passes, including a new `test_referenced_bundle_round_trips_to_identical_archive`: store a
tree by reference, materialise it back, and assert `LocalFileStorage.archive_dir` of the
materialised tree equals `archive_dir` of the original, byte for byte.

## Notes
- Current archiver: `packages/ge-core/src/ge_core/adapters/local_storage.py:202`
  (`_put_dir_sync`) — already streams, so memory is fine; the problem is volume, not peak RSS.
- Called from `services/api/src/ge_api/services/bundles.py:372` (`storage.put_dir`).
- The hardlink/logical-size facts are documented in `ingest.py`'s module docstring (~line 50)
  and are verifiable: `du -sh` the corpus (11 G) against `du -shL` / a per-file byte sum.
- Port to extend: `packages/ge-core/src/ge_core/ports/storage.py`. Adding a method there is
  fine; adding a concrete adapter import into application code is not (README rule).

## Amendment (principal rulings R21/R22, SPEC §12 D23)

Superseding the original scope. Decided, not open:

- **Store the bytes.** "Store by reference" is rejected (R22). Its four failure modes are all
  silent: `bundle_url` nulls out, the integrity check at `bundles.py:117` short-circuits to
  pass, the platform gains a dependency on a laptop path, and the corpus becomes mutable under
  the index.
- **Per-file content-addressed storage — this is the `layers` concept (SPEC §12).** Measured:
  156.5 GB logical, 11.1 GB unique, 145.4 GB recoverable, and task-unique content is 0.0 GB
  across 4,802 files. The duplication is entirely shared world content re-serialized per task.
- **The acceptance target changes.** "Under 5 GB per 100 tasks" is below the physical floor
  (5.31 GB of distinct content in the first 100) and silently mandated the rejected design.
  New target: **≤15 GB for all 480**, against ~116 GB today.
- **Archive format v2 is adopted (D3, resolved).** Packing becomes hardlink-blind and the CAS
  manifest is built from the packer's `rglob("*")` file set, not `collect_hashed_files`. This
  changes every existing `archive_digest`; R26 deletes those rows anyway.
- **Three manifests of a tree now exist** and disagree about which files count: Harbor's digest
  set, the packer's set, and the CAS manifest. Document all three in the module docstring.

## Review

**Acceptance met. Three independent measurements agree, which is the real evidence.**

| measurement | method | result |
|---|---|---|
| unique content, all 480 | inode analysis of the corpus | 11.1 GB |
| layered store, all 480 | live run of `put_dir_layered` | **11.32 GB** (169.5 GB logical, 15.0x, 68s) |
| layered store, first 100 | live run | **5.31 GB** — exactly the predicted physical floor |

The 100-task figure landing *on* the floor rather than near it is the strongest signal
available: zero overhead, every distinct byte stored exactly once, nothing stored twice.

- **The original bar was unreachable.** "Under 5 GB for 100 tasks" sits below the 5.31 GB of
  distinct content those tasks contain. No implementation could pass it, and being wrong by
  6% was enough to silently mandate the external-reference design the ticket's own prose
  argued against. Amended to ≤15 GB for all 480 (R21), against ~116 GB under per-task packing.
- **Archive format v2 (D3).** `_pack_dir_into` converts LNKTYPE to REGTYPE, so archive bytes
  are a pure function of content. Before this, bytes depended on the tree's *aliasing
  structure* — two trees with identical files packed differently if one shared an inode —
  which made byte-identical materialisation from per-file storage impossible. The dedup those
  hardlinks bought is not lost; it moved to the layer store, where it works across tasks
  rather than only within one.
- **Layers are a port-level contract**, not one adapter's extra: `put_dir_layered` and
  `materialise_dir` are on `ObjectStorage`, with the round-trip obligation stated in the
  docstring. A caller reaching past the protocol to `LocalFileStorage` is how a config change
  turns back into a rewrite (four such leaks already found by the P4 harvest).
- **`size_bytes` changes meaning** in the layered path: bytes *newly stored*, not bundle size.
  That is what makes summing it across an import report the store's real growth, and why the
  tenth identical bundle reports zero.
- **Default on for corpus ingest** (`--no-layers` opts out). Authored uploads keep the archive
  path — a contributor upload has no on-disk tree to reference.
- Deferred, stated rather than hidden: the existing 71 GB `.ge-data/blobs` is not deleted here.
  R26 truncates those rows anyway, and the ticket says to prove the new path first.
