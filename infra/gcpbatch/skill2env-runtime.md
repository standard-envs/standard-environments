# Skill2Env isolated conversion runtime

The worker binds hosted conversions to shared Batch admission and phase image preparation. Live acceptance through the app remains pending.
`GE_SKILL2ENV__ENABLED=true` and `GE_SKILL2ENV__ISOLATION_POLICY_VERSION=1` alone cannot enable them; the runner refuses an absent trusted admission callback before writing code, credentials or jobs.
This adapter runs NVIDIA Research's [Skill2Env](https://github.com/NVlabs/Skill2Env) generation pipeline and GE's Harbor fork, with its upstream license and notices retained in `ge_core/plugins/skill2env/_upstream`.

## Images and identities

Use the ordinary `GE_GCPBATCH__RUNNER_IMAGE` for both outer conversion phases.
Batch overrides its entrypoint with the registered converter bootstrap command;
the image keeps the ordinary runner's entrypoint and signed GCP Batch publication.
The worker ships its own wheels through the existing `RunnerCode` CAS channel.
No separately published conversion phase image is required.
Both phases ship wheels through `GcpBatchClients.tree_cas` and read them from `CODE_STORE_ENV=gs://{settings.storage.bucket}`, the same shared CAS bucket used by `GE_SKILL2ENV_CAS_BUCKET`. Control records stay in the Batch bucket under `skill2env/control/<job>/`. Neither phase uploads wheels to the Batch bucket's `sha256/` prefix.
Optional `GE_SKILL2ENV__GENERATOR_IMAGE` and `GE_SKILL2ENV__VALIDATION_IMAGE`
override the outer image for either phase; those pinned images must start
`ge_core.plugins.skill2env.runtime`. Configure `GE_SKILL2ENV__CODEX_IMAGE` with
the upstream creator image at an immutable digest. The selected outer image's
provider entrypoint and toolchain labels are checked before submission. The default generated Codex image uses the upstream version pin; trusted operator images may use another release.
Readiness resolves `GE_GCPBATCH__EGRESS_SIDECAR_IMAGE` to an immutable digest and each phase receives that verified reference.
The production image resolver accepts Artifact Registry hosts and refuses other registries before writing credentials or jobs. Tests that inject a public-capable resolver verify that port's behavior; they do not establish production public-registry support.
The phase host authenticates Docker to the configured Artifact Registry host before pulling the private sidecar and Codex images.

Hosted provisioning is deferred to the infrastructure owners; this feature ships no Terraform resources.
For an estate with `GE_GCPBATCH__*` and `GE_STORAGE__*` already configured, the conversion settings are:

```dotenv
GE_SKILL2ENV__ENABLED=true
GE_SKILL2ENV__CODEX_IMAGE=<creator-repository>@sha256:<64-hex-digest>
GE_SKILL2ENV__GENERATION_SERVICE_ACCOUNT=<generation-account-email>
GE_SKILL2ENV__VALIDATION_SERVICE_ACCOUNT=<validation-account-email>
GE_SKILL2ENV__ISOLATION_POLICY_VERSION=1
```

Use existing phase identities supplied by the infrastructure owners. The accounts must be distinct. Leave the optional generator and validation image overrides unset to reuse `GE_GCPBATCH__RUNNER_IMAGE`. Restart the API and worker after changing their settings; the flag alone does not supply image or identity values.
Configure `GE_SKILL2ENV__GENERATION_SERVICE_ACCOUNT` and `GE_SKILL2ENV__VALIDATION_SERVICE_ACCOUNT` with identities supplied by the infrastructure owners before a hosted acceptance run. Conversion does not create or change these identities.
Both settings validate service-account email syntax during configuration loading, before a runner can write credentials or launch work. Valid email syntax does not attest IAM permissions or job-scoped access.
The generation identity can read inputs and write generation objects; the validation identity writes validation objects and accepted CAS bundles, and receives no user credential.
Neither phase can overwrite control state or the other phase's result receipt; the worker owns that journal.
Native Codex may append only a changed, valid same-account login to its sealed conversion secret; the worker compares the original launch login against the current owner vault under credential locks before publishing a replacement.
The worker must reconcile the owner login and delete the private login channel before validation starts.
The status transition waits for both durable reconciliation and a cleared secret version, including when deletion fails or a worker restarts.
A missing generation job alone does not permit login reconciliation or deletion: it also needs a bound generation receipt or durable stop evidence. Stopped pre-launch intents without a recorded version delete the exact job secret before becoming terminal; status retries interrupted deletion without depending on a rotation callback. Credential creation rechecks durable stop state before and after the provider call, removing a late secret if release won. Launch rereads the login barrier after admission and refuses generation if reconciliation has completed.

## Isolation and resource policy

The Batch adapter specifies a fresh private VM for each phase, normalising bare network and subnetwork names to Batch resource paths.
Each launch requires a trusted admission callback; the worker supplies it from the owned SQL job reservation and shared VM ceiling. Direct factory calls remain unbound and cannot launch hosted conversions.
Only the trusted host adapter mounts the VM's Docker socket and host network; generated creator and Harbor workload containers have no socket, host namespace, or cloud credentials.
The creator uses a Codex permission profile that extends workspace access and denies reads and writes to its native login directory; approval escalation is disabled.
A startup probe uses fake login bytes and refuses conversion when the host cannot enforce that profile; the network root is created with mode 0700 before its public policy files.
GE's packet-filtered allowlist proxy enforces creator network access.
The proxy denies private IPv4/IPv6, cloud metadata, and direct socket bypass; configure additional reviewed public documentation hosts through `GE_SKILL2ENV__GENERATION_ALLOWED_HOSTS`.
Hosted readiness checks both creator and build hosts with the canonical policy parser before writing credentials or consuming capacity; an empty creator list keeps it offline.
Oracle/NOP use GE's disposable source builder, immutable base-image approvals, reviewed build-host allowlists, and Harbor's no-network runtime policy.
Generated shell code remains untrusted; passing Oracle/NOP is runtime acceptance, not publication security approval.

Defaults allow four concurrent creators, eight VM CPUs, 16 GiB RAM, and a 24-hour conversion deadline; each creator receives a proportional CPU/RAM allocation and a 512-process cap.
Readiness and the runtime share a memory check: reserve 2 GiB for the host and Docker plus two 256 MiB network helpers, then require at least 6 MiB per creator. Hosted readiness bounds declared CPU/RAM budgets by the selected custom VM shape and requires room for the fixed 2-CPU, 4096-MiB validation workload plus that memory reserve. Predefined and shared-core shapes whose RAM cannot be established locally are refused; custom shapes with `-ext` remain supported.
Each task is limited to 10,000 entries and 128 MiB; the archive permits eight task trees, their containing directories, and a 64 KiB inventory.
Archive export and extraction enforce that aggregate bound and reject escaping paths, links and special files.
A separate compressed bound includes tar and gzip overhead; validation reads at most that bound plus one byte before extraction.
The remote control journal, deterministic Batch names, separate completion receipts, cancel intent, token reconciliation, and cleanup sweep survive worker restarts; sweeps report and retain jobs and secrets absent from this database.
Recovery refuses a new launch when its configured project or region differs from the persisted intent, leaving the journal intact. Restoring the matching configuration permits recovery; already running jobs remain pollable at their saved names. Completion receipts are limited to 4096 bytes and validation results to 64 KiB before JSON parsing.
Known inactive live jobs are cancelled immediately. Terminal evidence retention starts at the final provider event time, falling back to creation time only when no events exist.
Revalidation of an edited private version uses only the credential-free validation VM and cannot repin or rewrite the selected bytes.

## Acceptance before enabling

Confirm both phase identities can read shared CAS objects in a real conversion. Compare the Batch bucket's newest `sha256/` object before and after that run; no new wheel may appear there. Local tests check separate CAS stores and actual wheel bytes, but live read permissions and the no-new-object check remain pending.

Verify both phases against concurrent ordinary Batch jobs. Database-backed tests exercise the production factory, owned reservation and phase image policy; they do not establish live quota pacing or hosted acceptance.

Run a controlled GCP conversion using an owner Codex credential and verify standalone task execution and custom-benchmark membership with the same validated digest.
Exercise generation cancellation, validation cancellation, uncertain create recovery, worker restart, partial failure, and private edited-version revalidation.
Probe private addresses, metadata, proxy bypass, generated archive links, and source-build network denial from the actual workload containers.
Verify that rotated login state updates only the unchanged owner credential and that result bundles, progress records, logs, and Temporal payloads contain no login material.
Verify creator IAM cannot write a validation receipt and validator IAM cannot access the conversion secret, then confirm terminal and orphan cleanup.
Local Docker and Harbor validation needs no cloud resources; do not apply feature-branch Terraform to the shared backend for development testing.
On 2026-10-02, a branch apply created phase identities and IAM bindings before merge; the user took over GCP cleanup and further validation was restricted to local execution.
Published phase and child images do not establish cloud acceptance. The recorded local controls below do not prove a hosted Skill2Env conversion or attest the current operator enablement setting.

On 2026-10-07 UTC, the configured ordinary Batch image `batch-runner@sha256:c68304ddc3915a0078112102c076779cffd3cf20fcf68b3ea49cdc60739f9f27` installed this branch's real workspace wheels and reached the Skill2Env CLI locally. Its production bootstrap checked wheel hashes and installed without dependency resolution; only the GCS download transport was replaced by a read-only local wheel mount. The container had no network, Docker socket or login. The existing Codex creator image also passed its real startup probe using fake login bytes and no network. These checks prove packaging, launch and local creator startup; they do not prove GCS access, conversion or hosted execution.
