# Deployment: CheaperInference user BYOK

## Release status

The application and migration are locally verified, but this feature is **not
approved for production deployment or public enablement**. OKF
`auth-byok-run-security-spec.md` GW-05 is a hard release gate. The existing
operator-funded CheaperInference route does not satisfy that gate for user BYOK:
user BYOK makes LiteLLM hold an encrypted serving copy of each upstream key.

Merging the application PR and enabling the product are separate decisions. The
repository has CI on push and a manually dispatched database migration workflow;
it has no checked-in push-triggered production deploy workflow. The application
PR may therefore land with rollout explicitly withheld, but no operator should
run the migration/deploy sequence below until every GW-05 item is evidenced.

No live deployment or cloud acceptance is claimed by this document.

## Hard GW-05 gate

All of the following must pass against the exact production gateway and planned
release revision. Partial completion is a failed gate.

1. Enable LiteLLM Cloud SQL backups and PITR with approved retention, RPO, RTO,
   cost, and incident ownership. Retain both Terraform and Cloud SQL API deletion
   protection. Prove a successful live backup; configuration alone is not proof.
2. Retain `connector_enforcement = "REQUIRED"`, encrypted transport, and no
   authorized networks. Verify the effective live settings and the Cloud Run
   connector path after apply.
3. Inventory the pinned LiteLLM image's runtime and migration SQL requirements,
   then separate and test those permissions. The current single password-based
   `litellm` database role is not accepted as evidence of separation.
4. Restrict LiteLLM management routes and prove that neither an unauthenticated
   caller nor a tenant virtual key can call model/key administration endpoints,
   including by addressing the public Cloud Run origin directly. Runtime
   inference must continue to work with an exact-model virtual key.
5. Inventory the deployed encryption dependencies and recoverable secret version
   identifiers without printing values. Rehearse encryption-key migration and
   decryption after an isolated database restore using synthetic fixtures.
6. Restore into an isolated destination with no production routes, workers, or
   upstream access. Before serving traffic, reconcile current disabled
   credentials, revoked keys, cancelled jobs, and expired grants. Prove that an
   older restore cannot reactivate authority.
7. Record the source revision, Terraform plan/apply, backup and restore points,
   pinned LiteLLM image, non-secret secret-version identifiers, negative
   authorization results, measured recovery time/data loss, and named operator
   approval.

Do **not** add or rotate to a random `LITELLM_SALT_KEY` over existing rows. The
pinned LiteLLM encryption behavior and current key sources must be inventoried
first; a replacement key can make retained encrypted records unreadable. Do not
copy secret values, database URLs, provider response bodies, Terraform state, or
recovered credentials into logs or release evidence.

The current branch does not satisfy this gate: `infra/litellm/gcp/main.tf` still
has LiteLLM backups disabled, the runtime/migration role is not split, and the
management-origin and restore rehearsals remain unproved. Those are deployment
prerequisites, not application-test gaps.

Fresh read-only control-plane inspection supplied for this checkpoint also shows
that the live `ge-litellm-poc-pg` instance is `RUNNABLE` but has backups disabled,
PITR disabled, Cloud SQL API deletion protection disabled, connector enforcement
`NOT_REQUIRED`, and SSL mode `ALLOW_UNENCRYPTED_AND_ENCRYPTED`; the backup list
contained no rows. The live Cloud Run environment names include
`LITELLM_MASTER_KEY` and no `LITELLM_SALT_KEY`. No values were inspected or
recorded. This is blocker evidence, not proof that introducing a salt is safe.
It also means the checked-in connector/encryption/deletion settings describe an
unapplied proposal rather than current production state.

## Checked-in infrastructure work before enablement

Use a separate reviewed infrastructure lane to make the smallest GW-05 changes.
At minimum it must:

- configure and test LiteLLM backup/PITR retention while preserving deletion and
  connector protections;
- encode the approved runtime/migration permission split after inspecting the
  pinned image's real startup behavior;
- encode management-route/direct-origin protection and negative contract tests;
- document the encryption dependency and recovery procedure without embedding
  secret values; and
- add monitoring for backup age/failure and gateway/database readiness.

Run the runbook's backendless Terraform checks first. Then inspect a protected
live plan and require no Cloud SQL replacement. An apply that replaces the
instance, weakens either deletion protection, disables connector enforcement, or
changes encryption material outside the rehearsed procedure is refused.
Because live settings currently lag the checked-in proposal, the plan must be
reviewed as an actual security transition, including connection-disruption and
rollback implications; do not infer safety from the local Terraform tests.

## Application rollout sequence

Only begin after GW-05 is signed off. Keep
`GE_CHEAPERINFERENCE_BYOK_ENABLED=false` on API and worker until the bounded
canary window; then set it true on both processes from the same release SHA.

1. Freeze the exact release SHA. Require successful main CI and confirm that the
   migration head is `c1b90f44d720` at that SHA.
2. Confirm no non-terminal jobs before changing a gateway address or master key.
   If either changes, configure the prior gateway in
   `GE_METER__LITELLM_RETIRED_GATEWAYS` until every old route is released.
3. Dispatch `.github/workflows/migrate-database.yml` from the exact current main
   SHA. It must pass its actor, environment, current-main, and successful-main-CI
   guards. Retain the workflow summary showing head `c1b90f44d720`, zero pending.
4. Deploy API, worker, and web artifacts built from that same SHA. The migration
   is additive and must precede the new processes. Do not run mixed new-code/
   old-schema workers.
5. Verify API liveness and parse `/health/ready`; HTTP success alone is not
   sufficient because the endpoint returns a body with `status: "degraded"` when
   Postgres or object storage is unavailable. Require `status: "ok"`, database
   `ok`, object storage `ok`, and the expected application version.
6. Verify LiteLLM `/health/liveliness` and `/health/readiness`, authenticated
   `/v1/models`, and an unauthenticated `/v1/models` refusal. Repeat the GW-05
   management-route negative tests against the direct Cloud Run origin.
7. With a dedicated low-value CheaperInference test credential, confirm Settings
   offers API-key storage, registration performs its live probe, and the roster
   shows distinct Platform and BYOK funding choices for the same canonical model.
8. Submit one low-budget paid canary using one retained gateway-proven harness and
   one exact inexpensive model. Require a successful terminal job, non-zero
   gateway usage, the canonical `cheaperinference/<model>` identity in retained
   results, no opaque deployment alias, and no reflected provider or virtual key
   in artifacts/logs. Retain IDs and hashes, never payloads containing secrets.
9. Run one bounded canary on each enabled execution lane before widening access.
   A healthy proxy-only call is not Harbor or Batch acceptance. Stop on any
   cleanup, canonicalization, attribution, or credential-isolation failure.

Automatic BYOK replacement retries intentionally remain disabled. A failed BYOK
run must be resubmitted so admission observes a fresh credential-scoped catalog
and price.

## Monitoring and release hold points

Watch these from the first canary through the rollback window:

- API `/health/ready` body and LiteLLM `/health/readiness`, including database
  connectivity, not only HTTP status;
- Cloud SQL backup completion/age, PITR health, connection count, and restore
  policy alerts;
- credential registration outcomes: authentication rejection is a user-facing
  422, while timeout, rate limit, and provider outage are a 503 and must not
  persist an unvalidated credential;
- BYOK jobs admitted, activated, terminal, and cancelled, grouped only by safe
  status/provider metadata;
- terminal BYOK routes with `released_at IS NULL`, their oldest safe timestamp,
  and `release_attempts`; any route reaching the worker's escalation threshold
  of three attempts requires operator attention;
- transient LiteLLM models tagged `ge_provenance=byo_api_key` and virtual keys
  whose deterministic job aliases have no matching active unreleased route;
- gateway estimated spend versus the configured per-job ceiling. Provider
  settled-cost ingestion is not automated, so the current LiteLLM estimate must
  not be presented as authoritative settled CheaperInference billing; and
- roster response size/latency for large credential catalogs. BYOK routes carry
  compact choice IDs rather than repeated full metadata; a normalized shared
  catalog envelope remains a possible future optimization.

Operational queries and dashboards must aggregate safe identifiers/counts. Do
not emit `secret_ref` contents, virtual-key plaintext, provider keys, request
bodies, LiteLLM model payloads, or credential labels.

## Rollback and containment

The release is forward-fix after a CheaperInference credential has been stored.
PostgreSQL enum values added by the migration are not removed by downgrade, and
old application code does not understand a retained `cheaperinference` credential
row. Therefore do not treat Alembic downgrade plus old binaries as a safe public
rollback.

For an application failure:

1. Set `GE_CHEAPERINFERENCE_BYOK_ENABLED=false` on API and worker. This hides
   new user custody and discovery and refuses admission/new activation without
   requiring an unsafe old-binary rollback after new enum rows exist.
2. Preserve cleanup-capable new workers. Let bounded active jobs finish, or set
   cancellation for affected jobs when security/spend requires immediate cutoff.
   Workers must revoke the virtual key, delete the transient model, and delete the
   reserved GE secret; keep retrying unreleased terminal routes.
3. Confirm zero active BYOK jobs, zero unreleased terminal BYOK routes, and no
   orphan job aliases in LiteLLM before changing worker/gateway revisions.
4. Forward-fix API/web behavior while leaving the additive schema in place. Do
   not delete audit, usage, route, or credential tombstone records to make an old
   release start.

For a credential incident, disable the affected stored credential. New
resolution is denied and active matching jobs are marked for cancellation. GE
can revoke its LiteLLM virtual keys and transient models, but it cannot prove
revocation of a user's upstream CheaperInference key; instruct the owner to
rotate/revoke it at the provider when appropriate.

For a gateway or infrastructure regression, shift only after routes are drained
or the retired-gateway configuration can still close them. Keep successful
backup/PITR, connector enforcement, deletion protection, and recoverable old
encryption-key versions; do not roll security controls back merely to restore
traffic. A restored database remains isolated until current authority is
reconciled.

## PR readiness decision

The default-off application safety switch is implemented. The application PR
must still state that public deployment is blocked on GW-05 and that merge does
not authorize migration or rollout.

One category of work remains before this can be called deployment-ready:

1. **Infrastructure/configuration:** the GW-05 work above, with live recovery and
   direct-origin authorization evidence.
The compact roster projection removes the multi-megabyte full-metadata
multiplication identified in review. A normalized shared-catalog envelope is a
non-blocking future optimization.
