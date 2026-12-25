---
type: architecture
title: "Architecture: Capacity Model"
description: "How many VMs the platform can run at once, which limit binds first, and what a target such as 1,000 concurrent VMs requires and costs."
resource: "services/worker/src/ge_worker/settings.py"
tags:
  - architecture
  - capacity
  - scaling
  - gcp
  - temporal
timestamp: "2026-10-30T23:40:00+00:00"
status: draft
sources:
  - resource: "services/worker/src/ge_worker/settings.py"
  - resource: "services/worker/src/ge_worker/main.py"
  - resource: "services/worker/src/ge_worker/control_lease.py"
  - resource: "services/worker/src/ge_worker/billing_job.py"
  - resource: "services/worker/src/ge_worker/workflows/payloads.py"
  - resource: "packages/ge-core/src/ge_core/gcp_batch/placement.py"
  - resource: "packages/ge-core/src/ge_core/gcp_batch/machine_types.py"
  - resource: "packages/ge-core/src/ge_core/gcp_batch/quota_fit.py"
  - resource: "okf/architectures/gcp-control-plane.md"
  - resource: "okf/architectures/temporal-orchestration.md"
covers:
  - "services/worker/src/ge_worker/settings.py"
---

# Architecture: Capacity Model

This note says how many VMs the platform can run at once, what stops it, and what a larger
target costs. Numbers are from 2026-10-30. Each is marked **measured** (production data or a
local run), **quota** (read from Google) or **estimate** (derived, never run).

## Short answer

- **Today: at most 62 VMs** (quota), and the most ever run at once is **41** (measured). The
  project-wide CPU quota is 256 vCPU, three control-plane VMs hold 6, and a trial VM has 4. Between
  8 and 9 AM Eastern on 2026-10-22 Google counted 253 of 256 vCPU in use with 41 VMs running.
- **100 VMs:** one quota request, and the reservation holds below need watching.
- **About 370 VMs** (estimate): the quota, a higher VM setting after the connection pool change
  below, and the current single worker process.
- **1,000 VMs:** all of the above, about three job worker processes on their own machines, and a
  load test that sizes Temporal and Cloud SQL. That is 24 times the largest run, so everything
  past 41 VMs is extrapolated.
- **Cost:** about 8 cents of compute a job, whatever the concurrency. 1,000 VMs busy for an hour
  is about $220 and finishes about 2,800 jobs. Model usage is on customers' own credentials.

## Formula

A job uses an agent VM and then a grader VM, one at a time. VM time, not the job's wall time, sets
how fast jobs turn over for a given fleet. In steady state:

```
job rate   λ = C / A
ceiling    C_max = min( (Q - B) / v,  R,  M,  W × S × A / s,  T × A / e )
```

| Term | Meaning | Value | Evidence |
|---|---|---:|---|
| C | Concurrent VMs | target | |
| A | VM time per admitted job in seconds, from capacity acquired to phase end, both phases | 1,278 s (21.3 min) | Measured: 2,276 Batch jobs, 14 days, from `job_provider_phases` |
| v | vCPU per VM | 4 | Measured: 4.04 weighted by VM hours |
| Q | Project-wide CPU quota | 256 | Quota: `CPUS-ALL-REGIONS-per-project` |
| B | vCPU the control plane holds | 6 | Quota usage: three `e2-standard-2` VMs |
| R | VMs the regional quotas allow | 2,665 | Quota, below |
| M | `max_concurrent_vms` | 100 | Setting |
| W | Worker processes serving job queues | 1 | Deployment |
| S | Steps a second one worker sustains | 20 | Measured once: where the worker fell behind on 2026-10-29 |
| s | Workflow and activity steps per job | 41 | Measured: 10 closed `JobWorkflow` histories |
| T | Events a second Temporal sustains | unknown | Not measured |
| e | Temporal events per job | 134 | Measured: same 10 histories |

A job's wall time averages 37.4 minutes, so it holds a VM for 57% of that. The rest is admission,
placement, the hand-over between phases and retry gaps, and 146 of the 2,276 jobs never reached a
phase. The agent phase averages 19.2 minutes running and the grader 4.8, at 1.65 phases per job.

## Limits, in the order they bind

| Limit | Today | Ceiling in VMs | To reach 1,000 |
|---|---|---:|---|
| Project CPU quota | 256 vCPU, 6 of them control plane | 62 | Google raises it to at least 4,006 plus any added control-plane vCPU; 5,000 leaves room |
| `max_concurrent_vms` | 100 | 100 | Raise it after the pool change below |
| Worker process | One, sharing an `e2-standard-2` with the API and web | 623 at saturation, about 370 at 60% load (estimate) | About three job worker processes on their own machine |
| Regional quotas | Nine US regions | 2,665 | Nothing |
| Temporal | One `e2-standard-2` | Unknown | Size from a load test |
| Cloud SQL | `db-custom-2-13312`, 400 connections | Unknown | Size from a load test |
| Google stock | Spread across nine regions | Unknown | Quota reserves no machines, so stock-outs need a load test or reservations |

On 2026-10-22 the quota filled before the VMs did. Google counted 253 vCPU for about an hour while
`job_provider_phases` shows at most 41 VMs running (164 vCPU), and the control plane holds 6. The
other 83 vCPU are most likely reservation holds for phases that had not started (inferred): 23 of
the 42 phases created in the first hour never ran, and the bill carries 2,712 Reserved N2 core-hours
under `reservation-hold` in 14 days. If that holds, a burst reaches the quota well below 62 VMs.

Cloud SQL CPU reached 100% and memory 99% in the week to 2026-10-30, and the Temporal VM ran past
its CPU allocation. Those peaks predate PR 1311, which took board rebuilds out of job commits, so
they do not size normal load.

Three stalls sit outside the formula, because they stop the queue instead of capping it.

- **Accounting on the worker, fixed.** On 2026-10-30 the bill import and usage pass ran on the
  worker that admits jobs, and no job started from 8:07 to 8:29 PM Eastern. Both now run as the
  `ge-billing` Cloud Run job, so a pass costs that job's time and no worker steps.
- **Retry waiting on the registry, fixed.** On 2026-10-30 each replacement waited in the request
  for its own registry check through `beast`: about 3 s, or 25 s on a timeout. Checks took 148 s of
  one 166 s Retry. Two overlapping Retries took 356 s and 494 s, with 496 s of checks and 226 s of
  database time between them, and Cloudflare answers 524 at about 100 s. Replacements now wait for
  the worker's one probe at claim.
- **Rescoring inside a commit, fixed.** A transaction that touched F task families rescored all F
  before it committed, on the API's one event loop, and other API requests stalled with it. A
  change across families now commits first, and the `score-worker` container drains it.
- **Ingest beside the workflows, fix not yet measured.** On 2026-10-31 the worker held 100% of one core with 7 jobs
  running, while three `nestjs__nest-6232-fork` jobs finished (an 82,156-entry tree each), and
  workflow tasks logged "exceeded 5 seconds". The VM itself averaged 26% of both cores over 72 hours,
  so the limit was one process, not the machine. Finishing now runs in the `finish-worker` container.
  Whether that clears the stall is unverified until a large tree finishes in production; the target
  is under 50% of a core on the worker, with no `didn't yield` errors.

`R` adds, per region, the lowest of `N2_CPUS / 4`, free `SSD_TOTAL_GB / 50` and `INSTANCES`, for
`n2-standard-4` on a 50 GB `pd-balanced` boot disk: us-east1 35 (2,000 GB of SSD quota, 210 in use),
us-east4 750, us-central1 750, us-south1 240, us-east5 240, us-west1 375, us-west2 125, us-west3
125, us-west4 375. The general `CPUS` row does not bind N2 machines. With
`GE_GCPBATCH__EXTERNAL_IP` set (the deployment, since 2026-11-10) each VM also takes one address from
the region's `IN_USE_ADDRESSES` row, 575 in every batch region on 2026-11-10, so no region places
more than 575 VMs at once: us-east4 and us-central1 drop from 750 to 575, which takes `R` from 3,015 to 2,665.
G2 and A2 draw no project `CPUS` row (`QUOTA_METRIC_BY_FAMILY["g2"]` and `["a2"]` are None), so they sit outside that 4-vCPU ceiling. An A100 (40GB) VM is `a2-highgpu-Ng`, 12 vCPUs and 85 GiB per GPU, and binds `NVIDIA_A100_GPUS`; on 2026-11-25 `us-central1` grants 16 on-demand and 64 preemptible. An A100-80GB VM is `a2-ultragpu-Ng`, 12 vCPUs and 170 GiB per GPU, and binds `NVIDIA_A100_80GB_GPUS`. On 2026-11-25 at about 18:10 UTC, A100-80GB is granted 4 on-demand and 4 preemptible in `us-central1` and `us-east4`. Raises to 8 are pending. `us-east5` is granted 0. `declared_fallback` returns the first shape a configured region sells, including a later shape on that candidate, and raises only when none sell. A malformed GPU shape in that zone check is `PlacementConfigError`. An A2 type outside `gpus._NAMED_SIZES` (such as `a2-ultragpu-3g`) is not a shape; `a2-megagpu-16g` is in it, gives 96 vCPUs (6 per GPU, not 12) and 1360 GiB, and counts 16 GPUs on `NVIDIA_A100_GPUS` and `GPUS_ALL_REGIONS`.

Every quota row above belongs to one Google Cloud project, `general-envs-poc-20260824`. It holds every VM, bucket and quota grant, and the root `.env` names it in `GE_GCPBATCH__PROJECT`, `GE_STORAGE__PROJECT` and `GE_WORKER_PLUGIN_RUN_PROJECT`. No other project exists, and none is created. The project has no parent organization. Its only user with `roles/owner` is the project owner's user account, which files every quota request (checked 2026-11-26 with `gcloud projects get-ancestors-iam-policy general-envs-poc-20260824`). `gcloud` on the owner's Mac is also signed in to a second Google account with no role in the project, so a command run there passes `--account` with the owner's account when `gcloud auth list` shows the other one active.

## Load at 1,000 VMs

| Measure | Load at 1,000 | Against |
|---|---:|---|
| Job starts and ends | 0.78 a second, 47 a minute, about 67,600 a day | |
| Worker steps | 32 a second | 20 a second on one process |
| Temporal events | 105 a second | Unknown |
| `score:` lock | 0.78 job ends a second | About 8.5 a second per task family (measured, local) |
| Launches | 47 a minute | 100 a minute on the timer: production sets `GE_WORKER_MAX_LAUNCHES_PER_TICK=50` (code default 4) and `pass_seconds` is 30, so about 10 minutes from empty to 1,000 VMs |
| Batch create calls | 77 a minute, 1.65 per job | 6,000 a minute per region (quota) |
| Stored display chunks | About 55 GB a day | 91,000 trials at 600 kB each; `trial_display_chunks` is 4.3 GB of today's 5.7 GB |

The lock keeps up at a steady rate. In a burst every job of one family queues on it, so
cancelling 1,000 jobs of one family takes about two minutes and holds a connection per waiter,
up to the activity cap.

## Work to reach 1,000

1. Ask Google for `CPUS_ALL_REGIONS` of at least 5,000, and raise us-east1's `SSD_TOTAL_GB` to
   match the other regions.
2. Separate the connection pool from `max_concurrent_vms`. `database_settings` allows an overflow
   of two connections per VM, so a setting of 1,000 gives a pool of 2,010 against Cloud SQL's 400.
   Connection use would then rest on the activity cap, which is per process. An activity holds one
   connection on a job end (measured) and can hold two on a poll, so three job workers at 100 each,
   plus about 80 backends in use today, come to 380 of 400 on job ends and up to 680 at worst. The
   load test sizes `max_connections` and the per-process cap along with the tier.
3. Read the global quota from the Cloud Quotas API. `project_quotas` calls the Compute API, whose
   response for this project has no `CPUS_ALL_REGIONS` row, so placement cannot see this limit.
4. Run job queues in about three processes of their own, which holds each near 60% load.
   `control_lease.py` keeps `control` to one process per deployment; the `serves` setting lets
   other queues run elsewhere, which production has not tried.
5. Keep display chunks out of Cloud SQL or expire them. Its disk grows on its own and never shrinks.
6. Load test at 200, 500 and 1,000 VMs, reading Temporal and Cloud SQL CPU, to fill in `T` and the
   database's ceiling.

## Sizing for any target

The measured parts grow in a straight line with a target of N VMs:

| N | CPU quota, `4N + 6` | Job worker processes, `N / 374` | Connections, `100 × processes + 80` | Jobs an hour, `2.8N` | Compute an hour, `$0.22N` |
|---:|---:|---:|---:|---:|---:|
| 100 | 406 | 1 | 180 | 282 | $22 |
| 500 | 2,006 | 2 | 280 | 1,408 | $110 |
| 1,000 | 4,006 | 3 | 380 | 2,817 | $220 |
| 5,000 | 20,006 | 14 | 1,480 | 14,085 | $1,100 |

The connections column counts one per activity, as measured on job ends; a poll can hold two, so
the worst case doubles the activity share. Connections pass Cloud SQL's 400 at four processes, about
1,100 VMs, or at two in the worst case, and regional quotas bind at 2,665 VMs. Temporal, Cloud SQL's tier and Google's stock are not in this table: none has been
measured, and each moves in steps rather than a line. The load test finds those steps.

The column also leaves out the refinement service, whose database is on the same Cloud SQL server
([ADR-0086](../adrs/adr-0086-refinement-service.md)). A request to it holds at most 3 connections
(counted on a local Postgres, 2026-12-24). Once its deploy holds it to 4 instances of 8 requests,
that makes at most 96, and 192 while a release changes over. Each running refinement job adds 1 at
rest and a few more while it works (estimate: no real job was watched).

## Job activity cap

`GE_WORKER_MAX_CONCURRENT_ACTIVITIES` is 100 in production (secret version 21, 2026-10-30), where
the code default is 1,000. It binds the job queues only; `control` runs on Temporal's default of
100 slots. Evidence, measured on local Postgres with the worker's pool of 10 plus 200 overflow:

| Cap | 258 cancels | 258 finishes | Peak connections | Waiting on a lock | Errors |
|---:|---:|---:|---:|---:|---:|
| 30 | 29.1 s | 36.5 s | 31 | 29 | 0 |
| 100 | 30.1 s | 38.6 s | 101 | 99 | 0 |
| None | 32.2 s | 37.9 s | 210 | 208 | 0 |

The time stays flat because jobs of one family take the `score:{org}/{name}` lock one at a time,
so more slots add only waiting connections. With no cap the burst fills the pool that the
dispatcher and every job step share, which is how they failed on 2026-10-30. A cap of 100 matches
the 100 VMs the pool was sized for. Raising it further needs that lock to stop holding a
connection while it waits. Cloud SQL latency will differ from these local runs.

## Cost

- **Compute:** billed run compute was $296.51 for 4,521 jobs from 2026-08-31 to 2026-10-29, about
  7 cents a job. The last 14 days came to $161.90 before credits for 741 VM-hours, or $0.22 a
  VM-hour. That sits above the $0.1942 list price in
  Google's published n2 price because most VMs run in Virginia, which
  bills $0.2187. The costliest day was $29.14, and the costliest run group $18.40 for 240 jobs.
- **What concurrency changes:** how fast work finishes, not what it costs. VMs exist only during
  a run, so 2,800 jobs cost about $220 at 1,000 VMs in one hour or at 25 VMs in 40 hours.
- **Cheaper machines:** at list price Spot saves 40%, `e2-standard-4` saves 31%, and both save 59%.
  Batch reruns a preempted Spot phase up to twice, then the phase fails; an agent phase that
  reruns spends its tokens again. The deployment runs Spot by default since 2026-11-10
  (`GE_GCPBATCH__PROVISIONING_MODEL=SPOT` in the main VM's environment); the November
  figures above are from the on-demand fleet, and so is `R` above: Spot placement reads
  `PREEMPTIBLE_CPUS` (5,000 in us-east1 and us-east4 on 2026-11-10) in place of `N2_CPUS`.
- **Always on:** networking, Cloud SQL, Artifact Registry, Cloud Storage and the control-plane VMs
  came to $318 over the last 14 days, about $23 a day before credits, with or without runs.
- **Model usage:** 2,690 of the 2,731 trials in the last 14 days (98.5%) ran on customers' own
  credentials, so the bill and the rate limits are theirs. At list price that usage came to
  $4,440 over 728 VM-hours, about $6 a VM-hour, or $6,100 an hour at 1,000 VMs if the platform
  ever paid it.
- **Rate limits:** the median trial on the four main providers uses 178,000 to 622,000 tokens a
  minute, cached input included. One customer account reaches its own limit long before the platform does.

## Refreshing the numbers

- `A` comes from `job_provider_phases`: `capacity_acquired_at` to `ended_at`, summed per job and
  divided by every admitted job. Trials per job and the credential mix come from `trials`.
- `s` and `e` come from `temporal workflow show` on closed `JobWorkflow` runs. Since 2026-11-14 a job's
  workflow continues as new after each wait, so sum every run of the chain: each run's first event names the
  run before it (`continuedExecutionRunId`). The 41 and 134 above were measured before that change,
  and before `job_release_gateway` (2026-11-18), which adds one step and, when it succeeds first time,
  three events to each job; neither figure is remeasured.
- `Q` comes from the Cloud Quotas API; `B` and peak use come from the Monitoring metric
  `serviceruntime.googleapis.com/quota/allocation/usage`.
- `R` comes from `gcloud compute regions describe` for each region in `infra/gcpbatch/poc.auto.tfvars`.
