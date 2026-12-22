---
type: adr
title: "ADR-0036: GCP Batch job write isolation"
description: "Keyless job identities and managed-folder IAM for Batch run files."
resource: "infra/gcpbatch/job_identities.tf"
tags: [adr, gcp-batch, isolation, iam]
timestamp: "2026-12-22"
status: stable
sources:
  - "infra/gcpbatch/main.tf"
  - "packages/ge-core/src/ge_core/adapters/gcp_batch_runner.py"
  - "packages/ge-core/src/ge_core/gcp_batch/handle.py"
related:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
  - "okf/architectures/security-threat-model.md"
  - "okf/architectures/two-vm-gcp-batch.md"
links:
  - "https://linear.app/standard-environments/issue/STA-325"
---

# ADR-0036: GCP Batch job write isolation

## Status

Accepted for [STA-325](https://linear.app/standard-environments/issue/STA-325).
The first implementation prepares an opt-in canary. Fleet-wide isolation
requires the remaining rollout. How the worker provisions job accounts is
open and awaits the principal (see Open question: Phase 2 provisioning).

## Context

The shared Batch VM account can replace any run object under `jobs/`. A
privileged task controls its VM, so the metadata guard alone cannot enforce
cross-job integrity (TM-27). This includes manifests, completion markers,
usage and live transcripts. The lane contract puts Harbor and object writes on
the VM. The same account reads the whole Batch bucket and is the accessor of
every in-flight job's secret, so such a VM can also read another job's live
credentials (2026-12-15 audit, STA-325).

## Decision

Use one keyless service account per GE job. Attach it to every Batch VM for
that job and grant it object get, list, create and delete on the GCS managed
folder `jobs/<job_id>/`. Listing lets the live relay resume at its prior
sequence, and overwriting an object requires create and delete. CAS access
continues as read and create-only under `sha256/`. The trusted worker may
act as the VM account and grants it access to the job's Secret Manager payload.

Record the account in the job's handle at submission. Both phases and
placement retries load that same handle. A regrade's new job UUID owns its
own identity and output, and the source CAS digest supplies its inputs.

Per-job conditions on the bucket would make each job edit one shared policy.
Signed URLs do not fit dynamic object names and listing. A proxy would put run
data on the control plane. Downscoped tokens would need a trusted issuer and
renewal across a phase, and remain an option if per-job account provisioning
cannot meet the measured workload.

For hosted team harness jobs, `team_private_asset_grants` is an opt-in per-job
map (default `{}`) of private asset reads, and `team_private_asset_buckets`
(default empty) allowlists the restricted private bucket names they may use.
An operator fills both in tfvars and applies them for a job UUID already in
`job_identity_canaries`; per-run provisioning is not built here and rollout
step 3 covers the remaining per-job account provisioning. Each entry names a
lowercase asset id of at most 81 characters (GCP's 100-character condition
title limit with its 19-character prefix), a bucket from the allowlist, and a
safe relative `object_prefix` with no leading slash, `..`, empty or dot
segments, wildcard or CEL characters. A trailing `/` makes a prefix grant;
otherwise the prefix is an exact object. An exact-object grant requires a
positive generation string of at most 19 digits (a GCS int64 generation) and a
`sha256:<64 lowercase hex>` checksum. A custom role `geTeamPrivateAssetReader`
permits only `storage.objects.get`, and a bucket IAM member conditioned on
`resource.name ==` for an exact object or `startsWith` for a prefix binds it to
that job's dedicated account only; no project-level IAM member binds the role,
and unrelated job accounts get no access. Prefix grants allow get by exact
object name from the manifest, not listing. The allowlist must name a
restricted private bucket in this project; validation checks the allowlist and
bucket name shape, and a lifecycle precondition refuses the known project
buckets Batch, CAS, gateway-calls, tfstate, vault, workflow-traces and
main-vm-release. Applying is the only check of project ownership, privacy,
uniform bucket-level access and other project-owned buckets (such as the Cloud
SQL export bucket, which has no fixed name here and must not be allowlisted).
In IAM the grant is name-only: it matches the object name
and does not pin generation or checksum. Generation and checksum are validated
contract metadata carried for a VM bootstrap consumer to verify at download;
they are not part of the IAM condition, so changing them does not replace the
binding, no consumer is implemented yet, and GCS IAM conditions do not enforce
them.
`retain_team_private_asset_reader_role` (default `false`) keeps the role id
between grants.

## Rollout

1. Prepare dedicated accounts and managed folders for fresh canary UUIDs
   through the Batch Terraform root. Enable `retain_canary_job_objects_role`
   at first provisioning and keep it enabled between canaries so the next one
   can reuse the shared role ID. The flag defaults to `false`. Use Terraform's
   account map to configure the worker. The UUID set and worker map default
   empty. The normal API generates its own UUID, and as of 2026-12-15 no path
   on `main` submits a job with a reserved one. The first canary's UUID,
   `a6a6ce6d-d048-4194-a982-06a48f9a3c8a`, was reserved in
   `infra/gcpbatch/poc.auto.tfvars` on 2026-12-15, and the release that
   carries that file provisions its account and folder.
2. In the authorized canary, verify effective IAM, IAM propagation, quota,
   role-secret access, CAS handoff, relay resume, and writes using the real
   VM identity. Verify sibling-prefix writes are denied using synthetic
   objects. Finish canary jobs before retiring their accounts or rolling
   back to a worker predating the handle field. A probe job that runs these
   checks as the job's own account needs no GE submission. The principal
   chose that probe over a controlled GE submission on 2026-12-15 (STA-325),
   so the worker's canary map stays empty.
3. Build per-job provisioning, in the design the principal picks from the
   open question below, and terminal revocation using the existing job
   lifecycle and recovery paths. Drain or requeue jobs on the shared account,
   then remove its broad access, including inherited grants: its `jobs/`
   `objectAdmin` and bucket-wide `objectViewer`; `roles/editor` on the default
   compute account and the bucket's legacy `projectEditor` and `projectOwner`
   bindings, once Cloud Build no longer uses that account; and the shared
   account's access to per-job secrets. Binding each secret only to its
   job's account is what closes the cross-job secret read.
4. For hosted team jobs, list the restricted private bucket in
   `team_private_asset_buckets` and declare each private asset in
   `team_private_asset_grants` with the assigned canary job UUID, then apply it;
   the bucket must be in the same project with uniform bucket-level access.
   Verify the real VM account can download the object and another job account
   is refused. No private bucket or fixture name belongs in this public
   repository.

While the shared grant exists, a VM on that account can still write the
canary's objects. A dedicated account still controls files within its own
job. Retiring the managed folder removes IAM metadata and preserves run
objects in place.

## Open question: Phase 2 provisioning

The Decision fixes the identity a job runs as: an account used for that job,
attached to every phase VM, granted only its own folder and saved in the
handle. It does not fix how the worker provisions that account. Each account
needs the runner's project roles (`runner_project_roles` in `main.tf`) and its
CAS grants. Two designs meet the Decision and await the principal's ruling on
STA-325:

- **Create an account per job.**
  - Worker authority: create and delete accounts, set their IAM policies, and
    set the project and CAS bucket policies. The grant behind the last two
    sits on the project and can carry a `modifiedGrantsByRole` condition
    limiting it to the roles a job account needs; Cloud Storage honors it.
  - Shared policies each job edits: the project and CAS allow policies, the
    same shared-policy edit that ruled out per-job bucket conditions above.
  - Launch delay: each launch waits for the new account and its grants to
    propagate.
  - Reuse: none; the account is deleted when its job ends.
- **Lease from a Terraform-made pool.**
  - Worker authority: act as the pool accounts and set the IAM policy of each
    job's managed folder.
  - Shared policies each job edits: none; Terraform grants each pool account
    its project and CAS roles once.
  - Launch delay: the folder binding must propagate before the job writes.
  - Reuse: an account is leased again only an hour plus IAM propagation after
    its last VM ends, since an access token taken from a VM stays valid for up
    to an hour. The pool's size limits concurrent jobs.

Downscoped tokens keep the shared VM account, so they do not close the
cross-job secret read.
