---
type: architecture
title: "Content-Addressed Storage Architecture"
description: "Repository-wide Content-Addressed Storage (CAS) design using SHA-256 digests across Git, GCS, Postgres, and OCI registries."
resource: "packages/ge-core/src/ge_core/adapters/gcs_storage.py"
covers:
  - "packages/ge-core/src/ge_core/gcs_http.py"
  - "packages/ge-core/src/ge_core/google_http.py"
  - "packages/ge-core/src/ge_core/gcs_locations.py"
  - "packages/ge-core/src/ge_core/config.py"
  - "packages/ge-core/tests/control_plane_allowlist.toml"
  - "packages/ge-core/tests/test_control_plane_stores_nothing.py"
tags:
  - architecture
  - cas
  - storage
  - gcs
  - typed-references
  - immutability
timestamp: "2026-10-12T09:31:16Z"
status: stable
sources:
  - "okf/adrs/adr-0002-content-addressed-task-store.md"
verified:
  by: "claude/upload-sessions"
  at: "2026-10-12T09:31:30Z"
  details: "Upload sessions PR round 2 (2026-10-11): the port list names drop_staged and clear_staged, and the staging paragraph says clear_staged deletes every staged object named from a prefix. Earlier: Wrapped metadata refresh (PR 846 review, 2026-10-12): the retry paragraph says the RefreshError compute-engine credentials raise from a TransportError is retried and transient, and a plain RefreshError is not. Earlier: Streamed upload token refresh (PR 846 review, 2026-10-12): the retry paragraph says a put_stream over 2 MiB is never retried and refreshes an expired token through the retried path first. Earlier: Token-refresh retries (2026-10-12): the GCS retry paragraph adds google-auth's TransportError to the retried transport failures and names TRANSIENT_ERRORS and the request-path 503. Earlier: Staging delete (2026-10-10): the staging paragraph says a refused staging delete (403) is a logged warning, the sweep counts only refusals (an object already gone is not one) and logs them, and that the runtime and laptop accounts may delete only under staging/ through the cas_staging_delete binding. Earlier: Large uploads (2026-10-10): the staging sentence says the staging object is deleted by its own generation through Blob.delete, which takes no generation argument; passing one raised TypeError on every streamed object over 2 MiB. Earlier: OKF sweep (2026-10-02): the Typed Reference Contracts section no longer names GitSourceRef, ObjectRef or OciImageRef, which do not exist; it now describes StoredObject, the ObjectStorage Protocol and the LayerEntry layer manifest. Review fix (2026-10-03): size_bytes is described per write method: full object size for put_bytes, put_file, put_stream and put_dir, newly stored bytes only for put_dir_layered."
  method: "Read against ports/storage.py and both adapters' clear_staged; test_storage_streams covers both stores and a refused listing and delete on the fake bucket. The rest of the note was not re-read. Earlier: Read that paragraph against gcs_storage._transient, is_transient and the three retry loops; test_a_metadata_refresh_failure_on_gce_is_retried_and_transient fails before and passes after (GCS suite 71 passed); google-auth 2.57.0's compute_engine Credentials._perform_refresh_token raises RefreshError from TransportError. Earlier: Read that sentence against gcs_storage.put_stream and _fresh_token; test_a_streamed_upload_retries_a_token_refresh_that_loses_the_network fails before the change and passes after (GCS suite 70 passed). Earlier: Read that paragraph against gcs_storage.TRANSIENT_ERRORS and _call; test_a_credential_refresh_that_loses_the_network_is_retried failed before and passes after. The rest of the note was not re-read. Earlier: Staging delete (2026-10-10): read the added sentences against GcsStorage.put_stream, _delete_staging and sweep_staging, main_vm.tf cas_staging_delete and the live bucket IAM policy after the apply; test_a_refused_staging_delete_keeps_the_published_upload and test_sweep_staging_reports_a_refused_delete fail on main and pass here. The rest of the note was not re-read. Earlier: Large uploads (2026-10-10): read the put_stream staging sentence against GcsStorage.put_stream, sweep_staging, google-cloud-storage 3.13.1's Blob.delete and test_storage_streams.py. The rest of the note was not re-read. Earlier: OKF sweep (2026-10-02): read the Typed Reference Contracts section against ports/storage.py (StoredObject, ObjectStorage methods) and layer_manifest.py (LayerEntry, VERSION, encode and decode, tree_resources); searched packages, services and scripts for the removed class names. Review fix (2026-10-03): read the size_bytes sentence against ports/storage.py put_dir_layered and the receipts in adapters/local_storage.py and gcs_storage.py. Earlier: Store nothing, layer 5 (SN-U14, 2026-10-02): the verified-streams section says get_bytes is off the port and names the static guard and its allowlist. Read against ports/storage.py and packages/ge-core/tests/test_control_plane_stores_nothing.py."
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
supersedes: []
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

Storage code passes objects as `sha256:<64 hex>` digest strings, and two modules define the shapes around them.

### `StoredObject` (`packages/ge-core/src/ge_core/ports/storage.py`)
The receipt every write returns, a Pydantic model:
- `digest`: `sha256:<hex>`, the same form as Harbor's `DatasetTaskRef.digest`.
- `size_bytes` normally reports the full object size for `put_bytes`, `put_file`, `put_stream` and `put_dir`. `put_dir_layered` and `put_bytes(newly_stored=True)` count only file bytes this writer created. Concurrent put_bytes calls on the same adapter share the write for a digest, including callers requesting the full payload size. The local store hashes the payload off the event loop and links the complete temporary file into place. GCS creates the object with a generation-zero precondition. The first surviving caller requesting new bytes claims a shared write once. A full-size receipt leaves that claim available. If all waiters cancel, no receipt exists. A later duplicate reports zero new bytes.
- `content_type`: optional MIME type.

`ObjectStorage` is the `runtime_checkable` Protocol every adapter implements: `put_bytes`, `put_file`, `put_stream`, `put_dir`, `put_dir_layered`, `materialise_dir`, `extract_dir`, `open_reader`, `read_range`, `get_prefix`, `exists`, `all_exist`, `stat`, `delete`, `iter_digests`, `sweep_staging`, `url_for`, `upload_url`, `put_staged`, `open_staged`, `publish_staged`, `drop_staged` and `clear_staged`, plus the read-only `upload_concurrency` property: how many objects a caller may have in flight at once, the setting of that name on both adapters.

### Layer manifests (`packages/ge-core/src/ge_core/layer_manifest.py`)
A directory stored by `put_dir_layered` is one manifest object plus one blob per file. The manifest is canonical JSON, `{"entries": [...], "version": 3}`, with content type `application/vnd.ge.layer-manifest+json`:
- `LayerEntry`: a frozen dataclass with `path`, `digest`, `size`, `directory`, `mode` and `link`; a directory entry carries only `path` and `dir`.
- `mode` is `0644` or `0755`; version 2 manifests decode as `0644`.
- Links: `put_dir_layered` refuses a link or special file unless `resolve_links=True`
  (run trees, through `put_run_tree`), which stores a link to a file inside its own
  trial (`jobs/<job>/<trial>`) as that file's entry, adding the link text as `link`
  (manifest version 4, written only when an entry has one; version 3 still reads and a
  link-free tree keeps its digest), and leaves every other link, socket and fifo out
  (`layer_manifest.layered_source`). Both adapters' `materialise_dir` recreate a `link`
  entry with `os.symlink`; `link` must be relative text landing inside the tree
  (2026-10-30).
- `encode_layer_manifest` and `decode_layer_manifest` round-trip, and decode refuses any manifest that is not byte-for-byte canonical (`LayerManifestError`).
- `read_layer_manifest` reads and verifies a stored manifest up to `max_bytes`, which defaults to `MAX_LAYER_MANIFEST_BYTES` (32 MiB; 2026-12-03 Codex review measured ~600 MiB RSS decoding a 29 MB manifest whole, `two-vm-gcp-batch.md`). Callers that pass a larger `max_bytes` raise the bound. `batch_evidence.MAX_PHASE_MANIFEST_BYTES` aliases the default.
- `tree_resources` records the file count, logical bytes and largest file for one tree.

No Git source, object or OCI image reference models exist in these modules.

## Physical CAS keys (source checked 2026-09-05)

`se traces push` publishes files and a manifest to the shared CAS. The Batch
runner can list and read them while retained. Terraform reserves a
[separate bucket](gcp-control-plane.md#live-workflow-traces) for the live batch
writer in #4293 because digest keys and application folder permissions cannot
restrict a bucket-wide reader.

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

GCS clients for CAS and named run objects retain up to 10,000 reusable HTTPS
connections per host, and each CAS adapter runs up to that many provider calls at
once. The principal set 10,000 on 2026-10-21, replacing a 16-call bound that queued
prompt reads. Provider calls and `stored_chunks` reads run on one process-wide
blocking pool of 10,000 threads (`storage_stream.run_blocking`), in every process;
threads start only as calls arrive, and adapters made per manifest share it. Since
2026-12-09 a named object's `read` (vault secrets included) and the vault's KMS calls
run on that pool too. The KMS session keeps `GE_STORAGE__HTTP_POOL_SIZE` connections, as the
GCS clients do. Since 2026-12-23 each of these sessions parses the default certificate
authority list once and shares it across its connections (`google_http.GoogleHTTPAdapter`);
stock requests parses it again for every new connection. A list replaced on disk therefore
reaches these sessions only when they are rebuilt. Certificate and host name checks
are the same, and `REQUESTS_CA_BUNDLE`, a chosen `verify` or a client certificate takes
stock requests' path. An `https://` proxy's own certificate is checked against the same
list, parsed again for each connection. See [vault credential refresh](oidc-byok-vaulting.md#implemented-boundary)
for how these sessions prepare Google credentials. The named store's other calls
still use asyncio's default executor. Local disk work (hashing, staging, materialisation) stays on asyncio's default executor.
`GE_STORAGE__HTTP_POOL_SIZE` changes the connection pool and the adapter's call
bound for control-plane clients; it must be positive. SDK retries, the 2-at-once
directory materialisation bound and the default upload limit are unchanged.

`GE_STORAGE__UPLOAD_CONCURRENCY` (default 32) limits concurrent GCS file and
byte writes on each adapter. Standalone files, layered files and manifests
share the slots. Callers writing the same digest with the same retry policy share one
transfer and one slot through the presence probe, retries and receipt check.
A single-attempt writer and an ordinary writer use separate conditional
writes under the same slot limit. Neither can change the other's retries. A separate
semaphore of the same size limits temporary layer copies across tree walks.
The HTTP pool still limits provider calls independently.
Each pair of transient upload failures within ten seconds halves the current
limit, with a floor of one. In-flight transfers drain normally. Eight clean writes and at least
one second without a failure allow one more slot up to the configured limit.
Legacy full dataset publication calls `all_exist` once for all declared digests. GCS checks exact object names in metadata batches of up to 100 requests. Local CAS stats the paths off the event loop. Sparse publication also supplies every declared size. GCS requests `size` in the same batches and local CAS compares the same stat results. Absence or a size mismatch returns false. Incomplete results, malformed required metadata and provider failures surface as errors.
The shared API plugin-file provider forwards the configured capacity. Plugin
workers use that capacity with their explicit worker credentials.
Regression checks verify a capacity of 1000 on the actual HTTPS adapters of
application storage, KMS vault objects and the Batch-bucket sweep client.

Every GCS call has a 30 s timeout and up to four attempts, each backing off with
full jitter over a 50/100/200 ms ceiling (`_backoff_delay`) so concurrent
per-object retries do not realign and re-trip an upstream burst filter in
lockstep. Provider 5xx and 429 answers, and transport failures (a requests
timeout, a dropped or reset connection, a truncated chunked body, and a token
refresh that loses the network, google-auth's `TransportError`, or the `RefreshError` that
compute-engine credentials wrap it in on a VM), are retried; anything else surfaces at once,
a plain `RefreshError` included. That set is `gcs_storage.TRANSIENT_ERRORS` plus that wrapped
refresh (`_transient`), and the port's `ObjectStorage.is_transient` answers from it (the local store answers false), so a
request path that exhausts it answers 503 (`services/task_storage.py`) without naming
the backend. A retried upload is still a generation-zero
create, so when the first attempt landed and only its reply was lost, the retry
gets `PreconditionFailed` and settles the object by size and MD5 instead of
re-sending it. A `put_stream` over 2 MiB reads its stream once, so its upload is never
retried; it refreshes an expired token through the retried path first, so a refresh that
loses the network does not fail the upload.

When `GcsStorage` creates its own client, it lists one object to check access.
A failed list still stops startup. After a successful list, the adapter tries
to load bucket metadata. It retries transient errors separately for each call.
A denied or failed metadata read leaves placement unknown and the store usable.
An injected client makes no startup requests.

`GcsStorage.location` and `data_locations` expose the lowercase bucket code and
custom member regions. `placement_known` requires a matching GCS location type
and code. A single region like `us-east1`, a multi-region like `us` or a predefined
pair like `nam4` has no custom members. A configurable dual-region must report
exactly two distinct regional codes for its area. Missing, duplicate or extra
entries leave placement unknown even when the filtered set contains two regions.

`ge_core.gcs_locations` follows the [Cloud Storage location tables](https://cloud.google.com/storage/docs/locations)
checked on 2026-12-15. They list 43 regions, three multi-regions, six predefined
pairs and eight configurable areas. The configurable pairs exclude predefined
pairs. The Frankfurt–Berlin and Milan–Turin pairs use `de` and `it` respectively.
`us-east5` pairs only with `us-central1` or `us-east1`. Unsupported locations,
including zonal buckets, leave placement unknown.

`StorageSettings.region` and `StorageSettings.data_locations` hold configuration
independently of SDK evidence. The adapter does not determine billing routes.

`GcsStorage.bytes_read` and `LocalFileStorage.bytes_read` count the CAS object
payload bytes each adapter has received since it opened. Each leaf read adds what it
got back, once: a whole read, a prefix, a range, each chunk of a verified or
generation-pinned stream, and each downloaded blob or archive file, including the
download a duplicate GCS put makes when the bucket has no MD5 to compare. A layered
materialise counts its manifest plus its blobs, and an object read twice counts
twice. Bytes count when they arrive, so an object that then fails its digest check
still counts, and a failed request whose partial bytes never came back counts
nothing. The GCS adapter counts on the download's own worker thread when the
download returns, so a read whose caller was cancelled still counts. A file
download cancelled mid-write waits for the write to finish, then deletes the file.
Staged-upload reads (`open_staged`) do not count. Request and protocol overhead is
not included, so the total is not a wire byte count. Reads finish on several
threads, so the counter updates under a lock. The Batch runner sums it over a
phase's distinct task and tree CAS adapters into `PhaseUsage.cas_read_bytes`, and
an adapter with no count makes the total `None` (STA-988).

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
since SN-U2/U3 no temporary tree is written. Decoding the manifest and choosing the
matching files run in worker threads, one decode at a time in a process
(`load_manifest_tree`, 2026-12-25, STA-1589). A skeleton view adds empty placeholders for the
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

For legacy directory archives, `put_dir` accepts replacement bytes for named
files. The local and GCS adapters share one streaming tar writer. It substitutes
only files already in the tree. A team task can therefore include its plugin
fingerprint in the archived `task.toml` without copying or editing the checkout.
The archive fingerprint reads only declared plugin subtrees, uses the tar
writer's 0644 file mode and skips links and special files before counting
entries or manifest bytes. Layered storage preserves executable bits in the
stored files, but uses 0644 for the same content fingerprint across all paths.
A direct layered import counts the full replacement declaration once if absent
from CAS. An import of an existing manifest adjusts the unpacked size by the
difference between the replacement and the original.
Layered imports use `derive_bundle` for the same edit.

The authenticated archive endpoint streams a layered bundle from these same CAS
objects or relays a legacy gzip tar. See [task bundle downloads](task-bundle-downloads.md).

## Verified streams on every adapter (SN-U1, 2026-10-01)

Sparse dataset publication can use the GCS generation-aware storage port. Its
exact-key metadata batch checks sizes and returns live generations. A cold
read checks `if_generation_match` on each raw range and verifies the object's
SHA-256. A failed precondition refuses publication. A recorded proof lets later
checks compare the live generation and size without a body read. See the
[dataset loading pipeline](dataset-loading-pipeline.md).

Only GCS implements `InventoryStorage`. Its `upload_receipts` hook reports
successful byte, file and layer writes in the caller's context, with full
sizes even on reuse. Registered streaming transfers check the returned
receipt directly. They select `single_attempt` to schedule the adapter's
four attempts across passes. Other callers keep the adapter's retry loop.
For recovery, `available_generations` keeps matches
beside a 404. Wrong sizes, incomplete batches and provider errors still fail.
The final `object_generations` check requires every key.

The port reads a whole object as a verified stream: `open_reader(digest, *,
expected_size)` returns a blocking `storage_stream.VerifyingReader` that fetches ranges
and raises `CorruptObject` at end of stream when the size or SHA-256 differ, so a
consumer that reads to the end has been verified without holding the object. Writes
from a stream need no local file: `put_stream(reader, *, size)` stores an object up to
`SMALL_OBJECT_BYTES` (2 MiB) with `put_bytes`, and otherwise uploads through a
`HashingReader` to a `staging/` object (`if_generation_match=0`), checks the declared
length, copies it to its digest's key and deletes the staging object either way
(`Blob.delete` deletes the generation the upload wrote, so a versioned bucket keeps no
noncurrent copy; it takes no `generation` argument) (`read_range` reads one unverified window of an object, for previews);
`sweep_staging` (run by `content_store_sweep` with `--delete`, for staging objects
older than a day) removes what a crashed upload left (SN-U5). A refused staging delete
(403) is a logged warning, never a failed upload, since the digest key is already
published; the sweep logs how many it left for a refusal (an object already gone is not one) and goes on. Since 2026-10-10
`ge-dev-runtime`, `ge-poc-storage` and each contributor account from
`infra/control-plane/dev/developers.tf` may delete in the CAS bucket only under `staging/`
(`roles/storage.objectUser` with an IAM condition on that prefix, `cas_staging_delete` in
`infra/control-plane/dev/main_vm.tf`); their `gePocCasRuntime` role has no delete. GCS
resumable uploads send `StorageSettings.upload_chunk_bytes` per request (a 256 KiB
multiple, refused at settings load otherwise). The GCS adapter no longer keeps a
per-process set of digests it believes present: after another process's sweep deleted
an object, that set let a `put_*` skip the upload and acknowledge an object that was
gone. A client's own upload lands in staging before any content address: `upload_url(name)`
signs a V4 PUT of `staging/uploads/<name>` (header
`x-goog-content-length-range: <size>,<size>`, at most 15 minutes; a PUT because storage
ignores that header on a resumable session's start), so the client never writes a digest key it could poison nor more bytes than it listed; a local store signs nothing (None) and the API takes the bytes itself through
`put_staged`, which writes `tmp/upload-<name>` (GCS: deletes any earlier copy, then writes
create-only). The client can write its staging object again for as long as its signed URL
lasts, so a staged read is of one version: `open_staged` returns the
stream with the version it reads (GCS: the object's generation, which every ranged read
and the rewrite then name, so a replaced object reads as not found; local: the file's
inode, since a write puts a new file in place), and `publish_staged(name, version=...)`
copies that version alone to the digest key and raises `CorruptObject` when the object is
no longer that version (GCS: the `put_stream` rewrite with `sourceGeneration` and the md5
settle; local: a hard link claimed from the staged path and checked before it is renamed).
A staged read on GCS is ranged reads of that generation, each retried on a transient
error as other reads are. The staged copy stays after a publish;
`drop_staged(name, version=...)` deletes that version, and `clear_staged(prefix)` deletes
every staged object whose name starts with the prefix (GCS: each listed generation, a
refused listing or delete logged and left; local: the matching `tmp/upload-*` files), which
is how an upload session that ends unfinished removes its files. All sit under the swept staging paths.
`infra/control-plane/dev/cas_bucket.tf` imports the `${var.project_id}-cas` bucket with `prevent_destroy = true` and configures CORS (`PUT` from `https://${var.public_web_host}`, `Content-Type` and `x-goog-content-length-range`, `max_age_seconds = 3600`) so browser uploads can PUT directly to signed GCS URLs.
SN-U14 removed `get_bytes` from the port (adapters keep it for tests), and a static
guard, `packages/ge-core/tests/test_control_plane_stores_nothing.py` with its
`control_plane_allowlist.toml`, fails on the next control-plane whole read, temp tree or
data-dir path that does not name its host and reason.
The [Search v2 writer](catalog-search-index.md#search-v2-index-pair) uses
`SCRATCH` for the two indexes it packs with `put_dir`. It attempts to remove the
staging tree in `finally` and stores the manifest separately with `put_bytes`.
The [Cloud Run job](gcp-control-plane.md#search-v2-build-job) names its
`search-v2-build/` workspace under `data_dir` on the execution host (`EH`).
It [publishes the manifest digest](catalog-search-index.md#publishing-and-refreshing-search-v2)
in PostgreSQL after both uploads succeed.
The [Search v2 reader](catalog-search-index.md#loading-a-search-v2-pair)
uses `DERIVED` for the pair it unpacks with `extract_dir`. It counts files
left by failed cleanup against any scratch budget the caller sets.
The `STREAM` entry covers the [workflow ZIP](trace-data.md#downloading-a-workflow-sta-1417)
reader's bounded in-memory GCS requests for one response.

For a linked CLI proxy, and to try a workflow's private database, the API creates one
private socket directory under `GE_DATA_DIR`. The ephemeral Tailscale node holds its state in memory.
The API's lease reaper removes the directory when the node exits.

## Immutability and Copy-on-Write Invariants

1. **Write-Once Blobs**: Once a digest is written to CAS, it is immutable. Overwriting an existing key with different bytes is rejected at the storage adapter layer.
2. **Copy-on-Write Task Editing**: When a user modifies a task in the Task Authoring Workbench, the system does not mutate the existing task bundle. Instead, it compiles a new bundle, generates a new SHA-256 digest, and creates a draft revision row in Postgres.
3. **Deduplication**: Identical files across disparate benchmarks (e.g., shared Python utility scripts or benchmark entrypoint shims) share the same underlying CAS blob, minimizing storage costs.

Skill2Env generations retain every creation and revalidation receipt, including
intermediate validations after the portfolio origin selects a newer receipt.
Reachability follows typed `project_input.snapshot_digest`,
`project_world.build_evidence_digest` and `world_identity.build_evidence_digest`
references and expands the original project manifest. Referenced-only storage sync therefore preserves acquisition metadata,
even after phase purge or revalidation. Unknown objects still are not deleted by
the purged-run sweep; only its owned, unreachable roots and leaves are reclaimed.

## Prepared display reads

Task workspace text and completed, scrubbed ATIF playback have versioned derived
Postgres projections to avoid repeated object reads on navigation. Task source and
archive digests remain authoritative. Trial rows bind to the retained source revision,
projector version and scrub material; each step fragment is at most 128 KiB.
Source changes invalidate projections transactionally. These tables do not replace
raw CAS bundles or run evidence; see [prepared display reads](prepared-display-reads.md)
and the derived-content exception in [ADR-0002](../adrs/adr-0002-content-addressed-task-store.md).
