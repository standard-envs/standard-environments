# Backend implementation

## Implemented

- Added `cheaperinference` as an API-key-only credential provider whose secret is
  intentionally not materializable through `env_for`.
- Added live registration validation, credential-scoped catalog discovery, and
  one shared bounded catalog normalizer used by both user discovery and the
  existing operator-funded catalog sync.
- Added server-authored credential options and additive per-harness route
  metadata that keeps Platform and user-funded CheaperInference choices distinct.
- Added owner-scoped fresh admission, immutable price/catalog metadata, and a
  deterministic opaque deployment alias on the durable gateway route.
- Added worker-only raw-key resolution, per-job LiteLLM model registration,
  scoped virtual-key delivery, and idempotent key/model/secret cleanup.
- Added migration `c1b90f44d720`; it is the single Alembic head and matches the
  ORM schema.
- Preserved the existing operator-funded CheaperInference platform route.

## Verification

- Ruff passed on all touched Python surfaces.
- Mypy passed across 313 source files after rebasing onto current `main`.
- Independent focused core run: 61 passed.
- Independent credential and worker submission run: 148 passed.
- Independent CheaperInference sync/platform-provider run: 20 passed.
- Independent migration round-trip, schema drift, and single-head checks: 3
  passed.
- `git diff --check` passed.

## Review notes

- The implementation composes BYOK admission through the existing
  `GatewayRouteLifecycle` seam instead of adding a new composite gateway class.
- Harbor-emitted opaque model aliases are rewritten to the canonical
  `cheaperinference/<model>` identity during result ingestion.
- Credential revocation and activation now use a consistent job-to-credential
  lock order, and revocation requests cancellation of active matching jobs.
- Terminal and live-preview scrubbers include the per-job LiteLLM virtual key;
  the terminal worker regression proves an echoed key is absent from the
  retained Harbor payload.
- Catalog concurrency is isolated per credential and the process cache is a
  bounded 256-entry LRU.
- A shared default-off `GE_CHEAPERINFERENCE_BYOK_ENABLED` kill switch hides
  discovery, refuses new custody/admission/activation, and preserves cleanup.
- BYOK roster routes use compact canonical choices so full model metadata is not
  repeated for every gateway-proven harness.
- Paid two-user live acceptance and deployed cleanup evidence belong to the
  delivery phase after the OKF GW-05 recovery gate is satisfied.
