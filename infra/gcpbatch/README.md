# infra/gcpbatch — the GCP Batch execution lane (ticket 121)

Declares everything the `gcpbatch` runner consumes **by name**: a private VPC
with NAT-only egress, the runner and worker service accounts, the `ge`
Artifact Registry repo, the batch staging bucket, and the boot image families
Batch jobs boot from. Retention and image families live in `*.auto.tfvars`;
machine type, spot, and disk size are runtime settings (below).

```
cd infra/gcpbatch/bootstrap && terraform init && terraform apply -var project_id=<project>
cd .. && terraform init -backend-config=bucket=<project>-tfstate && terraform apply
terraform output            # names -> GE_GCPBATCH__* (see below)
terraform output -raw worker_service_account_key_json   # -> vault, once
```

Runtime settings, all names:

| Setting | Output |
|---|---|
| `GE_GCPBATCH__PROJECT` / `REGION` | `project_id` / `region` |
| `GE_GCPBATCH__BUCKET` | `bucket` |
| `GE_GCPBATCH__BOOT_IMAGE` / `DATASET_BOOT_IMAGES` | `boot_image` / `dataset_boot_images` (JSON) |
| `GE_GCPBATCH__RUNNER_SERVICE_ACCOUNT` | `runner_service_account` |
| `GE_GCPBATCH__NETWORK` / `SUBNETWORK` | `network` / `subnetwork` |
| `GE_GCPBATCH__REGISTRY_HOST` | `<region>-docker.pkg.dev` |
| `GE_GCPBATCH__RUNNER_IMAGE` | printed by `scripts/build_batch_runner_image.py` (digest) |
| `GE_GCPBATCH__WORKER_CREDENTIAL_REF` | `SecretStore` ref of the worker key |

The runner sets `allocationPolicy.serviceAccount` to the runner SA. The worker
key in the vault is POC-grade: Workload Identity Federation replaces it once
the worker itself runs in GCP.

**Version skew is refused, not tolerated.** The manifest the worker writes and
the runner image parse share `ge_core.gcp_batch.manifest` with
`extra="forbid"`; a worker newer than the runner image fails the agent phase
at manifest load (`extra_forbidden`). Rebuild and re-pin the runner image
(`make build-batch-runner`) whenever `ge_core` changes.

See also `docs/benchmark-onboarding.md` for the per-dataset checklist.

## Boot image with pre-pulled platform images

Every Batch phase boots a fresh VM, so a stock image re-pulls every task image
from Artifact Registry (apex env is 5.57 GB: ~5.5 min per phase). Bake once:

    make bake-batch-boot-image GE_BATCH_PROJECT=<project> GE_BATCH_ZONE=us-east1-b \
      GE_BATCH_RUNNER_SA=ge-batch-runner@<project>.iam.gserviceaccount.com \
      IMAGES="<runner@sha256:…> <env@sha256:…> <grader@sha256:…>"

**One boot image family per dataset** (principal, 2026-08-28): platform images differ
per dataset and a single family would grow without bound, so bake `--family
ge-batch-<dataset>` (e.g. `ge-batch-apex-agents`) holding the runner plus that
dataset's env/grader images, and list it under `datasets` in the tfvars.
`make tf-apply` resolves the family; `terraform output -json dataset_boot_images`
feeds `GE_GCPBATCH__DATASET_BOOT_IMAGES`. The runner still pulls by digest; with the layers
resident that is a manifest check. Rebake after every `scripts/push_task_image.py`.

## Machine type, spot, and placement fallback (inline instance policy)

Batch jobs no longer use instance templates (a template silently pins the machine type).
The runtime builds an inline instance policy per job from:

- `GE_GCPBATCH__BOOT_IMAGE` / `GE_GCPBATCH__DATASET_BOOT_IMAGES` — family self-links from
  `terraform output boot_image` / `dataset_boot_images`.
- `GE_GCPBATCH__MACHINE_TYPE` (default `e2-standard-4`), overridable per job via
  `sandbox.machine_type`.
- `GE_GCPBATCH__PROVISIONING_MODEL=STANDARD|SPOT`, overridable per job via
  `sandbox.provisioning_model`. Spot draws on the `PREEMPTIBLE_CPUS` regional quota (0 on a
  fresh project — request it first); a preempted phase is re-run from scratch.
- `GE_GCPBATCH__FALLBACK_MACHINE_TYPE` with `GE_GCPBATCH__PLACEMENT_TIMEOUT_SECONDS`
  (default 600): a SCHEDULED phase whose Batch events report
  `RESOURCE_POOL_EXHAUSTED`, or that outlives the timeout, is cancelled and recreated once
  as `ge-<job>-<phase>-r1` on the fallback type. The POC runs `n2-standard-4` by default
  (200 N2 CPUs of quota, rarely exhausted) with `e2-standard-4` as the fallback.

Shielded-VM options lived on the template; the inline policy does not carry them (Batch
`InstancePolicy` has no shielded config). Recorded as debt on ticket 121.

## Reserve-then-run (placement without the blind wait)

`GE_GCPBATCH__RESERVE_FIRST=true` with `GE_GCPBATCH__ZONES='["us-east1-b","us-east1-c","us-east1-d"]'`:
before each phase the worker creates a one-VM on-demand reservation
(`ge-<job>-<phase>[-rN]-res`) trying `[machine_type, fallback_machine_type]` x zones; each
attempt answers in ~15 s with READY or `ZONE_RESOURCE_POOL_EXHAUSTED`. The Batch job is
then pinned to that zone and consumes the reservation; it is released when the phase ends
(or by the reconciler for terminal jobs). No capacity anywhere -> the job queues unpinned as
before. Requires the `geBatchReserver` custom role on the worker SA (Terraform).
Measured facts behind this: ticket 121 finding (m).
