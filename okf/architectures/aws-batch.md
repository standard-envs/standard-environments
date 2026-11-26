---
type: architecture
title: "AWS Batch Resilience Lane (retired)"
description: "Retired 2026-10-02: the custom AWS Batch lane, its estate and its database objects are gone; this tombstone says what replaced them."
resource: "services/api/migrations/versions/20261002_0100_retire_aws_batch.py"
tags: [aws, batch, retired]
timestamp: "2026-10-05T22:38:43Z"
status: deprecated
sources:
  - resource: "services/api/migrations/versions/20261002_0100_retire_aws_batch.py"
verified:
  by: "claude/retire-ec2-lane"
  at: "2026-10-05T22:38:43Z"
  details: "Account inventory (2026-10-05): one sentence confirming none of the lane's AWS resources remain. Earlier: EC2 lane retired (2026-10-05): two sentences now say the registry puller and the ec2 host lane left on 2026-10-05. Earlier: Docs folded into okf (2026-10-03): the frontmatter no longer names docs/implementation/aws-batch.md (the historical implementation ledger) as a source, deleted with the docs/ tree. Body unchanged. Earlier: Retired (2026-10-02): the note is a tombstone; every module, test, Terraform root and table it described is deleted in the same change."
  method: "Account inventory (2026-10-05): read the describe/list output of 17 regions (vpcs, nat gateways, s3 buckets, ecr, secrets, batch) in the principal's notes. Earlier: EC2 lane retired (2026-10-05): read against ge_core/lanes.py (docker, gke, gcpbatch rows) and the deleted infra/gcpbatch/registry_puller.tf. Earlier: Docs folded into okf (2026-10-03): attestation only for the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Earlier: Retired (2026-10-02): checked that rg for awsbatch/aws_batch/AwsBatch outside okf, docs, migrations and historical test strings finds nothing, that the retirement migration drops the three journal tables, run_groups.aws_admission_deadline, run_groups.parallelism and the aws_resources_complete check (test_migrations round trip), and that prod held no awsbatch job or allocation (read-only query, 2026-10-02)."
  status: pass
stale_after: "2027-04-02"
related:
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/run-submission.md"
depends_on: []
covers:
  - "services/api/migrations/versions/20261002_0100_retire_aws_batch.py"
  - "packages/ge-core/src/ge_core/aws_batch/*.py"
  - "packages/ge-core/src/ge_core/adapters/aws_batch_runner.py"
  - "packages/ge-core/src/ge_core/adapters/s3_storage.py"
  - "packages/ge-core/tests/test_aws*.py"
  - "services/api/src/ge_api/db/tables/aws_batch.py"
  - "services/api/migrations/versions/20260905_*aws*.py"
  - "services/worker/src/ge_worker/aws_batch_journal.py"
  - "services/worker/tests/test_aws*.py"
  - "infra/awsbatch/**"
  - "infra/gcpbatch/aws_registry.tf"
  - "scripts/aws*.py"
  - "services/api/tests/test_aws_sandbox_preflight.py"
  - "services/api/tests/test_aws_configuration_admission.py"
  # Deleted with docs/ (2026-10-03); kept so a change at this path still maps here.
  - "docs/implementation/aws-batch.md"
implements: []
supersedes: []
---

# AWS Batch resilience lane (retired)

Retired on 2026-10-02. The lane ran AWS Batch on EC2 hosts in `us-east-2` with its own
private VPC, NAT gateway, S3 bucket, ECR repository, Secrets Manager copies and an
allocation journal, mirroring the GCP two-VM pipeline in AWS primitives. Nothing used it,
and the NAT gateway billed around the clock, so the principal destroyed the estate on
2026-10-01 and this change removed the code. A read-only inventory of the account on
2026-10-05 found none of it left in any region: no VPC but AWS's default, no NAT gateway,
bucket, ECR repository, secret or Batch resource of this platform's.

What went with it:

- The `awsbatch` runner environment, its lane rows, settings (`GE_AWSBATCH`), worker
  admission and allocation journal, and the per-execution run-group fan-out it needed.
- `run.parallelism`, an AWS-only per-group wave cap; `max_concurrency` caps every lane.
- The tables `aws_allocations`, `aws_allocation_slots`, `aws_allocation_instances`, the
  columns `run_groups.aws_admission_deadline` and `run_groups.parallelism`, and the
  `aws_resources_complete` check (migration `3b8d5e2f7a10`; its downgrade recreates them).
- `infra/awsbatch/`, the GCP `ge-aws-registry` workload identity pool and the main VM's
  `ge-main-awsbatch-credentials` secret. The `ge-registry-puller` account stayed for
  the EC2 lane and left with it on 2026-10-05.

Kept for the next VM lane: the rotating source-token channel (`ge_core.source_token_channel`).
`ge_core.task_resources.task_resources` (freeze a task's CPU, memory and disk) was kept too, then
removed on 2026-11-14 (#1785): the GCP Batch lane sizes from `gcp_batch/shape.py` and never called
it, and only its `compose_demand` stays. AWS capacity
returned as a Harbor `ec2` host lane on 2026-10-02, which was retired on 2026-10-05
([tombstone](aws-ec2-lane.md)).

## Skill2Env integration (2026-10-01)

The runner factory registered Skill2Env as a purpose-specific runner for its configured backend, and the shared image builder added a `skill2env` target and repository. Skill2Env was removed on 2026-11-21 (#2571): the factory and the GCP Batch runner register nothing for it, and the image builder has no `skill2env` provider or Dockerfile target. See [Skill2Env](skill2env-authoring.md).
