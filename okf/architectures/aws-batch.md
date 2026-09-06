---
type: architecture
title: "AWS Batch Resilience Lane"
description: "Instant EC2 acquisition and unmanaged AWS Batch execution beside GCP, with explicit partial-capacity refusal and durable recovery."
resource: "packages/ge-core/src/ge_core/adapters/aws_batch_runner.py"
tags: [aws, batch, resiliency, execution, capacity]
timestamp: "2026-09-06T03:04:51Z"
status: draft
sources:
  - resource: "docs/implementation/aws-batch.md"
  - resource: "services/worker/src/ge_worker/aws_batch_journal.py"
  - resource: "infra/awsbatch/region/main.tf"
verified:
  by: "process:aws-batch-implementation"
  at: "2026-09-06T03:04:51Z"
  method: "source inspection and focused tests; live execution blocked by zero applied EC2 quota"
  status: warning
stale_after: "2026-09-20"
related:
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/run-submission.md"
  - "okf/runbooks/worker-loop.md"
  - "okf/architectures/content-addressed-storage.md"
depends_on:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
covers:
  - "packages/ge-core/src/ge_core/aws_batch/*.py"
  - "packages/ge-core/src/ge_core/adapters/aws_batch_runner.py"
  - "packages/ge-core/src/ge_core/adapters/s3_storage.py"
  - "packages/ge-core/tests/test_aws*.py"
  - "services/api/src/ge_api/db/tables/aws_batch.py"
  - "services/api/migrations/versions/20260905_*aws*.py"
  - "services/worker/src/ge_worker/aws_batch_journal.py"
  - "services/worker/tests/test_aws*.py"
  - "infra/awsbatch/**"
  - "scripts/aws*.py"
  - "packages/ge-core/src/ge_core/config.py"
  - "packages/ge-core/src/ge_core/adapters/factory.py"
  - "packages/ge-core/src/ge_core/harbor/batch_evidence.py"
  - "images/batch-runner/Dockerfile"
  - "scripts/build_batch_runner_image.py"
  - "services/api/tests/test_aws_sandbox_preflight.py"
---

# AWS Batch resilience lane

## State and boundary

This worktree contains an implementation in progress. The application switch is
**disabled**. Ohio infrastructure, runtime images and the egress sidecar are deployed; no real
Harbor execution on AWS has passed acceptance. Source/test results do not imply
that the live lane is ready.

The provider is explicitly selected with `sandbox.provider = "awsbatch"`.
GCP and Docker retain their existing paths. AWS credentials belong to the platform;
model credentials retain Harbor's separate agent/judge channels. The worker's
ordinary default environment cannot be set to AWS.

## Acquisition and execution

The API freezes task-derived CPU, memory and disk requirements. An AWS run group
creates one physical job for each task/target/sample slot. Each physical job has
one Harbor target and one attempt. The group read model continues to summarize
children by task; logical slot lineage identifies every physical execution.

Absent `run.parallelism`, every requested execution is eligible together. A
positive explicit limit creates deliberate waves. AWS dispatch uses its own
per-tick cap (500 by default), independent of local/GCP limits, and separate SQL
sessions with bounded parallel SDK work. The first claim persists one initial-group
acquisition deadline. Later ticks cannot renew it, including groups larger than
500. Explicit concurrency waves and operator retry attempts get a fresh window.
The single-task jobs endpoint accepts exactly one AWS execution; use run groups
for multiple targets or samples.

Regional inspection checks applied standard On-Demand vCPU quota, observed usage,
CPU/memory/architecture compatibility, available zones, subnet addresses and
instance-type offerings. These are eligibility observations, not a physical
capacity guarantee. The instant `CreateFleet` result supplies that guarantee.
Recent success/startup ranking fields exist, but measured regional history is not
yet connected. EBS quota and measured image-cache sizing remain incomplete.
Sizing includes both Harbor phases and declared Compose sidecars/replicas;
unsupported or unresolved resource declarations are refused. Regional disk size
is configurable, with a 100 GiB minimum.

Before Fleet, PostgreSQL commits allocation intent and execution membership, then
S3 receives its mirror. Competing workers lock the same job rows. Another region
may be tried only for a confirmed shortfall within the original acquisition
deadline. Unknown outcomes never authorize another acquisition. S3-only callers
use conditional marker writes. Late acquisitions are terminated and reconciled.

The acquisition budget is at most 30 seconds. An acquired host has at most five
minutes to start Harbor, including boot, staging and image pulls. AWS Batch has
unmanaged agent/grader pools for 2, 4, 8, 16 and 32 vCPUs. A job reserves the whole
host CPU class. GE grants execution only after validating the selected ECS host,
claiming its permanent single-use lease and draining it from scheduling. Batch
may choose a different newly acquired host in the same pool; reservation and
actual host IDs are retained separately.

Agent and grader execute on separate fresh hosts, potentially in different
regions. S3 carries hash-checked bundles and phase evidence, with streaming copy
and conditional multipart publication for large objects. Mirrored image aliases
resolve to immutable regional ECR digests; embedded registry digests are refused
at preflight because retagging cannot redirect a Docker digest reference without
changing the immutable task. Shared phase runtime
invokes the existing Harbor adapter, including its environment allowlist and
role-specific credential channels. A phase completion record alone does not
replace the existing Harbor evidence/ingestion checks.

## Refusal, cancellation and recovery

Definite capacity refusal is a terminal, manually retryable failure. The automatic
retry scheduler records exhaustion for AWS capacity/startup refusals even when
the group has automatic retry budget. The existing operator retry flow creates a
new physical job with retained lineage and frozen resources.

Batch SubmitJob has no idempotency token. GE persists submission intent/name first,
then discovers an interrupted submission across all matching ListJobs pages,
adopts a canonical ID and stops duplicates. An unresolved submission remains
unknown. Cancellation revokes the grant and stops known jobs/owned instances;
inactive requires provider evidence, not merely a successful terminate request.

The reconciler scans allocation intent as well as known handles, including hosts
acquired before a handle was saved and unused reservations after placement swaps.
Host shutdown is also scheduled independently of the worker. This fallback is
not a substitute for acceptance of cancellation and orphan recovery.

## Provisioning and remaining acceptance

`infra/awsbatch/global` owns a private, encrypted, versioned Terraform state bucket.
Both global and Ohio regional state use S3 locking. The regional module provides
VPC/subnets/NAT/S3 endpoint, S3 CAS, ECR, logs, IAM, unmanaged Batch pools, launch
templates and digest-pinned runtime definitions. Instance pools start empty.

Use `scripts/aws_batch_estate.py plan --regions us-east-2` to create a saved plan,
then `apply --regions us-east-2` to apply that exact plan. The script preserves the
current runtime/sidecar digests and disk size when none are supplied. `outputs`
writes an application configuration with `enabled: false`, preserving previously
exported regions and task image maps. `aws_batch_images.py` copies pinned source
images through an isolated Docker credential directory into immutable regional
ECR tags, returning the actual amd64 image digests. Each region has a separate backend key and
Terraform data directory. Initialize the global backend after creating or
recovering its bucket; see the implementation ledger for deployed key names.

`aws_account_setup.py` is read-only unless explicitly passed `--request-quotas`;
that flag applies only to `--request-region` (Ohio by default). The 17 existing
regional requests remain open at the user's direction. Do not duplicate them.

Open work before enabling the lane: publish the selected task images and verify
their mappings; prove startup/image-pull timings; verify the host/metadata boundary
and decide whether phase-wide IAM is sufficient for the intended workloads;
complete regional rollout and live execution/cancellation/restart acceptance.
Phase IAM is currently scoped to a region and phase, not one job. No live Harbor
job has run: applied EC2 quota is zero. Keep the app disabled until acceptance.
The 500-execution worker test proves local dispatch only, not AWS throughput.
