# Documentation and handoff: CheaperInference user BYOK

## Outcome

The application integration is implemented and locally verified behind a shared,
default-off containment switch. It is suitable for review as a dark application
change, but it is not approved for public enablement or live paid acceptance.
OKF GW-05 remains a hard infrastructure and recovery blocker.

The existing operator-funded CheaperInference catalog and Platform route remain
separate and continue to operate independently of the user-BYOK switch.

## User and API flow

When `GE_CHEAPERINFERENCE_BYOK_ENABLED=true` is set consistently on the API and
worker revisions:

1. `GET /settings/credential-options` includes CheaperInference as an API-key
   provider delivered through `litellm_byok`.
2. A user stores a key with `POST /settings/credentials`. The API performs a
   bounded live CheaperInference `/v1/models` validation before persistence,
   returns only credential metadata, and stores the plaintext only through the
   configured `SecretStore` reference.
3. `GET /agents` exposes distinct Platform and `byo_api_key` route choices for
   each compatible harness with retained LiteLLM delivery proof. A BYOK route is
   identified by canonical provider model, funding route, gateway, and the
   caller-owned credential UUID. Its roster payload contains bounded canonical
   choices rather than repeated full price/capability objects.
4. The web run builders preserve `gateway: "litellm"`, `credentialId`, and
   `byo_api_key` together. One physical job cannot mix models, providers,
   credentials, or funding routes.
5. Admission revalidates ownership and health, requires a fresh
   credential-scoped catalog observation and price, proves every selected
   harness's LiteLLM channel, and freezes one canonical model plus an opaque
   per-job alias. It does not mutate LiteLLM.
6. Immediately before launch, the worker resolves the upstream key in memory,
   creates one transient LiteLLM model registration, mints one budgeted virtual
   key scoped to that alias, and gives Harbor only the virtual key, LiteLLM URL,
   and opaque alias.
7. Result ingest maps the alias back to `cheaperinference/<model>` and scrubs
   both upstream and virtual-key material. Terminal cleanup revokes the virtual
   key, deletes the transient model and reserved GE secret, and remains
   retryable after partial failure.

Authentication rejection during registration is a sanitized 422. Provider
timeout, rate limiting, or outage is a sanitized 503. Neither path stores an
unvalidated key.

## Architecture decision

The integration copies OpenRouter's user-facing credential, catalog, admission,
price, provenance, and route-selection patterns, while intentionally changing
the runtime delivery boundary. A CheaperInference key is never materialized as
a Harbor environment variable. It is delivered only to the LiteLLM control
plane for one per-job transient model registration; Harbor receives a scoped
virtual key.

Per-job registrations were chosen over shared per-user registrations to avoid
long-lived duplicate key custody, cross-job reference counting, and cleanup in
one job affecting another. The self-hosted endpoint lifecycle supplies the
create/delete precedent. Deterministic aliases and reserved secret references
make preparation and cleanup compensating and idempotent.

The durable route stores credential identity, canonical model, immutable catalog
and price evidence, opaque alias, LiteLLM token ID, secret reference, and bounded
cleanup state. It does not store either plaintext key. Existing Platform,
OpenRouter, self-hosted, and direct subscription routes remain distinct.

## Default-off containment switch

`GE_CHEAPERINFERENCE_BYOK_ENABLED` defaults to `false`.

While false, the API omits the CheaperInference credential option and BYOK
roster routes, refuses new CheaperInference credential custody with 409, and
refuses new BYOK admission. The worker also refuses activation of an admitted
but not-yet-prepared BYOK route. Cancellation, release, and orphan cleanup remain
available so disabling the feature does not strand active material.

The flag must have the same value on API and worker revisions. The web has no
independent flag; it follows the server-authored credential options and roster.
Turning the flag on is a production authorization decision, not part of merging
or deploying the dark code.

## Known limitations

- “All harnesses” means model-using harnesses with retained LiteLLM delivery
  proof. `nop`, credentialless agents, and gateway-unproven adapters are excluded.
- Only API-key credentials and provider-catalog text/chat models are supported.
- Automatic replacement retry is intentionally refused for BYOK. A new user
  submission performs fresh credential, catalog, and price admission.
- Usage and cost come from the job-scoped LiteLLM key and frozen price estimate.
  Provider-settled billing reconciliation is not implemented, so the estimate
  must not be presented as an authoritative CheaperInference charge.
- The legacy roster envelope still repeats compact choice IDs per compatible
  harness. Full price/capability multiplication is mitigated, but a normalized
  shared-catalog envelope remains a future optimization.
- No browser acceptance, paid two-user canary, Batch-lane acceptance, deployed
  cleanup proof, or public rollout is claimed on this branch.
- A public rollback to old binaries is unsafe after user credential rows exist;
  use the kill switch, preserve cleanup-capable workers, and forward-fix with the
  additive schema in place.

## Exact validation recorded for this branch

- Affected Python suite: **333 passed**.
- Complete web gate: **83 files and 1,404 tests passed**.
- Web TypeScript type check, ESLint, and production Next.js build: passed.
- Ruff: passed.
- Mypy after rebasing to current `main`: **313 source files passed**.
- Alembic upgrade/downgrade round trip, ORM schema comparison, and single-head
  checks: passed; migration head is `c1b90f44d720`.
- `git diff --check`: passed at the reviewed checkpoint.
- Containment-specific regressions cover credential option visibility and 409
  custody refusal, BYOK roster suppression, admission refusal, worker activation
  refusal, and continued cleanup availability.
- Security/lifecycle regressions cover validation non-persistence and 422/503
  mapping, owner isolation, catalog single-flight isolation, activation versus
  revocation, preparation compensation, partial release retry, exact key
  scrubbing, canonical result identity, and opaque-alias absence.

These are local/application results. Before merge or release, rerun the affected
gates on the final diff. Before live enablement, require successful main CI,
exact-SHA migration and artifact provenance, and the protected acceptance
sequence in `06-deployment.md`.

## GW-05 live blocker

Public user BYOK cannot be enabled until the exact production LiteLLM estate has
evidence for every GW-05 requirement: tested backup and PITR with agreed
retention/RPO/RTO, API and Terraform deletion protection, required connector and
encrypted transport enforcement, separated and tested runtime/migration
permissions, management-route and direct-origin negative authorization tests,
and isolated database restore plus encryption-key migration/decryption rehearsal.

The reviewed live evidence is explicitly failing: the LiteLLM Cloud SQL instance
is runnable but has backups and PITR disabled, Cloud SQL API deletion protection
disabled, connector enforcement `NOT_REQUIRED`, SSL mode
`ALLOW_UNENCRYPTED_AND_ENCRYPTED`, and no recorded backups. The Cloud Run
environment exposes `LITELLM_MASTER_KEY` but no `LITELLM_SALT_KEY`; values were
not inspected. The checked-in Terraform still has LiteLLM backups disabled.

Do not introduce or rotate to a random `LITELLM_SALT_KEY` over existing rows.
First inventory the pinned LiteLLM version's encryption behavior and current key
dependencies without exposing values, then prove migration and decryption on an
isolated restore using synthetic fixtures. An operator-funded canary does not
satisfy this user-key custody and recovery gate.

## Delivery handoff

1. Open the application PR as default-off and explicitly state that merge does
   not authorize migration, deployment, or enablement.
2. Complete GW-05 in a separately reviewed infrastructure lane and retain its
   live backup, restore, encryption, authorization, and operator-signoff evidence.
3. After GW-05, migrate and deploy API, worker, and web from one verified main
   SHA with the switch still false; verify application and LiteLLM readiness.
4. Enable the switch consistently on API and worker, then run bounded low-value
   registration, roster, paid execution, canonicalization, redaction, usage,
   cancellation, and cleanup canaries on each enabled execution lane.
5. Widen access only after zero active/unreleased orphan material and acceptable
   roster size/latency are observed through the rollback window.

## Documentation consistency review

The modified OKF source docs describe the default-off switch, compact BYOK
roster choices, user-funded route lifecycle, and GW-05 hold. Their regenerated
graph hashes match the reviewed source files. The feature records consistently
describe the implemented kill switch and final validation counts.
