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
timestamp: "2026-10-06T13:11:58Z"
status: stable
sources: []
verified:
  by: "claude/list-unattested-graded-runs"
  at: "2026-10-06T13:11:58Z"
  details: "Counted evidence (2026-10-06): the attestation paragraph now says completed_graded_run also counts an invalid stamp with an unproven-isolation reason; read against trial_policy.counted_evidence. Earlier: Docs folded into okf (2026-10-03): the frontmatter no longer names docs/benchmark-onboarding.md as a source and superseded document, deleted with the docs/ tree. Body unchanged. Earlier: OKF sweep (2026-10-02): steps 2 to 5 now use the beast catalog Dockerfile layout and build.sh, push_task_image.py push and record subcommands, the bake Makefile variables, the datasets tfvars variable and make tf-plan and tf-apply; image builds and applies are marked as the principal's. Review fix (2026-10-03, round 4): the submit-time publish sentence is scoped to admin gcpbatch submissions, with the hold only when images are the sole refusal."
  method: "Counted evidence (2026-10-06): read only the attestation paragraph against trial_policy.counted_evidence and evidence.UNPROVEN_EVIDENCE_REASONS; the rest of the body was not re-read. Earlier: Docs folded into okf (2026-10-03): attestation only for the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Compared the legacy file's section outline with this note before deleting it; no legacy text was ported. infra/gcpbatch/README.md, a source of this note, changed only its pointer from docs/benchmark-onboarding.md to this runbook. Earlier: OKF sweep (2026-10-02): read steps 2 to 5 against Makefile (bake and tf targets), scripts/push_task_image.py, scripts/bake_batch_boot_image.py arguments, infra/gcpbatch variables.tf, outputs.tf, poc.auto.tfvars and README.md, docs/benchmark-onboarding.md, and cli.py dataset-images. Review fix (2026-10-03, round 4): read it against _unmapped_reasons and the ImagePublishPending branch in ge_api/services/sandbox.py and the image_publisher argument in routers/jobs.py and routers/run_groups.py. Earlier: Stale-claim repair (2026-10-02): read Step 6 against ge_api/cli.py job-submit flags (--sandbox, --project, --region) and its task argument (a stored Task UUID, per Codex review on PR 656), searched cli/ and services/ for trial-inspect (none), and read trial_policy.completed_graded_run for _ge_evidence_authority, including its legacy_unverified CLI_TASK_RUN import exception (Codex review on PR 656). Earlier: U11 (2026-10-02): searched this note for the worker key, worker credential, vault, phase_storage and lane_output_storage_for and read each hit against factory.gcp_worker_credentials, gcp_batch/credentials.worker_credentials, the five clients and job_logs/content_store_sweep signatures; rewrote the passages that named the vault key; test_factory_bundle_close_invokes_all_six_gcp_clients (impersonated, no vault read) and test_gcp_log_client_uses_the_impersonated_worker red then green. Earlier: Batch NAT ports (2026-10-01): step 5 now says each region's Cloud NAT allocates ports dynamically (64 doubling to 4,096) and that a plan turning it off is wrong; re-read against infra/gcpbatch/README.md and main.tf. Earlier: ticket 453 (2026-09-20): the README no longer lists retention as a tfvars setting and says the batch bucket has no delete rule; step 5 now warns against a plan that adds one; re-read against infra/gcpbatch/README.md and main.tf. Earlier: 420 revert: the worker settings no longer carry a provider key, so this runbook is unchanged in substance. Earlier: re-reviewed, nothing this note documents changed. Earlier: PR357 source review: Batch onboarding now distinguishes the IAM-private LiteLLM management origin from the public inference facade. Prior evidence: 233b round two re-verified regional runner-image readiness and frozen gateway-channel behavior; ticket 187 re-attested the rebuild-hint command and version-skew guidance."
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/schemas/task-toml.md"
depends_on:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
implements:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
supersedes: []
covers:
  # Deleted with docs/ (2026-10-03); kept so a change at this path still maps here.
  - "docs/benchmark-onboarding.md"
---

# Runbook: Benchmark Onboarding onto GCP Batch

## Overview and Purpose

This runbook specifies the end-to-end operational procedure for onboarding a new evaluation dataset onto the isolated Two-VM GCP Batch execution lane. Following this procedure guarantees that container images, boot disks, Terraform variables, and task shapes satisfy platform invariants.

## Prerequisites
- Administrative access to Google Cloud Artifact Registry (the `ge` repo at `<region>-docker.pkg.dev/<project>/ge`).
- A Linux x86_64 host (e.g. Beast build server) with Docker and `gcloud` CLI installed.
- Local repository clone with dependencies installed (`uv sync --all-packages`).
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
The principal runs image builds on the x86_64 Beast build host; an agent never builds or publishes a shared image by hand. Each dataset's Dockerfiles live in its catalog directory on Beast (`harbor-datasets/<dataset>/environment/agent/Dockerfile` and `environment/grader/Dockerfile`, built by the dataset's `build.sh`), not in this repository:

```bash
# on Beast, in harbor-datasets/<dataset>/
./build.sh --agent    # Agent Environment Image (World + Agent CLIs): <dataset>-env:<version>
./build.sh --grader   # Grader Environment Image (RewardKit + Judge CLIs): <dataset>-grader:<version>
```

## Step 3: Push Images to Artifact Registry and Record Metadata
On a `gcpbatch` submission by an admin, a task whose images have no live registry row starts or joins the `dataset-images/plain/<org>` workflow, which publishes and records them. When those images are the only refusal the job is held for the publish; with any other refusal the submission is refused and names the workflow. A non-admin submission is refused without starting it. `ge-ingest dataset-images plan <org>` is its dry run. The manual path is run by the principal. `$R` is the `ge` Artifact Registry repo (`<registry-host>/<project>/ge`):

```bash
# Push and record one image (arm64 builds are refused; cross-build and use `record`)
uv run python scripts/push_task_image.py push <dataset>-env:<version> --registry $R
uv run python scripts/push_task_image.py push <dataset>-grader:<version> --registry $R

# Record an image already pushed, by its resolved digest
uv run python scripts/push_task_image.py record <dataset>-env:<version> $R/<dataset>-env@sha256:<digest>
```

Both subcommands write one `environment_images` row per image, which submit-time preflight reads.

## Step 4: Bake GCP Resident Boot Disk Image
Check the [shutdown topic and operator permissions](../../infra/gcpbatch/README.md#boot-image-with-pre-pulled-platform-images) before a bake or rebake.

The principal bakes Docker layers into the GCP Batch VM boot image family so the runner's digest pull is a manifest check, not a download. The Makefile target has no family variable, so `--family` travels in `IMAGES`, ahead of the digest-pinned refs:

```bash
make bake-batch-boot-image GE_BATCH_PROJECT=<project> GE_BATCH_ZONE=us-east1-b \
  GE_BATCH_RUNNER_SA=ge-batch-runner@<project>.iam.gserviceaccount.com \
  IMAGES="--family ge-batch-<dataset> $R/batch-runner@sha256:<digest> $R/<dataset>-env@sha256:<digest> $R/<dataset>-grader@sha256:<digest>"
```

Verify that the new image family `ge-batch-<dataset>` exists in GCP Compute Engine.

Every baked image snapshots `batch-debian-12-official` at bake time, which freezes `cloud-batch-agent` on that disk. Google Batch retires old agent versions over time (observed 2026-12-03 during STA-81 smoke runs, ~97 days after baking: the 2026-08-28 `apex-agents`, `agencybench`, and `ace-food` images built on `batch-debian-12-20260730-00-p01` / `cloud-batch-agent_20260708.00_p00` were rejected before runnable 0 with `FailedPrecondition: outdated Batch agent version used`, stalling jobs in `SCHEDULED`). `scripts/bake_batch_boot_image.py` records its resolved source image, flags (`--disk-gb`, `--sysbox`, `--kernel-6-12`), registry host, and digest-pinned refs in the GCE image's `--description` JSON (families baked before STA-348 need one explicit bake first). The image is named `<family>-<UTC stamp>`; a family long enough to push that name past GCE's 63 characters is cut in the name only, and `--family` is still set whole. To refresh only the base image and Batch agent using the recorded digests (new task image pushes still require explicit refs), run manually (fails closed if no valid recipe is recorded):

```bash
make bake-batch-boot-image GE_BATCH_PROJECT=<project> GE_BATCH_ZONE=us-east1-b \
  GE_BATCH_RUNNER_SA=ge-batch-runner@<project>.iam.gserviceaccount.com \
  IMAGES="--family ge-batch-<dataset> --rebake"
```

A dataset whose tasks run Docker inside the task on the Sysbox runtime (`runtime: sysbox-runc` under `[metadata.ge] privileged_environment = true`, `okf/schemas/task-toml.md`) needs `--sysbox` in `IMAGES` too, ahead of the refs; the script then installs `fuse3` and Sysbox CE 0.7.1 before the images pull. Without it the environment fails to start on that family.

## Step 5: Update Terraform Infrastructure Configuration
Add the dataset to the `datasets` variable in `infra/gcpbatch/<env>.auto.tfvars` (for example `poc.auto.tfvars`). The key is the task org and the value names the baked family:

```hcl
datasets = {
  "<dataset>" = { boot_image_family = "ge-batch-<dataset>" }
}
```

Initialize once with `terraform init -backend-config=bucket=<project>-tfstate` in `infra/gcpbatch` and read the plan with `make tf-plan`. The release that carries the merged tfvars change applies it: Deploy's `terraform` job plans and applies `infra/gcpbatch` on every release and turns red if a fresh plan still shows changes ([main VM runbook](main-vm.md), "After a merge that changes the VM's config"). After a rebake with no merge, `gh workflow run migrate-database.yml` starts a Deploy that applies it. Never `make tf-apply` a root Deploy applies.

```bash
make tf-plan
```

`terraform output -json dataset_boot_images` feeds `GE_GCPBATCH__DATASET_BOOT_IMAGES` on the worker.

The batch bucket is the record of every finished run and carries no delete rule (453). A plan
that adds a `lifecycle_rule` to `google_storage_bucket.batch` is wrong: stop and do not apply it.

Each region's Cloud NAT allocates ports dynamically, 4,096 per VM doubling up to 65,536. The static
64-port default dropped agents' parallel `api.anthropic.com` connections (2026-10-01), and doubling
from 64 lagged `npm install` (2026-10-30: 78,710 drops as `OUT_OF_RESOURCES` on five VMs at 384 to
2,043 ports, which failed its builds with `ECONNRESET`). A plan that turns
`enable_dynamic_port_allocation` off on `google_compute_router_nat.nat` is wrong.

Since 2026-11-10 the deployment sets `GE_GCPBATCH__EXTERNAL_IP=true`, so a batch VM leaves through its
own temporary public address and the NAT carries nothing; the NAT and its port settings stay for a
deployment that leaves the setting off. A VM with an address draws one from the region's
`IN_USE_ADDRESSES` quota, and a group held by it reads "quota-paced by IN_USE_ADDRESSES".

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
`batch_attested`. The stamp no longer decides whether a grade counts:
`counted_trial` in `services/api/src/ge_api/services/trial_policy.py`
counts every complete grade except a cancelled (`absent`) trial's, on every lane
(2026-10-19), and each trial on its own whatever its siblings did (2026-10-25).
