---
type: architecture
title: "Content-Addressed Storage Architecture"
description: "Repository-wide Content-Addressed Storage (CAS) design using SHA-256 digests across Git, GCS, Postgres, and OCI registries."
resource: "packages/ge-core/src/ge_core/adapters/gcs_storage.py"
tags:
  - architecture
  - cas
  - storage
  - gcs
  - typed-references
  - immutability
timestamp: "2026-10-02T20:03:39Z"
status: stable
sources:
  - ".notes/planning/task-store-architecture.md"
  - ".notes/planning/gcs.md"
  - ".notes/tickets/PROGRESS.md"
verified:
  by: "store-nothing"
  at: "2026-10-02T20:03:39Z"
  method: "Store nothing, layer 5 (SN-U14, 2026-10-02): the verified-streams section says get_bytes is off the port and names the static guard and its allowlist. Read against ports/storage.py and packages/ge-core/tests/test_control_plane_stores_nothing.py."
  details: "Earlier: Review fixes, layer 3 (2026-10-02): the verified-streams section names read_range, the port's unverified window read. Read against ports/storage.py, gcs_storage.py and local_storage.py. Earlier: Store nothing, layer 2 (SN-U2..U5, 2026-10-02): the bundle-reading section says open_bundle returns an OpenedBundle over an in-memory ManifestTree under per-file caps, and the verified-streams section adds sweep_staging run by content_store_sweep --delete for staging objects over a day old; read against bundle.py, task_tree.py, gcs_storage.py, local_storage.py and content_store_sweep.py. Earlier: Store nothing, layer 1 (SN-U1, 2026-10-02): new section 'Verified streams on every adapter' (open_reader/VerifyingReader, put_stream through a staging object above SMALL_OBJECT_BYTES, upload_chunk_bytes, the GCS presence cache removed); read against storage_stream.py, ports/storage.py, gcs_storage.py and local_storage.py; test_storage_streams.py, test_gcs_storage.py and test_local_storage.py green. Earlier: Transient storage retry (2026-10-02): new paragraph under Physical CAS keys says requests timeouts, connection errors and truncated bodies join provider 5xx/429 in the bounded retry, and a lost upload reply settles by metadata; re-read against gcs_storage._TRANSIENT, _call, _upload_bytes and _upload_file; test_gcs_storage transport tests red then green. Earlier: PR 551 review (2026-09-29): restore_layered_bundles records a read or write failure per archive and goes on; re-read against bundle_restore.py; test_one_unreadable_tarball_stops_no_other_restore red then green. Earlier: No local task data (2026-09-29): new section on reading a bundle through its manifest, the file-set registry, derive_bundle, layered ingest default and restore-layered; U0 counts from a read-only query of the dev database and GCS prefixes; re-read against ge_core/bundle.py, bundles.py and bundle_restore.py; test_no_local_task_data.py and test_bundle_cache.py green. Earlier: PR 522 review round 3 (2026-09-28): storage-sync reports a target object whose size differs from the source as mismatched; test_storage_sync red then green. Earlier: PR 522 review (2026-09-28): the dry run hashes sources and reports corrupt digests; test_storage_sync red then green. Earlier: Review round (2026-09-28): --referenced-only counts a digest held by a gcpbatch or awsbatch bucket (configured_content_stores) as present; test_storage_sync red then green. Earlier: Main VM layer 1 (2026-09-28): storage-sync copies a local store into the configured one through put_file with digest refusal and reports corrupt and lost digests; re-read against services/storage_sync.py, local_storage.py (_path_for, url_for) and cli.py; API test_storage_sync green. Earlier: automated-schema-check Earlier: AWS Batch retired (2026-10-02): read against content_store_sweep.configured_content_stores (CAS + gcpbatch) and the deleted adapters/s3_storage.py; storage-sync and runner-code suites green."
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/conversion-import-boundary.md"
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/schemas/harbor-dataset-manifest-v1.md"
depends_on:
  - "okf/adrs/adr-0002-content-addressed-task-store.md"
implements:
  - "okf/adrs/adr-0002-content-addressed-task-store.md"
supersedes:
  - ".notes/planning/task-store-architecture.md"
---

# Content-Addressed Storage Architecture

## Storage Tier Authority Model

The `general-environments` storage architecture is structured into four distinct layers of authority, eliminating mutable paths, database blob bloat, and silent configuration drift:

```
+-----------------------------------------------------------------------------+
|                          STORAGE AUTHORITY TIERS                            |
|                                                                             |
|  1. GIT REPOSITORY (Human Reviewable Source)                                |
|     - Adapters, task templates, verifier source scripts, and schemas        |
|     - Authority for code evolution and human reviews                        |
|                                                                             |
|  2. GOOGLE CLOUD STORAGE / CAS (Immutable Cryptographic Objects)           |
|     - Blobs:     sha256/ab/cd/abcdef1234...                              |
|     - Manifests: sha256/12/34/12345678...                            |
|     - Evidence:  sha256/89/ab/89abcdef...                             |
|     - Authority for exact byte contents, task files, and trial proofs       |
|                                                                             |
|  3. POSTGRESQL DATABASE (Relational Indexing & Metadata)                    |
|     - Stores SHA-256 digests ONLY (Never raw gs:// URLs or bucket names)    |
|     - Authority for dataset ordering, task search, runs, and user access    |
|                                                                             |
|  4. OCI REGISTRY (Container Image Storage)                                  |
|     - Built container images referenced by resolved sha256 digests          |
|     - Authority for executable runtime images                               |
+-----------------------------------------------------------------------------+
```

## Typed Reference Contracts

To ensure type safety across Python, database schemas, and REST APIs, storage entities are wrapped in typed reference models (`packages/ge-core/src/ge_core/layer_manifest.py`):

### 1. `GitSourceRef`
Represents the upstream Git origin of a dataset or task:
- `repo_url`: Fully qualified Git HTTPS/SSH URL.
- `commit`: 40-character hexadecimal Git commit SHA.
- `subpath`: Relative path within the repository.
- `tree_digest`: Cryptographic SHA-256 hash of the directory tree.

### 2. `ObjectRef`
Represents an immutable content-addressed object in CAS:
- `digest`: `sha256:<64_hex_chars>`
- `size_bytes`: Integer byte count.
- `kind`: `blob`, `manifest`, `archive`, or `evidence`.
- `content_type`: MIME type (e.g. `application/x-tar`, `application/json`).

### 3. `OciImageRef`
Represents an immutable container image:
- `registry_host`: e.g. `us-east1-docker.pkg.dev`
- `repository`: `general-environments/batch/ge-batch-base`
- `declared_tag`: `v1.2.0` (for human display)
- `resolved_digest`: `sha256:d5c8...` (for execution immutability)

## Physical CAS keys (source checked 2026-09-05)

The configured GCS storage adapter uses one key shape for digest-addressed objects:
`sha256/<first two hex>/<next two hex>/<full hex digest>`. Blob, manifest, and
evidence roles do not imply separate `blobs/`, `manifests/`, or `evidence/` prefixes
inside that adapter. A deployment can have separate purpose-specific buckets;
bucket selection and physical object keys are different concerns.

`LocalFileStorage` uses the same fan-out under its root, so `ge-ingest
storage-sync --from-root <dir> [--referenced-only] [--dry-run]` copies a
retired local store into the configured one digest by digest, streaming each
file through `put_file`, which refuses bytes that do not hash to their name; a
`--dry-run` hashes each file too, so it reports the same corrupt digests. It
exits 1 while any digest is corrupt or, with `--referenced-only`, referenced but
held by no store; a remote lane's tree counts as held when its gcpbatch
bucket has it. A target copy whose size differs from the source's is
reported `mismatched` (a truncated object), also a nonzero exit. A clean run is what lets the laptop's legacy CAS go.

Every GCS call has a 30 s timeout and up to four attempts with 50/100/200 ms
backoff. Provider 5xx and 429 answers, and transport failures (a requests
timeout, a dropped or reset connection, a truncated chunked body), are retried;
anything else surfaces at once. A retried upload is still a generation-zero
create, so when the first attempt landed and only its reply was lost, the retry
gets `PreconditionFailed` and settles the object by size and MD5 instead of
re-sending it.

This correction checks `_key_for` in `gcs_storage.py`. The broader storage
invariants below still require the validation listed in the
[freshness triage](../research/okf-freshness-triage.md); no cloud storage run was
performed for this edit.

## Selective materialisation (ticket 445, 2026-09-18)

`ObjectStorage.materialise_dir(digest, target, *, select=None)` rebuilds a layered
tree. With `select`, a predicate over `LayerEntry`, only the chosen entries are
rebuilt and no other entry's blob is read (`selected_entries` in
`layer_manifest.py`; the local and GCS adapters honour it; the S3 adapter left with
the AWS Batch lane on 2026-10-02). The manifest is still read and verified whole, and the
logical-size refusal applies to the selection. The contract test deletes the
unselected blob before materialising, on the local and GCS adapters
(`test_materialise_select_fetches_only_the_chosen_entries`). The API uses it to
serve one trial of a batch run without pulling the run's multi-gigabyte output
archive (dataset-loading-pipeline.md).

## Reading a bundle without materialising it (2026-09-29)

`ge_core.bundle` reads a stored task file by file through its layer manifest:
`bundle_entries` (refusing a `put_dir` tarball as `LegacyTarballBundle`),
`read_bundle_files` for bytes, and `open_bundle` for an `OpenedBundle` whose
`ManifestTree` holds the matching files in memory, each capped before transfer and
checked against its digest (`CorruptBundleObject` otherwise), with every directory;
since SN-U2/U3 no temporary tree is written. A skeleton view adds empty placeholders for the
rest so existence checks and the Harbor digest walk still see the whole shape;
`harbor_content_digest_from_entries` takes each file's digest from the manifest.
The file sets are registry tuples: `ADMISSION_FILES`, `TAXONOMY_FILES`,
`DIGEST_FILES` and `PARSE_FILES`. `derive_bundle` writes a new manifest from a
parent's entries plus changed files, so a fork stores one `task.toml` and a
manifest. Ingest stores layered by default. The 2026-09-29 survey found 113,843
manifest and 3 tarball task archives in the dev database;
`ge-ingest restore-layered` re-stores tarballs as manifests after re-checking the
Harbor digest and repoints their rows; an archive it cannot read is reported as a
failure and the rest are still restored.

## Verified streams on every adapter (SN-U1, 2026-10-01)

The port reads a whole object as a verified stream: `open_reader(digest, *,
expected_size)` returns a blocking `storage_stream.VerifyingReader` that fetches ranges
and raises `CorruptObject` at end of stream when the size or SHA-256 differ, so a
consumer that reads to the end has been verified without holding the object. Writes
from a stream need no local file: `put_stream(reader, *, size)` stores an object up to
`SMALL_OBJECT_BYTES` (2 MiB) with `put_bytes`, and otherwise uploads through a
`HashingReader` to a `staging/` object (`if_generation_match=0`), checks the declared
length, copies it to its digest's key and deletes the staging object either way
(`read_range` reads one unverified window of an object, for previews);
`sweep_staging` (run by `content_store_sweep` with `--delete`, for staging objects
older than a day) removes what a crashed upload left (SN-U5). GCS
resumable uploads send `StorageSettings.upload_chunk_bytes` per request (a 256 KiB
multiple, refused at settings load otherwise). The GCS adapter no longer keeps a
per-process set of digests it believes present: after another process's sweep deleted
an object, that set let a `put_*` skip the upload and acknowledge an object that was
gone. SN-U14 removed `get_bytes` from the port (adapters keep it for tests), and a static
guard, `packages/ge-core/tests/test_control_plane_stores_nothing.py` with its
`control_plane_allowlist.toml`, fails on the next control-plane whole read, temp tree or
data-dir path that does not name its host and reason.

## Immutability and Copy-on-Write Invariants

1. **Write-Once Blobs**: Once a digest is written to CAS, it is immutable. Overwriting an existing key with different bytes is rejected at the storage adapter layer.
2. **Copy-on-Write Task Editing**: When a user modifies a task in the Task Authoring Workbench, the system does not mutate the existing task bundle. Instead, it compiles a new bundle, generates a new SHA-256 digest, and creates a draft revision row in Postgres.
3. **Deduplication**: Identical files across disparate benchmarks (e.g., shared Python utility scripts or benchmark entrypoint shims) share the same underlying CAS blob, minimizing storage costs.
