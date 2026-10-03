---
type: runbook
title: "Runbook: Benchmark Onboarding onto GCP Batch"
description: "Step-by-step operational guide for onboarding new evaluation datasets onto the two-VM GCP Batch execution lane."
resource: "infra/gcpbatch/README.md"
tags:
  - runbook
  - onboarding
  - gcp-batch
  - docker
  - terraform
  - verification
timestamp: "2026-10-02T05:50:33Z"
status: stable
sources:
  - "docs/benchmark-onboarding.md"
verified:
  by: "claude/okf-stale-claims"
  at: "2026-10-03T01:28:16Z"
  details: "Stale-claim repair (2026-10-02, PR review): Step 6 submits through ge-ingest job-submit with --sandbox gcpbatch; the nonexistent trial-inspect command is replaced by where ingest records the evidence authority."
  method: "Stale-claim repair (2026-10-02): read Step 6 against ge_api/cli.py job-submit flags (--sandbox, --project, --region) and its task argument (a stored Task UUID, per Codex review on PR 656), searched cli/ and services/ for trial-inspect (none), and read trial_policy.completed_graded_run for _ge_evidence_authority, including its legacy_unverified CLI_TASK_RUN import exception (Codex review on PR 656). Earlier: U11 (2026-10-02): searched this note for the worker key, worker credential, vault, phase_storage and lane_output_storage_for and read each hit against factory.gcp_worker_credentials, gcp_batch/credentials.worker_credentials, the five clients and job_logs/content_store_sweep signatures; rewrote the passages that named the vault key; test_factory_bundle_close_invokes_all_six_gcp_clients (impersonated, no vault read) and test_gcp_log_client_uses_the_impersonated_worker red then green. Earlier: Batch NAT ports (2026-10-01): step 5 now says each region's Cloud NAT allocates ports dynamically (64 doubling to 4,096) and that a plan turning it off is wrong; re-read against infra/gcpbatch/README.md and main.tf. Earlier: ticket 453 (2026-09-20): the README no longer lists retention as a tfvars setting and says the batch bucket has no delete rule; step 5 now warns against a plan that adds one; re-read against infra/gcpbatch/README.md and main.tf. Earlier: 420 revert: the worker settings no longer carry a provider key, so this runbook is unchanged in substance. Earlier: re-reviewed, nothing this note documents changed. Earlier: PR357 source review: Batch onboarding now distinguishes the IAM-private LiteLLM management origin from the public inference facade. Prior evidence: 233b round two re-verified regional runner-image readiness and frozen gateway-channel behavior; ticket 187 re-attested the rebuild-hint command and version-skew guidance."
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/schemas/task-toml.md"
depends_on:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
implements:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
supersedes:
  - "docs/benchmark-onboarding.md"
---

# Runbook: Benchmark Onboarding onto GCP Batch

## Overview and Purpose

This runbook specifies the end-to-end operational procedure for onboarding a new evaluation dataset onto the isolated Two-VM GCP Batch execution lane. Following this procedure guarantees that container images, boot disks, Terraform variables, and task shapes satisfy platform invariants.

## Prerequisites
- Administrative access to Google Cloud Artifact Registry (`us-east1-docker.pkg.dev/general-environments/...`).
- A Linux x86_64 host (e.g. Beast build server) with Docker and `gcloud` CLI installed.
- Local repository clone with dependencies installed (`mise run setup` or `uv sync`).
- Gateway-backed harnesses require the API and worker to use the IAM-private
  `gateway_url` plus its identity-token audience for management, and the public
  `runtime_gateway_url` for sandbox inference. Follow the platform-gateway
  section of `infra/gcpbatch/README.md`; never give a Batch VM the private
  management origin as its runtime address.

## Step 1: Validate Task Shape and Configuration
Ensure all tasks in the dataset follow the canonical two-phase shape:
1. `task.toml` must declare:
   - `[environment] docker_image = "<dataset>-env:<version>"`
   - `[verifier] environment_mode = "separate"`
   - `[verifier.environment] docker_image = "<dataset>-grader:<version>"`
   - `artifacts = ["/app/solution.patch", ...]` (explicit output paths).
2. `[verifier.env]` must use safe parameter expansion (`${NAME:-}`) so containers run cleanly when optional secrets are absent.

## Step 2: Build Base Images on Beast
Execute Docker image builds on the x86_64 Beast build host:

```bash
# Build Agent Environment Image (World + Agent CLIs)
docker build -t us-east1-docker.pkg.dev/general-environments/datasets/<dataset>-env:<version> \
  -f datasets/<dataset>/Dockerfile.env .

# Build Grader Environment Image (RewardKit + Judge CLIs)
docker build -t us-east1-docker.pkg.dev/general-environments/datasets/<dataset>-grader:<version> \
  -f datasets/<dataset>/Dockerfile.grader .
```

## Step 3: Push Images to Artifact Registry and Record Metadata
Authenticate and push built images to Google Artifact Registry:

```bash
# Push Images
docker push us-east1-docker.pkg.dev/general-environments/datasets/<dataset>-env:<version>
docker push us-east1-docker.pkg.dev/general-environments/datasets/<dataset>-grader:<version>

# Record Image Records in Platform Registry
uv run python scripts/push_task_image.py \
  --image us-east1-docker.pkg.dev/general-environments/datasets/<dataset>-env:<version> \
  --kind agent
```

## Step 4: Bake GCP Resident Boot Disk Image
Bake Docker layers into the GCP Batch VM boot image family to ensure sub-second startup:

```bash
# Execute Boot Image Baking Workflow
make bake-batch-boot-image DATASET=<dataset> VERSION=<version>
```

Verify that the new image family `ge-batch-<dataset>` exists in GCP Compute Engine.

## Step 5: Update Terraform Infrastructure Configuration
Update `infra/gcpbatch/<env>.auto.tfvars`:

```hcl
dataset_boot_images = {
  "<dataset>" = "projects/general-environments/global/images/family/ge-batch-<dataset>"
}
```

Apply Terraform updates:

```bash
cd infra/gcpbatch
terraform init
terraform apply
```

The batch bucket is the record of every finished run and carries no delete rule (453). A plan
that adds a `lifecycle_rule` to `google_storage_bucket.batch` is wrong: stop and do not apply it.

Each region's Cloud NAT allocates ports dynamically, 64 per VM doubling up to 4,096 (2026-10-01):
the static 64-port default dropped agents' parallel `api.anthropic.com` connections. A plan that
turns `enable_dynamic_port_allocation` off on `google_compute_router_nat.nat` is wrong.

## Step 6: Execute End-to-End Trial and Verify Attestation
Submit a verification trial and confirm output attestation:

```bash
# Submit Verification Job (ge-ingest, from services/api; not the `ge` authoring CLI)
# <task_id> is the stored task's UUID (job-submit loads Task by UUID), not a path
uv run ge-ingest job-submit <task_id> --agent codex \
  --sandbox gcpbatch --project <project> --region <region>
```

No CLI command inspects attestation. Ingest records it on the trial as
`harbor_payload._ge_evidence_authority`, and an attested GCP Batch trial reads
`batch_attested`. For a newly executed trial, `completed_graded_run` in
`services/api/src/ge_api/services/trial_policy.py` counts only `host_attested` and
`batch_attested` as complete; it also accepts `legacy_unverified` for a task grade
brought in by a `CLI_TASK_RUN` CLI import.
