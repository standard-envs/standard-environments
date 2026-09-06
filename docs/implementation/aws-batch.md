# AWS Batch implementation ledger

Branch/worktree: `aws-batch`, based on `526ea80d`. Main was not edited.
The AWS application setting remains **disabled**. Code and Ohio infrastructure
are prepared; live Harbor execution has not passed acceptance.

## Accepted behavior

- Explicit platform-operated AWS selection beside Docker and GCP.
- Inspect configured regional estates for quota headroom, eligible instance
  types, zones and subnet addresses. Instant EC2 Fleet establishes acquisition.
- At most 30 seconds to acquire; at most five minutes from acquisition to Harbor
  startup. Run the acquired subset and refuse the remainder as manually retryable.
- No automatic capacity retries. Default admission includes every requested
  execution; an explicit positive concurrency limit creates deliberate waves.
- Freeze task/Compose CPU and memory needs and a minimum 100 GiB disk requirement.
  Agent and grader each use a fresh, single-use host and separate credential channels.

## Implemented

The API validates stored task resources and image readiness, freezes normalized
resource fields, and creates one AWS job per task/target/sample. The UI exposes
AWS readiness and optional concurrency. Single-task AWS submissions must contain
one execution; fan-out uses the run-group endpoint. Docker/GCP behavior remains
covered by compatibility tests.

The worker has independent AWS admission/dispatch limits, bounded concurrent SQL
sessions, and a durable initial-group acquisition deadline across ticks.
PostgreSQL commits allocation intent before Fleet; S3 mirrors support recovery.
A definite shortfall can try another region within that same window. Unknown
outcomes prevent another allocation. Agent and grader capacity refusal are
manually retryable through the existing lineage-aware operator flow.

The runtime uses unmanaged AWS Batch CPU-class pools, whole-host reservation,
a conditional permanent host lease, ECS draining and a startup grant. Submission
intent precedes Batch submission; paginated discovery adopts interrupted jobs
and stops duplicates. Cancellation waits for runtime proof. Reconciliation covers
orphan allocations and unused reservations. Failed phase results retain Harbor
artifacts; a missing result follows the worker's normal missing-evidence contract.

S3 transport validates content hashes and supports streamed copies and conditional
multipart publication. Task aliases map to immutable regional ECR images, with
Harbor's egress sidecar always included. Embedded registry digest references are
refused before execution because retagging cannot redirect them while preserving
the immutable task. Both phase runtimes reuse Harbor's existing execution/evidence
path; completion receipts do not replace validity checks.

## AWS resources and receipts

Account `304104589301`; home `us-east-2`. Default root CLI profile was preserved.
The `ge-awsbatch-deployer` profile has the deployment policy; its key is in the
local AWS credential store, not the repository or image build context.

Ohio contains the VPC, three private AZ subnets, NAT, S3 endpoint, security group,
private encrypted S3, immutable ECR, logs, IAM, and ten unmanaged Batch pools:
agent/grader for each of 2, 4, 8, 16 and 32 vCPUs. There are no managed worker
instances. Idle NAT and storage resources may incur charges.

Terraform state is private, encrypted, versioned and locked in
`ge-awsbatch-304104589301-state-us-east-2`:

- Global: `global/terraform.tfstate`.
- Ohio: `regions/us-east-2/terraform.tfstate`.
- Additional regions: `regions/<region>/terraform.tfstate` through the estate CLI.

The final saved Ohio plan changed only the two runtime job definitions, with
zero resources added or destroyed. Both definitions are revision 2.
Published ECR repository: `304104589301.dkr.ecr.us-east-2.amazonaws.com/ge-awsbatch`.

- Runtime tag `runtime-20260905-03`:
  `sha256:a8e2e03c52118f2b7d16daf1350405e223be23e7c2a6d83ee475c793fe6e562e`.
- Egress tag `egress-20260905-01`:
  `sha256:ac3bd2d2149414bad921ea297e88739302313b7699439e0f6e1044b8b4cd8594`.

The runtime was built on the isolated amd64 builder `ge-awsbatch-build` on beast,
without changing the user's default builder. A live image-mirror copy and its
idempotent repeat returned identical digests. Mirroring an amd64 manifest can
produce a different digest from the source multi-platform index; the CLI records
the actual target digest.

Ignored receipts are under `.ge-data/aws-bootstrap/`, including
`final-estate-plan.log`, `final-estate-apply.log`, `runtime-build-03.log`,
`runtime-image-metadata-03.json`, `image-mirror-repeat.log` and quota snapshots.
Exported application configuration is `.ge-data/aws-estates/configuration.json`
with `enabled: false`. Terraform plans, state, credentials and `.env.bak-*` are
not source artifacts and must not be committed.

## Quota status

There are 17 existing regional requests, each asking for a 2,000 standard
On-Demand vCPU ceiling. The user explicitly directed that these remain open.
Do not duplicate requests or close support cases. Ohio case: `178865449900043`.

Initial observations were 5 applied vCPUs per region; subsequent observations
were zero in all 17. Ohio was rechecked during final validation and still returned
`0.0`. The cause of that change is unverified. The boot-only acceptance probe was
refused before Fleet. No EC2 worker or Batch acceptance job has launched.

## Reproduction and rollout

From this worktree, using its `.venv`:

```sh
.venv/bin/python scripts/aws_batch_estate.py plan --regions us-east-2
.venv/bin/python scripts/aws_batch_estate.py apply --regions us-east-2
.venv/bin/python scripts/aws_batch_estate.py outputs --regions us-east-2
```

Plan preserves the current runtime/sidecar digests and disk size unless overridden.
Apply consumes the exact saved plan. Each region uses a separate Terraform data
directory and state key. Outputs preserve prior regions and task image maps and
always export a disabled application setting. Omitting `--regions` discovers all
enabled AWS Batch regions; do that only when ready to provision their idle estate.

```sh
.venv/bin/python scripts/aws_batch_images.py \
  --images task-image-sources.json --regions us-east-2 \
  --output regional-task-images.json
.venv/bin/python scripts/aws_batch_estate.py outputs \
  --regions us-east-2 --image-map regional-task-images.json
```

The source map is `local-alias -> registry/repository@sha256:<digest>`. The output
map is region -> alias -> immutable regional ECR reference. It does not modify
GCP catalog rows. Re-run preflight against the exact selected tasks before launch.
`aws_account_setup.py` inventories by default; do not pass `--request-quotas`
while the existing requests are open.

## Validation

- Full web unit suite: 1,253 passed; web type check and ESLint passed.
- Python mypy: 288 source files passed; Ruff lint and formatting passed.
- Focused real-runner worker refusal test passed: terminal failure, manual retry,
  inactive runtime proof and no compute API call.
- AWS tests cover deadlines, late allocation, partial fallback, journal races and
  restart, resource sizing, image preflight, S3 integrity/multipart, cancellation,
  phase evidence and local 1/10/500 dispatch.
- Full Python suite: 5,110 passed, 3 skipped, 8 warnings; includes migration head
  and schema/model comparison. Receipt: `full-python-final.log`.
- Both Terraform modules validate. OpenAPI was regenerated and its drift check
  passed. OKF validation has no errors/warnings and impact has no missing updates.

## Remaining acceptance and limits

1. Obtain usable applied EC2 quota through the existing cases. Then prove boot,
   real agent/grader execution, startup timing, partial refusal, cancellation,
   controller restart, and absence of leaked instances/jobs/secrets.
2. Publish the selected task images and verify regional aliases. Measured image
   cache size is not yet used in disk sizing; EBS quota and measured regional
   success history are not yet inputs to ranking.
3. Verify the untrusted-task host/metadata boundary. Phase IAM currently grants
   access by region and phase, not per job. Fresh hosts, IMDSv2 hop limit 1 and
   Harbor's credential allowlist exist, but have not established that stronger
   adversarial isolation claim. Keep the application disabled pending this work.
4. Provision the remaining regional estates when runnable, then perform the live
   scale progression to 500. The 500 fake-provider worker test is not AWS capacity
   or throughput evidence. The existing platform gateway and source CAS remain
   upstream dependencies; a complete application-cloud migration is outside this lane.

## Review

Self-review found and fixed the Linux enum comparison, uncertain grader allocation
runtime proof, cross-tick deadline renewal, worker runtime-state calling convention
and failed-result collection contract. The broader suite exposed three obsolete
compatibility assumptions: AWS SDK removal now allows only the Batch namespace,
the storage test fixture includes the runner registry, and publication census
excludes the new independently owned allocation tables. Legacy MinIO/API storage
settings remain forbidden. No independent reviewer, merge, or live success is claimed.


## Resume checkpoint (2026-09-06)

The user reports that AWS requested identity and bank-account verification and
that all requested material has been submitted. This is user-reported account
verification progress, not confirmation of approval or usable quota. The user
chose to wait on account `304104589301`; do not switch to their other AWS account.
Existing quota requests remain open; do not create additional requests.

This branch checkpoints the implementation, infrastructure source, tests, OKF and
this ledger. It is not merge-ready or enabled for live workloads. At resume, read
this ledger and `okf/architectures/aws-batch.md`, confirm the branch state, then
read the account's applied quota and existing request status before attempting
compute. Proceed through the remaining acceptance items above when capacity is
available. Reconcile migrations and current main changes in this worktree before
opening a merge-ready PR.

The initial checkpoint push gate reported two local-runner test failures during
concurrent handle reads (`owner-only regular file` / `changed while it was read`).
Both failed cases passed immediately in isolation. The affected local-runner
implementation and assertions are unchanged by this branch. The next push gate
uses one test worker and still runs the complete selected suite; revisit this
handle-read race if it recurs. Receipts: `checkpoint-push.log` and
`checkpoint-isolated-failures.log` under the ignored bootstrap directory.
