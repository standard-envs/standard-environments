# infra/gcpbatch — the GCP Batch execution lane (ticket 121)

Declares everything the `gcpbatch` runner consumes **by name**: a private VPC
with NAT-only egress, the runner and worker service accounts, the `ge`
Artifact Registry repo, the batch staging bucket, and the instance template
Batch jobs are created from. Sizes and retention live in `*.auto.tfvars`.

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
| `GE_GCPBATCH__INSTANCE_TEMPLATE` | `instance_template` |
| `GE_GCPBATCH__RUNNER_SERVICE_ACCOUNT` | `runner_service_account` |
| `GE_GCPBATCH__NETWORK` / `SUBNETWORK` | `network` / `subnetwork` |
| `GE_GCPBATCH__REGISTRY_HOST` | `<region>-docker.pkg.dev` |
| `GE_GCPBATCH__RUNNER_IMAGE` | printed by `scripts/build_batch_runner_image.py` (digest) |
| `GE_GCPBATCH__WORKER_CREDENTIAL_REF` | `SecretStore` ref of the worker key |

Batch requires `allocationPolicy.serviceAccount` to equal the template's
service account (`CODE_SERVICE_ACCOUNT_MISMATCH` otherwise); the runner sets
it. The worker key in the vault is POC-grade: Workload Identity Federation
replaces it once the worker itself runs in GCP.

**Version skew is refused, not tolerated.** The manifest the worker writes and
the runner image parse share `ge_core.gcp_batch.manifest` with
`extra="forbid"`; a worker newer than the runner image fails the agent phase
at manifest load (`extra_forbidden`). Rebuild and re-pin the runner image
(`make build-batch-runner`) whenever `ge_core` changes.
