---
type: adr
title: "ADR-0036: GCP Batch job write isolation"
description: "Keyless job identities and managed-folder IAM for Batch run files."
resource: "infra/gcpbatch/job_identities.tf"
tags: [adr, gcp-batch, isolation, iam]
timestamp: "2026-12-12"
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
requires the remaining rollout.

## Context

The shared Batch VM account can replace any run object under `jobs/`. A
privileged task controls its VM, so the metadata guard alone cannot enforce
cross-job integrity (TM-27). This includes manifests, completion markers,
usage and live transcripts. The lane contract puts Harbor and object writes on
the VM.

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

## Rollout

1. Prepare dedicated accounts and managed folders for fresh canary UUIDs
   through the Batch Terraform root. Enable `retain_canary_job_objects_role`
   at first provisioning and keep it enabled between canaries so the next one
   can reuse the shared role ID. The flag defaults to `false`. Use Terraform's
   account map to configure the worker. The UUID set and worker map default
   empty. A controlled submission supplies the reserved UUID, since the normal
   API generates its own UUID.
2. In the authorized canary, verify effective IAM, IAM propagation, quota,
   role-secret access, CAS handoff, relay resume, and writes using the real
   VM identity. Verify sibling-prefix writes are denied using synthetic
   objects. Finish canary jobs before retiring their accounts or rolling
   back to a worker predating the handle field.
3. Build per-job provisioning and terminal revocation using the existing job
   lifecycle and recovery paths. Drain or requeue jobs on the shared account
   and remove its broad write access, including inherited grants.

While the shared grant exists, a VM on that account can still write the
canary's objects. A dedicated account still controls files within its own
job. Retiring the managed folder removes IAM metadata and preserves run
objects in place.
