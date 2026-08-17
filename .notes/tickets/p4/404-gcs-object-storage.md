---
id: 404
title: GCS object storage — one switch, signed URLs, and the S3 adapter moved home
spec: "§2, §7.1 category C, §5.3e, D12"
depends_on: [005]
estimate: M
---

## Context
This is the port that comes closest to the "config change" claim, and it still has two
switches instead of one.

`ge_core.adapters.factory` raises `NotImplementedError` for `StorageBackend.GCS`
(`factory.py:48-49`). But an S3-compatible adapter already exists one layer up:
`services/api/src/ge_api/storage.py` implements the same `ObjectStorage` protocol over boto3,
selected by `ApiSettings.s3_endpoint_url` (`settings.py:53`) through
`build_bundle_storage` (`deps.py:88-102`). Its own docstring says the natural home is
`ge_core/adapters/s3_storage.py` and that moving it is an import change, and `deps.py:78-81`
says the same about collapsing the switch. Both are right; nobody has done it.

So today: `GE_STORAGE__BACKEND=gcs` crashes at wiring, `GE_API_S3_ENDPOINT_URL` silently
takes over bundle storage for the API only, and the worker — which reads `ge_core` settings
and none of the API's (`settings.py:8-11`) — gets `LocalFileStorage` regardless. A worker on
GKE would write trial artifacts to a pod's ephemeral disk while the API served bundles from
GCS, and nothing would say so.

The good news is real: the digest is a genuine sha256 over a deterministically packed archive
(`local_storage.py:9-19`), the S3 adapter reuses `LocalFileStorage.archive_dir` rather than
writing a second packer (`storage.py:11-16`), and GCS speaks the S3 XML API. The content model
survives the move untouched.

## Scope
In:
- Move `S3ObjectStorage` to `packages/ge-core/src/ge_core/adapters/s3_storage.py` and wire it
  to `StorageBackend.GCS` in `build_object_storage`. `ge_api.storage` becomes a re-export or
  disappears.
- Collapse the switch: `GE_STORAGE__BACKEND` is the only storage selector. `GE_API_S3_*`
  becomes credentials/endpoint for that backend, not a second choice of backend. A
  configuration where the API and the worker disagree about the backend must fail at startup,
  loudly, not diverge quietly.
- Real GCS auth: workload identity in-cluster, ADC locally, HMAC keys only as a documented
  fallback. Do not ship a service-account JSON path as the primary route.
- `url_for` must return a genuinely signed, genuinely expiring URL on GCS
  (`storage.py:181-190` already does this via boto3 presign — verify it works against GCS's
  XML API, which is the part nobody has run). Signed URLs are the only user-facing retrieval
  path per the port contract (`ports/storage.py:53-56`), so this is load-bearing for the
  buyer-download flow.
- Two buckets, matching the settings that already exist: `bundle_bucket` and
  `artifact_bucket` (`settings.py:57-58`). State the lifecycle policy for each — bundles are
  immutable and permanent, trial artifacts are large and expirable.
- Keep 005's by-reference storage mode working. Whatever 005 lands (per-file CAS or external
  reference) must round-trip through GCS; if 005 chose external reference, this ticket has to
  say what "external" means when there is no shared filesystem — that is the interaction to
  get right, and it is why this depends on 005 rather than racing it.

Not in:
- Migrating the existing `.ge-data/blobs`. It is local POC data; re-derive rather than upload.
- A CDN in front of the bucket.
- Cross-region replication.

## Acceptance
```
GE_STORAGE__BACKEND=gcs GE_STORAGE__BUCKET=ge-bundles-dev \
  uv run python -c "from ge_core.adapters.factory import build_services; build_services()"
```
exits 0 — today it raises.

```
uv run pytest packages/ge-core/tests/test_s3_storage.py -q
```
against MinIO: `put_dir` of a real bundle then `extract_dir` reproduces a tree whose
`archive_dir` digest is byte-identical to the original's, `exists` is true for the digest and
false for a fabricated one, `iter_digests` paginates past 1000 objects, and `url_for` returns
a URL that fetches the object and returns 403 after `expires_seconds`.

```
GE_STORAGE__BACKEND=gcs uv run python -m ge_worker.main --once
```
and
```
psql -U ge -d ge -c "select archive_digest from tasks order by created_at desc limit 1"
```
show the worker and the API resolving the same digest from the same bucket.

A startup assertion test: API configured `gcs` and worker configured `local` fails at boot
with a message naming both settings.

## Notes
- `packages/ge-core/src/ge_core/adapters/factory.py:44-49` — the refusal, and its docstring at
  `:8-11` explains why failing loudly beats falling back. Keep that behaviour for any backend
  still unbuilt.
- `services/api/src/ge_api/storage.py:1-21` (the "wrong home" note), `:61` (boto3 client),
  `:181` (`url_for`).
- `services/api/src/ge_api/deps.py:74-102` — the second switch.
- `packages/ge-core/src/ge_core/adapters/local_storage.py:293-298` — `url_for` returns a
  `file://` URI locally. Anything that renders that string to a user is broken the moment the
  backend changes; grep for callers before landing.
- **Verdict for the readiness table: storage is the one port where "config change" is nearly
  true.** The content model, the digest, and the packer all survive. What is not config is
  that there are two switches, the adapter is in the wrong package, and the worker has never
  been pointed at remote storage at all.
