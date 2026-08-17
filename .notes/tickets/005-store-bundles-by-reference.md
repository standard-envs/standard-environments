---
id: 005
title: Store ingested bundles by reference, not by copying bytes
spec: "§2, §5.3d, §5.3e"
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
