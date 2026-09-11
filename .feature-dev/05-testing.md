# Testing and review: CheaperInference BYOK

## Outcome

Application implementation health: **94/100**. The affected backend, database,
and frontend gates pass. Public production enablement is intentionally blocked
by the pre-existing LiteLLM recovery requirement in OKF GW-05.

## Review findings and remedies

### Fixed: virtual-key artifact redaction

- **Symptom:** a job-scoped LiteLLM virtual key could be absent from an ingest
  scrubber when a stale ORM route did not yet expose its token ID.
- **Source:** route-secret lookup was conditional on `token_id` even though the
  reserved secret reference is durable before activation.
- **Consequence:** an echoed virtual key could reach retained Harbor evidence.
- **Remedy:** attempt the reserved route-secret lookup for every gateway route,
  fail safely for live previews, and retain an end-to-end echoed-key regression.

### Fixed: activation/revocation lock inversion

- **Symptom:** activation locked a job then its credential while revocation
  locked the credential before updating matching jobs.
- **Source:** the cancellation update was added after the credential row lock.
- **Consequence:** simultaneous activation and revocation could deadlock.
- **Remedy:** revocation establishes ownership, locks active jobs in stable order,
  then locks and revokes the credential, matching activation's lock order.

### Fixed: catalog contention and growth

- **Symptom:** unrelated users shared one provider-fetch lock and the catalog
  cache had no process bound.
- **Source:** a global flight lock and unbounded credential-keyed cache.
- **Consequence:** one slow provider call could serialize users and cache entries
  could grow indefinitely.
- **Remedy:** per-credential weak flight locks and a 256-entry LRU cache.

### Remaining release gate: LiteLLM recovery

- **Symptom:** the current LiteLLM Cloud SQL configuration has backups disabled,
  and the deployed encryption-key/salt restoration path has not been rehearsed.
- **Source:** the gateway began as a POC and the OKF hardening runbook explicitly
  defers salt introduction until existing encrypted rows are inventoried.
- **Consequence:** public BYOK would create a second encrypted copy of user keys
  without proven recovery or safe key migration.
- **Remedy:** enable and verify backup/PITR, retain deletion protection, inventory
  the pinned LiteLLM encryption dependencies without exposing values, and prove
  an isolated restore before public enablement. Do not introduce a random salt
  over existing rows.

### Mitigated: roster payload multiplication

- **Symptom:** the same catalog is repeated in each compatible harness route.
- **Source:** the existing roster contract embeds catalogs per harness.
- **Consequence:** a 200-model account can add several megabytes to the roster
  response across the full proven harness set.
- **Remedy:** BYOK routes now embed only bounded canonical choice IDs rather
  than repeating full price/capability objects for every harness. A normalized
  shared-catalog envelope remains a future API optimization.

## Verification evidence

- Python affected suite: **333 passed**.
- Web complete gate: **83 files, 1,404 tests passed**.
- Web TypeScript, ESLint, and production Next.js build: passed.
- Ruff: passed.
- Mypy: **313 source files passed** after rebasing to current `main`.
- Alembic migration round-trip, ORM schema comparison, and single-head checks:
  passed within the affected suite.
- `git diff --check`: passed.

The Brooks test review initially scored 80/100. Added coverage now includes
catalog isolation and single-flight behavior, registration 422/503 semantics,
failed-validation non-persistence, lifecycle compensation, revocation refusal and
cancellation, canonical model identity, opaque alias absence, and exact virtual
key scrubbing.

The default-off kill switch is also covered at credential visibility/custody,
roster routing, admission, and worker activation boundaries.
