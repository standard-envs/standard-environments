# AWS Batch implementation ledger

Branch `aws-batch` (PR 248), merged with `origin/main` at `b9534427`. The lane
runs in AWS account `076463784618`, home region `us-east-2`, and passed a live
single-job acceptance on 2026-09-08. The application switch (`GE_AWSBATCH__ENABLED`)
stays off by default; the estate CLI exports a disabled configuration.

Historical deployment: worker policy **v6** (applied 2026-09-09 by the principal's session:
plan `{"update": 1, "no-op": 8}`, `aws iam get-policy-version` shows the
`PhaseSecrets` statement conditioned on `aws:RequestedRegion = us-east-2`).

## Standing rules for this account

The first account (`304104589301`) was suspended after automated capacity and
region requests. From this lane on (principal, 2026-09-08):

- **Read quotas, never request them.** `scripts/aws_account_setup.py` is
  read-only; `scripts/aws_batch_estate.py` refuses any Terraform plan that
  contains an `aws_servicequotas_*` or `aws_support*` resource or targets another
  region. No support cases, no region enablement, no account-wide opt-ins.
- **One region, `us-east-2`.** Quotas read on 2026-09-08: Running On-Demand
  Standard instances 1,920 vCPUs; All Standard Spot requests 384 vCPUs. Neither
  was touched.
- **Root credentials only for setup, never persisted.** The AWS CLI and Terraform
  use the ambient AWS credential chain (`aws login` sessions need
  `eval "$(aws configure export-credentials --format env)"`). Image publication
  uses Docker's Google Artifact Registry authentication separately; configure the
  publishing client's credential helper with
  `gcloud auth configure-docker us-east1-docker.pkg.dev` using a Google identity
  with write access to the repository. AWS session credentials do not authorize
  that push. See [Docker authentication](https://cloud.google.com/artifact-registry/docs/docker/authentication).
  Worker ADC/puller impersonation is the separate runtime read path. Nothing under
  the repository holds a credential or key; the account id appears only where the
  live-acceptance record needs it, and the code reads it from STS.

## Accepted behavior

- Explicit platform-operated AWS selection beside Docker and GCP, from one
  execution-lane registry (`ge_api.services.run_group_lanes.EXECUTION_LANES`).
- Regional inspection of quota headroom, eligible instance types, zones and subnet
  addresses; instant EC2 Fleet establishes acquisition.
- At most 30 seconds to acquire; at most five minutes from acquisition to Harbor
  startup. Run the acquired subset and refuse the remainder as a typed retryable
  system failure.
- Capacity and startup refusals are rows in the shared retry-policy registry
  (`capacity_unavailable`, `grader_capacity_unavailable`, `startup_timeout`) and
  are bounded by the group's frozen automatic-retry budget like every provider.
- Frozen task/Compose CPU and memory needs, minimum 100 GiB disk; agent and
  grader each get a fresh, single-use host and separate credential channels.

## AWS configuration isolation

Shared `Settings` isolates AWS schema validation after environment and dotenv
sources decode and merge. A legacy regional `images` map or another invalid AWS
field makes the AWS lane unavailable, whether its supplied `enabled` value is
true or false. The API still starts and unrelated settings retain their normal
validation. Direct `AwsBatchSettings` and `RegionConfig` callers remain strict;
valid AWS settings and nested environment overrides retain their behavior.

The unavailable state discards the rejected payload and retains a private invalid
marker. Readiness returns a fixed explanation without input values or validation
errors. The factory registers no AWS runner, the worker omits AWS from served
lanes, and admission/direct runner submission refuse before AWS allocation or
storage work. Restart after correcting the configuration to load the repaired
estate. Validate deployed outputs and registry credentials, then use
`scripts/aws_batch_estate.py outputs` with the required registry configuration to
refresh `GE_AWSBATCH`; this command exports existing Terraform outputs and does
not update infrastructure by itself.

This boundary does **not** catch malformed JSON syntax in `GE_AWSBATCH` or its
nested environment values: settings-source decoding occurs earlier and can still
prevent startup. It also does not suppress validation errors in other providers.

Code evidence on 2026-09-10: 113 focused tests passed, including API lifespan and
health, AWS readiness/submit refusal before I/O, worker served lanes, strict direct
models, and valid nested overrides. Twelve isolation cases failed before the fix.
Ruff and targeted source mypy passed. This evidence establishes application
behavior only; deployment and live cutover evidence are recorded separately.

The subsequent push gate exposed three existing readiness/ceiling tests inheriting
operator dotenv AWS settings. All three reproduced in isolation; explicit AWS
model fixtures repaired them without assertion changes. Eight focused AWS/readiness
tests pass. The separately failing worker cancellation test passes unchanged in
isolation; that result alone does not establish a cause for its gate failure.

## Estate

Provisioned with `scripts/aws_batch_estate.py`; the account is read from STS and
passed to Terraform as `account_id`, never typed:

```sh
eval "$(aws configure export-credentials --format env)"   # aws login session
uv run python scripts/aws_batch_estate.py global          # state bucket, worker identity
uv run python scripts/aws_batch_estate.py worker-profile  # one key for ge-awsbatch-worker
uv run python scripts/aws_batch_estate.py plan --regions us-east-2 \
  --runner-image us-east1-docker.pkg.dev/<project>/ge/aws-batch-runner@sha256:… \
  --egress-sidecar-image us-east1-docker.pkg.dev/<project>/ge/harbor-egress-sidecar@sha256:…
uv run python scripts/aws_batch_estate.py apply --regions us-east-2
uv run python scripts/aws_batch_estate.py outputs --regions us-east-2 --registry-config <GCP aws_registry output JSON>
```

`global` bootstraps `ge-awsbatch-076463784618-state-us-east-2` with local state,
migrates that state into the bucket, and applies the rest: bucket versioning,
public-access block, SSE, TLS-only policy, the `ec2fleet.amazonaws.com`
service-linked role, and the `ge-awsbatch-worker` IAM user with a managed policy
listing exactly the calls `AwsBatchRunner` makes (STS identity, quota reads, EC2
describes, CreateFleet/RunInstances, tag-on-launch, TerminateInstances on
`ge:managed=awsbatch` hosts, PassRole on the host role, ECS container-instance
lease, Batch submit/describe/list/terminate/tag on `ge-awsbatch-*`, Secrets
Manager on `ge/awsbatch/*`, S3 on `ge-awsbatch-<account>-*`). Ticket 232 adds
read/write access to the dedicated registry credential secret and removes ECR
permissions. The regional module originally applied 61 resources plus two
digest-pinned job definitions: VPC, one
public and three private subnets, NAT and its EIP, S3 gateway endpoint, security
group, encrypted private S3, immutable ECR, log group (14-day retention), IAM host,
phase and Batch service roles, and ten unmanaged Batch pools (agent/grader × 2, 4,
8, 16, 32 vCPUs). Pools hold no hosts when idle. Plan summaries for every apply
read `{"actions": {"create": …}}` with no quota, support or foreign-region entries.

Terraform state: `ge-awsbatch-076463784618-state-us-east-2`, keys
`global/terraform.tfstate` and `regions/us-east-2/terraform.tfstate`, S3
lockfile locking. Work directories and the exported configuration live under
`.ge-data/aws-estates/<account>/` (ignored).

Two defects surfaced only in the live run and are fixed in this branch:

1. The phase roles allowed `s3:ListBucket` only for their own prefix, so the
   runtime's poll for a not-yet-written `control/…/grant.json` received 403
   instead of 404 and the first job died at boot (job `ca8f338e`). ListBucket now
   covers `inputs/*`, `control/*` and the phase prefix (grader adds `agent/*`).
2. `_poll_aws_jobs` held the job row `FOR UPDATE` for the whole poll; the grader
   allocation journal's write-ahead insert takes a KEY SHARE lock on that row
   through its foreign key and blocked until the 30 s deadline, so every grader
   acquisition reported `grader_capacity_unavailable` without a fleet request
   (job `5fc9c534`). The poll now locks `FOR NO KEY UPDATE` and the journal
   serializes intents with per-job advisory locks
   (`test_grader_intent_is_written_while_the_poll_holds_the_job_row`).

## Images

Ticket 232 uses central Artifact Registry digests for runner, task and sidecar
images. See [central registry rollout](central-image-registry.md) for identity
setup, fresh-host acceptance, and cutover ordering. Task datasets remain on GCS.

The table below preserves the September 8 acceptance
images and their former ECR mirrors as historical evidence.

| Purpose | Artifact Registry source | ECR mirror (`076463784618.dkr.ecr.us-east-2.amazonaws.com/ge-awsbatch@`) |
|---|---|---|
| Runtime (`--provider awsbatch`, tag `awsbatch-b9534427`) | `ge/batch-runner@sha256:a96b8cadc8280c31bf7a5ced0baaf5b0b9a75920d20168f2198eba653a036add` | `sha256:0183ec8d9f41114cd520a29b5366ec72520a204e246990bb72d91f47ee0a6952` |
| Egress sidecar (`:main`) | `ge/harbor-egress-sidecar@sha256:2dc5b0be4d4c6540b68ac1d091bf0aeb0109fb998745afa38fa2bd8acf08f473` | `sha256:3ffa890ffc4639852259b7308fb734ac0af8fdede39b616f6ceefc94ca7375d8` |
| `agencybench-env:0.1.0` | `ge/agencybench-env@sha256:f743dc4a566a10f9b0ce45882d4575a4654ef17e097b42a988eead210ce69773` | `sha256:986dea668adf0f855b0e788a84ad2d57b7b21c12e88afa29706aca9e3db193db` |
| `agencybench-grader:0.1.0` | `ge/agencybench-grader@sha256:1bc589e23a5c1af15d14439bfbed75a92d1e0c4a19915680503de598aa4db94d` | `sha256:60710ce12d47cd2a8491ff37b335b9687e6b504c02d5640c3390188259416e91` |

```sh
DOCKER_HOST=ssh://beast uv run python scripts/build_batch_runner_image.py \
  --registry us-east1-docker.pkg.dev/<project>/ge --provider awsbatch \
  --repository aws-batch-runner --image-version awsbatch-<sha>
```

426 (was 233c): the runner contract is the manifest schema plus the Harbor
commit. Readiness derives the image's contract from its `ge.manifest_schema` and
`ge.harbor.commit` labels (`image_contract_digest`) and compares it with the
worker's `runner_contract_digest()` (`GcpBatchRunner.contract_reason()`,
`AwsBatchRunner.contract_reasons()`), never at launch. Source edits that leave
the boundary alone never flip a lane to `rebuild_required`. TODO: a checkout-less
worker's own digest via `GE_RUNNER_CONTRACT` is unwired -- no deploy sets it
yet, so that worker skips the comparison entirely; a deploy that ships no
`.git` must set this env var itself from the commit it packaged, the same way
it already sets other baked-in facts, before the worker starts.

2026-09-10: the current recovery flow supersedes the launch-only trigger below.
The worker detects incompatible images automatically, builds the provider's target
on Beast from a clean committed snapshot, verifies the published image, and adopts
its digest without editing environment settings. Builds and admission are keyed by
provider plus contract. See [automatic recovery](../../okf/runbooks/worker-loop.md#automatic-runner-image-recovery-2026-09-10)
for migration, retry and operational details. The former launch-only design follows
as historical context.

233c-2: build on demand. When a launch (233c-2b, follow-on PR) finds the
target lane behind-contract, the API enqueues one `runner_image_builds` row
keyed by the wanted digest (`ge_api.services.runner_image_builds`); a second
request for the same digest joins it via a partial unique index, never a
second build. `RUNNER_IMAGE_BUILD_EXECUTORS` (`ge_core.runner_image_build`) is
a registry keyed by `Settings.runner_image_build_executor`: `beast_ssh` runs
`scripts/build_batch_runner_image.py` locally with `DOCKER_HOST=ssh://beast`,
deriving `--registry` from `GE_GCPBATCH__RUNNER_IMAGE` the way the Makefile's
`build-batch-runner` target does. **TODO: `cloud_build` executor.** For a
GCP-hosted worker with no SSH path to a build host: a Cloud Build step
(`cloudbuild.yaml` invoking the same `build_batch_runner_image.py` staging)
pushing to Artifact Registry, never Docker Hub. The row exists
(`RUNNER_IMAGE_BUILD_EXECUTORS["cloud_build"]`) and raises `NotImplementedError`
today; adding it is a new adapter function plus wiring its GCP project/trigger
into `GcpBatchSettings`, not a branch in the launch path. On success, the
worker's own poller (`ge_worker.runner_image_builds.poll_runner_image_builds`)
calls `reset_contract_cache()` on both runners, which now also clears AWS's
`_schema_checked` one-shot flag -- a rebuilt image flips readiness without a
worker restart.

## Live acceptance (2026-09-08)

Local API on `:8011` and worker against database `ge_dev_aws248`, storage backend
`local`, `GE_AWSBATCH` set to the exported configuration with `enabled: true`,
worker profile `ge-awsbatch-worker`. `GET /run-groups/readiness` listed
`awsbatch` ready beside `docker` (ready) and `gcpbatch` (unconfigured).

```
uv run ge-ingest job-submit f5868429-486f-4473-a569-597571c063bd --agent nop --sandbox awsbatch
```

Job `3d6369e4-1e1b-4455-ac1b-b039d5f19416`, task `agencybench/code-scenario1`,
frozen resources 4 vCPU / 6,144 MiB / 100 GiB (host class 4):

| Phase | Host | Batch job | Acquired | Granted | Harbor running | Ended |
|---|---|---|---|---|---|---|
| agent | `i-0374d08c1bd6ea6cd` r6a.xlarge us-east-2 | `78eb32ea-d09f-4f1e-9262-6279264ad6b6` | 22:32:40Z | 22:33:28Z | 22:34:10Z | 22:34:48Z (exit 0) |
| grader | `i-058d3b8f0c6b20471` r6a.xlarge us-east-2 | `3dc75d32-0218-459f-8d0c-c50abb93ecec` | 22:34:52Z | 22:35:38Z | 22:36:21Z | 22:37:05Z (exit 0) |

Submitted 22:32:34Z, terminal `succeeded` at 22:37:14Z with one ingested trial
(`0974250c-16b1-4541-ba40-feafe7992ff1`, agent `nop`, reward 0.1 from the task's
deterministic grader, `_ge_evidence_authority = batch_attested`, grader window
22:36:23Z to 22:36:58Z): 4 min 40 s wall clock, of which acquisition-to-grant was
48 s and 46 s and the three image pulls about 40 s per phase. Both hosts are `terminated`; the two
earlier hosts from the failed attempts (`i-03224cacb081d234b`, `i-01fbe9f24e99de9d5`)
are terminated as well; no fleets remain and no orphaned instances carry the
`ge:managed=awsbatch` tag. Per-job secrets are deleted by the lane reconciler on
its next sweep.

Estimated spend for the acceptance: four r6a.xlarge hosts for about 8.5 minutes
in total (~$0.03 at $0.2268/h), NAT data for the image pulls (~$0.30), Secrets
Manager, S3, ECR and CloudWatch below $0.05. The estate's only idle charge is the
NAT gateway and its EIP, about $1.10/day; unmanaged pools, queues, roles and
templates are free while empty. ECR storage for the four mirrored images is about
$0.20/month.

## Review round one (PR 248)

- Worker policy: an explicit Deny on the Terraform state bucket (it shares the
  `ge-awsbatch-<account>-` prefix); CreateFleet/RunInstances fenced to the
  estate's regions (`regions` input, home plus applied regions), a launch template
  from this account, and the `ge:managed=awsbatch` request tag on fleets and
  instances. Phase roles gained `s3:AbortMultipartUpload` and the execution bucket
  a one-day incomplete-multipart lifecycle rule. Plan summaries: global
  `{"update": 1, "no-op": 8}`, region `{"update": 2, "create": 1, "no-op": 61}`.
- `runtime_state` treats a phase whose host was terminated and whose Batch job
  reached a terminal state as inactive once AWS has aged the records out, so a
  worker restarting days later can still delete per-job secrets.
- `S3NamedObjectStore.create` retries a `ConditionalRequestConflict` (409) up to
  three times before treating the marker as lost or won.
- `_launch_aws_jobs` ignores a group acquisition deadline that has already passed,
  so jobs beyond `max_aws_launches_per_tick` get their own window instead of an
  unattempted refusal.
- `worker-profile` refuses an existing `ge-awsbatch-worker` section whose STS
  account differs from the signed-in account.
- Not changed: the handle deliberately omits `retained_output_ref`. The AWS lane
  has no regrade-only execution path yet (the runner always runs the agent phase
  from a fresh host), so an operator retry after a grader-stage failure is a full
  rerun by design; a regrade-only AWS path that grades `agent.output_digest`
  without a new agent host is follow-on work recorded in ticket 229.

## Live rerun under the fenced policy (PR 248, round one follow-up)

The tightened worker policy (v3) was re-verified with one more `nop` job before
merge. It failed, and the failure found three defects.

- **Rerun 1, job `ee83a4c0-3ac8-43e9-ab49-0a9caa1aa01e` (23:38Z): refused by
  IAM, nothing launched, zero spend.** `ec2:CreateFleet` was denied on
  `arn:aws:ec2:us-east-2:076463784618:instance/*` (decoded: implicit deny, no
  matching statement). v3 granted CreateFleet on `fleet/*` and the input ARNs
  only, but an instant fleet launches its instances synchronously, so EC2 also
  authorizes CreateFleet against `instance/*`. The IAM simulator cannot model
  that path, which is why the round-one check passed. Policy v4
  (`AcquireManagedFleets`) adds `instance/*` with the same region and
  `ge:managed` request-tag conditions; `ec2:LaunchTemplate` stays on
  RunInstances only because CreateFleet never populates that key.
  `ReleaseOwnHosts` gained the `aws:RequestedRegion` fence and keeps its
  `ResourceTag` condition (see the next point). Plan `{"update": 1, "no-op":
  8}`, applied; a DryRun CreateFleet with the runner's exact request as
  `ge-awsbatch-worker` now returns `DryRunOperation`; simulation allows
  CreateFleet and TerminateInstances in `us-east-2` and denies `us-west-2` and
  an unmanaged tag.
- **The reconciler failed every sweep.** Settled `acquired` intents were never
  marked done, so each sweep re-terminated their hosts; once EC2 had aged the
  terminated instances out (about an hour), IAM could no longer evaluate
  `ResourceTag/ge:managed` and TerminateInstances came back
  `UnauthorizedOperation`, aborting the whole sweep (secrets of later jobs were
  never deleted). Fixes: the fleet client describes hosts first and terminates
  only live ones, tolerating `InvalidInstanceID.NotFound`; an intent whose hosts
  are all retired is settled `released` and released intents are skipped; one
  failing allocation is logged and counted (`ReconcileReport.failed`) while the
  others proceed. The `ResourceTag` condition therefore stays: IAM has no key
  for "instances this identity launched", and the code now never names an
  instance IAM cannot see. One sweep against the dev database settled the four
  stale `acquired` intents and the rerun's `unknown` intent as `released` and
  failed job `ee83a4c0` (`startup_timeout`, recorded before the next fix).
- **A rejected CreateFleet was silent.** The `ClientError` was swallowed into
  "acquisition outcome is unknown" and the job would have failed five minutes
  later as `startup_timeout`. `CapacityAcquirer` now logs the AWS code and
  message with the allocation id at ERROR, records the code on the intent and
  in `AdmissionResult.unknown_reasons`, and the runner fails the job at once
  with that code as `failure_reason` (`UnauthorizedOperation`, not retryable);
  the reconciler still verifies nothing launched.
- **Rerun 2, job `d648853a-d893-4dde-aca1-733b03d80355` (submitted 00:02:36Z,
  succeeded 00:07:30Z), policy v4.**

  | Phase | Host | Acquired to granted | Batch job | Harbor | Exit |
  |---|---|---|---|---|---|
  | Agent | r6a.xlarge `i-0793d51490cbd7125` | 00:02:49 to 00:03:35Z (46 s) | `416a16cf…` started 00:03:32Z | 00:04:17 to 00:04:55Z | 0 |
  | Grader | r6a.xlarge `i-0b1143ec0d888e287` | 00:05:01 to 00:05:50Z (48 s) | `dc970edd…` started 00:05:47Z | 00:06:34 to 00:07:21Z | 0 |

  One trial `e205cbc9…` ingested, reward 0.1, evidence authority
  `batch_attested`. Both hosts terminated, no live fleets or managed instances
  afterwards. Per-job secrets deleted by the reconciler sweep at 00:11:33Z (0 `ge/awsbatch/*` secrets remain). Spend: two r6a.xlarge for about
  4.5 minutes in total (about $0.02) plus NAT data for the image pulls (about
  $0.15); the failed rerun cost nothing.

## Review round three (PR 248, Codex)

- `global --plan-only` on a fresh account applied the bootstrap plan (bucket,
  user, policy, service-linked role) through the local-state path. Plan-only now
  returns after printing that plan (`test_plan_only_never_applies_the_bootstrap_plan`).
- Cross-region grader placement re-reads the grader secret the worker wrote in
  the agent region, which the worker policy could not do. Policy v5 adds
  `secretsmanager:GetSecretValue` on `ge/awsbatch/*/grader-*` only, fenced to the
  estate's regions (plan `{"update": 1, "no-op": 8}`; simulation: grader secret
  in `us-east-2` allowed, agent secret and `us-west-2` denied). Granting beats
  refusing cross-region placement: the worker authored those secrets, so reading
  them back exposes nothing new, and the fallback region is a designed feature.
- A worker that dies between `admit` and `submit` leaves an intent the reconciler
  now releases (round two), but `runtime_state` treated any journal row as
  proof of life. A released intent is now proof of inactivity, so lease recovery
  can fail or retry the job (`test_released_allocations_without_a_handle_prove_inactivity`).
- NULL `parallelism` meant a 480-task group with `n_attempts=8` could create
  3,840 hosts. The lane row now carries a slot ceiling; for AWS it is
  `GE_AWSBATCH__MAX_GROUP_SLOTS` (default 128 physical executions per group),
  refused with a 409 before any job is created
  (`test_aws_physical_slots_are_capped_by_the_lane_ceiling`). Docker and GCP
  keep their worker-side concurrency caps and no group ceiling.
- CAS conditional writes (`put_bytes`, `put_file`, multipart complete) retry S3's
  `ConditionalRequestConflict` the way `S3NamedObjectStore.create` does, sharing
  one definition of the retry constants (`test_put_bytes_retries_a_conditional_request_conflict`,
  `test_put_file_conflict_then_loss_verifies_the_winner`).
- An explicit `estimated_usd` is a per-task estimate; it is now divided across
  that task's physical slots instead of copied to each
  (`test_aws_explicit_estimate_is_prorated_across_physical_slots`).
- The fan-out migration's downgrade refuses, with a clear message, when any
  run-group task holds several physical jobs; there is no loss policy that could
  collapse them (`test_aws_fanout_downgrade_refuses_to_collapse_physical_jobs`).
- Not changed: shared per-region, per-phase roles. Per-job IAM would need a role
  or job definition per job (IAM role quota; no quota requests) and ECS task
  credentials accept no session policy, so a per-job condition cannot be
  expressed on the secret ARN today. The boundary that holds: a phase role reads
  only its own phase's secrets and prefixes, tasks are published and reviewed
  before they can run, and the Docker-socket escape is a platform-wide runner
  property shared with GCP, not an AWS regression. Two follow-ons are recorded
  below: inject phase secrets through the Batch execution role so the task role
  needs no `GetSecretValue`, and reject privileged, host-namespace and host-bind
  Compose services at admission for every lane.

## Not done and known limits

- Only `us-east-2` is provisioned; the Terraform supports more regions but none
  will be applied without an explicit ask.
- The untrusted-task host/metadata boundary is unchanged from the previous
  ledger: phase IAM is scoped per region and phase, not per job. Follow-on:
  deliver phase secrets through the Batch execution role and reject privileged,
  host-namespace and host-bind Compose services at admission (round three).
- One acceptance job with the free `nop` agent; no credentialed agent, no
  cancellation or restart acceptance on this account yet.
- The application remains disabled until the operator sets `GE_AWSBATCH` from
  `.ge-data/aws-estates/076463784618/configuration.json` with `enabled: true`.

## Review round four (CodeRabbit, 2026-09-09)

Policy **v6**: `PhaseSecrets` gains the same `aws:RequestedRegion` fence as
`CopyGraderSecrets`. The principal's session had expired when the round closed;
it was applied later the same night once they signed in again (plan: one in-place
update of `aws_iam_policy.worker`, verified with `get-policy-version`). Also fixed: the run-group read's
representative-job subquery is filtered to the requested groups; a partial
`--image-map` keeps the pins of omitted regions; the service-quotas client is
created on the event-loop thread; the web lane option carries readiness so an
unavailable lane cannot be picked. Deferred to ticket 229 with reasons in the PR:
marker rollback on a failed conditional create, a `(job_id, phase)` uniqueness
constraint on allocation slots, a deployment-wide running-job cap, S3 state
locking (`use_lockfile`, needs a backend re-init), and importing a pre-existing
EC2 Fleet service-linked role.

Round six (Codex): `AwsClients` builds its boto3 session lazily, so the API can
construct the runner without the worker profile; the single-task run setup blocks
Run while the selected lane is unavailable and shows the reason; a failed regional
inspection is logged at ERROR with its AWS code instead of vanishing into zero
capacity. Deferred to ticket 229: persisting `intent.errors` in the PostgreSQL
allocation row (crash window between commit and the S3 mirror write), and
classifying inspection failures as unknown rather than no capacity.

## Review round seven (Codex)

Five findings, all fixed with a red-then-green test. The worker now probes
`AwsBatchRunner.ensure_ready()` before `_aws_claimable_ids` and skips AWS
claims for the tick on failure, so a missing, revoked, or wrong-account
profile leaves jobs PENDING instead of claiming them RUNNING ahead of a
failed admission. `runtime_state()` now runs one more discovery pass and,
past the phase's startup budget, reports INACTIVE instead of UNKNOWN forever
for a `submission_intended` record whose `submit_job` call never reached AWS
(a worker death between the two). A staging retry that hits
`ResourceExistsException` now calls `PutSecretValue` with the freshly
resolved payload instead of merely describing the existing secret, so a
credential rotated between attempts is re-staged. The run-setup UI treats an
empty, pending, or errored lane-readiness query as blocked rather than ready:
Run stays disabled and the panel shows "Checking execution lane
readiness…" or the query's error until the registry actually answers. AWS
Batch submission now refuses a draft (unpublished/unreviewed) task with a 409
naming the reason, since a contributor-owned draft can still name a Compose
service that binds the host Docker socket and inspects the shared phase
role; this is the narrow safe default from the "private until published AND
reviewed" intuition, not the deferred per-job IAM scoping (needs a role
quota, ticket 229).

Round eight (Codex): worker policy **v7** grants `secretsmanager:PutSecretValue`,
which round seven's secret refresh needs (applied and verified the same hour:
plan `{"update": 1, "no-op": 8}`); the AWS lane requires `ReviewState.ACCEPTED`,
not merely a persisted task id, since an uploaded bundle is a DRAFT-state task
row. Deferred to ticket 229: mirrored image bytes in the disk reservation, a
bound on concurrent regional inspections, and starting the startup deadline
after input staging.

## Follow-on 229a

Eight confirmed PR 248 review findings, each fixed with a red-then-green test.

`_stop` (cancel, fail, and reconcile all route through it) discarded
`_retire_instance`'s result, so a worker that stopped after AWS aged the
instance and job records out never recorded a durable terminal state;
`runtime_state()` returned UNKNOWN forever. `_stop` now persists
`record.terminated` and, absent a real terminal AWS status, a `STOPPED`
sentinel added to `_TERMINAL`, and saves the handle itself so every caller's
next `runtime_state()` read sees it.

`_advance`'s grader admission treated an `unknown` allocation outcome
(deadline reached before the fleet request settled) the same as a definite
refusal, failing the job and letting a later retry double-spend the same
in-flight capacity. It now mirrors the agent path in `submit()`: an unknown,
`capacity_unavailable` outcome leaves the job nonterminal for reconciliation
to settle.

`reconcile()`'s per-job sweep (`known - active`) re-ran `_stop` and
`runtime_state` for every historical job on every tick forever. `AwsBatchHandle`
gained `reconcile_settled`; `_reconcile_job` sets it once cleanup proves the
job INACTIVE and skips settled jobs on every later sweep.

`granted_at` was only set once ECS reported the Batch job RUNNING, so
`sandbox_stage` (services/api, not touched here) showed `acquiring_capacity`
through the whole PENDING/RUNNABLE/STARTING window even though the fleet had
already granted a host. `submit()` and `_advance()` now set it the moment the
allocation resolves to `acquired` with an instance id.

The five-minute startup deadline was anchored to `record.created_at` (the
moment of fleet acquisition), so a large first-run bundle's `copy_bundle`
staging time came out of the same budget the submitted Batch job needed to
boot. `AwsPhaseRecord` gained `staged_at`, set when `submit()`/`_advance()`
finish staging; every startup-deadline computation in `status()` and
`runtime_state()` now anchors to `staged_at` when present.

`CapacityAcquirer`'s region tie-break defaulted to a hard-coded `"us-east-2"`
regardless of the estate's actual `home_region` setting. `admit()` now passes
`home_region=self.settings.home_region` through explicitly.

`ensure_ready()` never checked the runner image's baked `ge.manifest_schema`
label the way the GCP lane checks before launch. New
`ge_core.aws_batch.image_schema.check_manifest_schema` reads the label via
ECR's `batch_get_image` + `get_download_url_for_layer` (no bearer-token dance
needed: AWS hands back a presigned S3 URL for the config blob) and refuses a
genuinely mismatched image; a missing label or an unreadable registry response
is treated leniently, matching the GCP lane's pre-187 fallback. `ensure_ready()`
checks the home region's runner image once per runner instance.

`admit()` fanned out one `regional_capacity()` call per region per
resource-shape group with no bound, so many concurrent groups (heterogeneous
job specs in one tick) could fire an unbounded number of concurrent AWS API
calls. The existing per-`admit()` semaphore (sized from `api_concurrency`) now
also bounds the region inspection fan-out.

`_delete_secrets` (reported by ticket 229c while working the estate/infra
lane) appended a secret name to its `deleted` list unconditionally, even when
`delete_secret` raised `ResourceNotFoundException` because a prior sweep had
already removed it -- every reconcile tick re-reported already-deleted
secrets as fresh deletions. The append now happens only after a successful
`delete_secret` call.

Worker policy **v8** (applied 2026-09-09, plan `{"update": 1, "no-op": 8}`): a
`ReadRunnerImages` statement grants `ecr:BatchGetImage` and
`ecr:GetDownloadUrlForLayer` on the `ge-awsbatch` repository in the estate
regions, which `ensure_ready()`'s manifest-schema check needs; without it the
check logs a warning and proceeds. Simulation: both actions allowed for the worker.
## Follow-on 229c: estate infra hardening

Answers the four round-four/round-six deferrals about the estate CLI itself.

- **S3 state locking is enabled.** `backend_args()` in `scripts/aws_batch_estate.py`
  always passes `-backend-config=use_lockfile=true` (Terraform's native S3
  conditional-write lock, no DynamoDB table). Every `global` and per-region
  `init` call the CLI makes already carries `-reconfigure` unconditionally, on
  every invocation, not only when the backend changed — so an existing local
  checkout self-heals the next time it runs; no manual
  `terraform init -reconfigure` is needed. Locked in by
  `test_backend_args_enables_s3_state_locking` and
  `test_global_reconfigures_existing_backend_with_the_lockfile_flag`.

- **Recovery when `AWSServiceRoleForEC2Fleet` already exists.** The first
  `global` apply on an account that has ever used EC2 Fleet before fails with
  `InvalidInput: ... has been taken`. The estate CLI now recovers in place:
  on that specific failure, `bootstrap_global` runs
  `terraform import aws_iam_service_linked_role.ec2_fleet <arn>` through the
  same `terraform()` helper, while the local backend override from the first
  apply is still active (the same `TF_DATA_DIR`, before the caller's
  `finally` restores `backend.tf`), then re-plans, re-checks `plan_summary`,
  and applies the fresh plan — no separate manual step. A first version of
  this printed a standalone `terraform import ...` command for a human to
  run afterward, but by the time that printed, the `finally` block had
  already restored `backend.tf` and removed the local override, so running
  it against the S3 backend either refused ("backend configuration changed")
  or wrote to the wrong state — a Greptile PR 281 finding. Covered by
  `test_bootstrap_global_recovers_in_place_when_the_role_already_exists`. If
  the automatic import itself fails (permissions, wrong account, a transient
  AWS error), the CLI raises with that error's text and says to rerun
  `global` once it's resolved, since the retry is automatic — covered by
  `test_bootstrap_global_reports_the_import_error_when_recovery_fails`.

- **The global apply now streams its output.** The recovery detection above
  needs the apply's output to check for `AWSServiceRoleForEC2Fleet`, which
  used `terraform(..., capture=True)` — but `capture_output=True` buffers
  everything until the process exits, so a multi-minute apply showed nothing
  until it was already done or failed (a second Greptile PR 281 finding).
  `terraform_stream()` uses `Popen` with merged stdout/stderr, prints each
  line as it arrives, and raises `CalledProcessError` with the full
  accumulated text on a nonzero exit so the same detection logic still
  works. Both the first and the recovery-retry apply calls use it now.
  Covered by `test_terraform_stream_prints_each_line_as_it_arrives` and
  `test_terraform_stream_raises_with_the_full_output_on_failure`.

- **Reconciler re-lists already-deleted secrets every tick (cosmetic).**
  Root cause is in the runner, not the estate CLI: `AwsBatchRunner._delete_secrets`
  in `packages/ge-core/src/ge_core/adapters/aws_batch_runner.py` appends
  `name` to the returned `deleted` list unconditionally, even when
  `delete_secret` raised `ResourceNotFoundException` (already gone from a
  prior sweep). The append belongs inside the `try`, right after the
  `delete_secret` call succeeds, not after the `except` falls through. Left
  for lane 229a since it is runner-owned, not estate-CLI-owned.

- **Quota/support/foreign-region plan guard has full coverage.** The existing
  `FORBIDDEN_RESOURCE_PREFIXES` and region checks in `plan_summary` were
  untested; added `test_plan_summary_refuses_a_quota_request`,
  `test_plan_summary_refuses_a_support_case`,
  `test_plan_summary_refuses_a_foreign_region_resource`, and the
  happy-path `test_plan_summary_allows_an_in_region_resource`.

Verification: `terraform -chdir=infra/awsbatch/global validate`,
`terraform -chdir=infra/awsbatch/region validate`,
`terraform fmt -check -recursive infra/awsbatch`,
`uv run pytest packages/ge-core/tests/test_aws_batch_estate_script.py`,
`uv run ruff format --check .`, `uv run ruff check .` all pass. The `global
main.tf` policy heredoc had one pre-existing formatting nit (indentation of a
closing bracket in the `PhaseSecrets` statement); `terraform fmt` fixed it,
no resource attributes changed.
## Follow-on 229d

Four PR 248 round-eight and PR 249 findings, fixed with a red-then-green test each:

- A deployment-wide RUNNING cap: `GE_AWSBATCH__MAX_RUNNING_JOBS` (new
  `AwsBatchSettings` field, default 256) bounds RUNNING awsbatch jobs across
  every group, enforced in the worker's claim path before admission
  (`test_aws_running_jobs_are_capped_deployment_wide`). The per-group
  `max_group_slots` ceiling is unrelated and unchanged.
- The AWS slot ceiling in `routers/run_groups.py` is now evaluated right after
  `prepare_run_group`, before `resolve_run_group_sandboxes` and before the
  agent/model target-matrix expansion, so an oversized request is refused
  without doing either
  (`test_aws_ceiling_refuses_before_resolving_sandboxes_or_expanding_the_matrix`).
- `task_resources(..., image_bytes=...)` now receives the sum of
  `EnvironmentImage.size_bytes` for the task's declared images -- the local
  `docker image inspect` size recorded at ingest (`services/images.py`) -- so
  the AWS disk reservation covers large mirrored images instead of defaulting
  to 0 (`test_aws_disk_reservation_covers_recorded_image_bytes`).
- Web: `run-setup.tsx` folds `lanesUnknown` into `selectedLaneBlocked`, so a
  failed readiness refetch blocks Run even when a cached lane still reads
  ready. The lane registry row gained `accepts_drafts` (false for AWS Batch,
  which structurally refuses a `ReviewState.DRAFT` subject), threaded through
  the readiness payload, `openapi.json`, and the web client; the draft
  workbench filters lanes on that field instead of a hard-coded provider name.
## Follow-on 229b (journal schema hardening)

Four of the findings deferred above to ticket 229 (persisting `intent.errors`
in Postgres, the `(job_id, phase)` uniqueness constraint, S3 marker rollback,
and classifying a failed regional inspection) are resolved.

- **`intent.errors` on the Postgres row.** `AwsAllocation.errors` (a text
  array) is written by `PostgresAllocationJournal.create`/`.settle` and read
  back by `_intent`, so a crash between the Postgres commit and the S3 mirror
  write can no longer drop the AWS rejection code on recovery
  (`test_settle_persists_the_rejection_code_across_a_mirror_crash`).
- **`(job_id, phase)` uniqueness, as a partial index, not a plain constraint.**
  A raw `UNIQUE(job_id, phase)` rejects the AWS region-fallback retry, which
  deliberately keeps the superseded slot row for audit and reconciliation
  (`PostgresAllocationJournal.create`, `AwsBatchRunner.reconcile` walks every
  historical `AwsAllocation` via `intents()`). `AwsAllocationSlot.active`
  marks the current row for a job and phase; `ix_aws_allocation_slots_active_job_phase`
  is a `UNIQUE (job_id, phase) WHERE active` index, so the database now
  refuses a second live intent for one execution and phase
  (`test_a_second_active_slot_for_one_job_and_phase_is_refused_by_the_database`)
  while a legitimate fallback demotes the row it replaces instead of leaving
  two active rows behind
  (`test_a_fallback_marks_the_superseded_slot_row_inactive`). Migration
  `20260909_0100_aws_allocation_slot_active_index.py` backfills `active` with
  a newest-wins ranking over any fallback history already in the table before
  creating the index, and refuses with a clear message instead of failing
  mid-ALTER if a (job_id, phase) pair still has more than one active row
  afterward (`test_migration_resolves_existing_fallback_duplicates_before_the_new_index`).
  **Operator runbook if the migration refuses:** query
  `aws_allocation_slots` joined to `aws_allocations` for the named pairs,
  decide which allocation is current (state, `settled_at`, `created_at`), and
  manually `UPDATE aws_allocation_slots SET active = false` on the others
  before re-running the migration.
- **S3 marker rollback on a partial `create()`.** When one sibling slot's
  conditional marker write loses to an existing, non-fallback intent,
  `S3AllocationJournal.create` now rolls back only the markers *this call*
  wrote (restoring the prior marker bytes it replaced, or deleting a marker it
  created fresh) before raising, instead of leaving them pointed at the failed
  intent forever and permanently blocking `permits_fallback` for those slots
  (`test_failed_sibling_marker_does_not_poison_a_slot_this_call_won`).
- **Failed regional inspection classified, not zeroed.** `RegionalCapacity`
  gained an `error: str | None` field so a quota or EC2 discovery failure can
  be represented as a rejected/unknown outcome carrying the AWS error code,
  distinct from a confirmed empty region
  (`test_regional_capacity_carries_the_aws_code_for_a_failed_inspection`).
  Wiring the field into `AwsBatchRunner`'s regional-inspection call site and
  `CapacityAcquirer`'s candidate ranking is left to ticket 229a (the runner
  adapter), per the collision matrix; this only adds the model contract.

Not done and known limits (carried forward, still deferred to ticket 229): a
deployment-wide running-job cap, S3 state locking (`use_lockfile`), and
importing a pre-existing EC2 Fleet service-linked role.
