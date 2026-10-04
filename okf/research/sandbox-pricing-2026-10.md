---
type: research
title: "Research: Sandbox and Cloud Compute Prices (October 2026)"
description: "List prices on 2026-10-04 for Google and AWS virtual machines and for the hosted sandbox providers Harbor supports, normalized to one trial, with the platform's own cost per run estimated from its run records."
tags:
  - research
  - pricing
  - sandbox
  - compute
  - gcp
  - aws
timestamp: "2026-10-04T17:55:00Z"
status: draft
sources: []
verified:
  by: "claude-opus-5-5"
  at: "2026-10-04T18:59:00Z"
  method: "An Opus 5.5 research session fetched each provider's pricing page or pricing feed on 2026-10-04 and quoted the price lines; its full report with every quote is in the owner's notes under scratch/2026-10-04-vision-market/04-sandbox-pricing.md. Google prices came from the Cloud Billing Catalog API and AWS prices from the feeds behind the EC2 pricing pages. The writer re-read these on the live pages the same day: E2B's per-second vCPU and memory rates, Daytona's hourly rates, Hugging Face's Jobs price table and per-minute billing, Google Cloud Batch's 'no additional cost' statement and Prime Intellect's sandbox rates. The other rows were not re-read by the writer. Run durations were computed by the writer from all 3,371 run records returned by the development deployment's runs API. The machine type was read from GE_GCPBATCH__MACHINE_TYPE in the root .env and the boot disk default from packages/ge-core/src/ge_core/config.py; an earlier revision wrongly used the Terraform defaults (e2-standard-4, 100 GiB). The Hugging Face section was read on huggingface.co/docs (jobs-pricing, the sandbox guide and concept pages, jobs-configuration), on Harbor's pre-integrated-sandboxes page and in the installed harbor 0.22.0 hf_sandbox.py. GPU prices were read by the writer on 2026-10-04: Google's from the Cloud Billing Catalog API (us-central1 SKUs for N1, G2, A2 and A3 cores and memory and T4, L4, A100 and H100 GPUs; the a2-highgpu-1g and a3-highgpu-1g shapes were read with gcloud compute machine-types describe), Hugging Face's from its Jobs pricing table, Modal's from modal.com/pricing; the GPU refusal was read in harbor/environments/base.py (_validate_gpu_support). That a run's recorded time includes grading was checked in services/worker/src/ge_worker/store.py, where ack() stamps finished_at when the job is marked succeeded, and against the run records' best_reward field; started_at is set when a worker claims the job (store.py, `candidate.started_at = candidate.started_at or now`) and is kept across retries, so the recorded span is wall-clock time and not machine lifetime. The body was reworded for a general reader on 2026-10-04; the identifiers behind it are: GE_GCPBATCH__MACHINE_TYPE=n2-standard-4 and the c2d-standard-4 fallback in the root .env, the e2-standard-4 code default and the 50 GiB boot_disk_gb default in ge_core/config.py, provisioning_model STANDARD sent per job in ge_core/gcp_batch/client.py, the T4 and L4 registry in ge_core/gcp_batch/gpus.py, the empty billing_export BigQuery dataset, and in hf_sandbox.py the required docker_image, the empty capabilities, the cpu-basic default flavor and the 600-second idle timeout. The list-price cost per run is list price multiplied by recorded duration. The cloud spend of about $300 was stated by the owner on 2026-10-04 and was not read from a billing export. Revision of 2026-10-04 18:59Z: the saved run records were re-read and carry no machine type, and the per-job machine_type field was read in services/api/src/ge_api/schemas.py, so the body now says the figures price every run on the default machine; no price was re-fetched in this revision."
  status: pass
stale_after: "2027-01-04T00:00:00Z"
related:
  - "okf/strategy/vision-plan.md"
  - "okf/research/sandbox-providers-and-byok.md"
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/research/market-landscape-2026-10.md"
depends_on: []
implements: []
supersedes: []
---

# Research: Sandbox and Cloud Compute Prices (October 2026)

This note supports the compute section of the [vision and plan](../strategy/vision-plan.md). All prices are US-region list prices in US dollars, fetched on 2026-10-04.

## Findings

1. **Hosted sandboxes cost more than plain cloud machines.** Of the 18 hosted Linux sandbox products priced in this note, 17 list above a Google e2 machine for the same reserved CPU and memory.
2. **The gap is 2 to 7 times on demand.** Sandboxes that bill for reserved resources run from 2.09 times (Prime Intellect) to 6.86 times (Islo) the Google e2 on-demand price, and 3.5 to 11.4 times the Spot price. E2B, Daytona and Runta publish identical rates at 3.44 times.
3. **One exception.** Hugging Face sandboxes bill as Jobs, and its smallest flavor (2 vCPU, 16 GB) lists at $0.01 an hour, below any machine here. The feature is marked experimental, and Harbor's adapter for it runs single-container tasks from a prebuilt public image only.
4. **A run on the platform costs cents.** List price for the machine time of a median run is about $0.06 on the machine the deployment uses. Counting failed and cancelled runs, it comes to about $0.09 per successful run.
5. **Google Cloud Batch adds no fee.** Its pricing page says "There is no additional cost for using Batch."

## What a run costs the platform

From the development deployment's run records on 2026-10-04:

- 3,371 runs recorded: 2,335 succeeded with a model, 16 succeeded without one (such as oracle and no-op checks), 543 were cancelled and 477 failed.
- The 2,335 successful runs with a model took a median of 16.8 minutes from start to finish, 20.6 minutes at the 75th percentile and 27.0 minutes at the 90th. 101 of them (4.3%) took 45 minutes or more. Failed and cancelled runs are not in these figures.
- Counted from submission, their median is 33.4 minutes and 947 of them (41%) took 45 minutes or more. The difference is time waiting to start: 4.0 minutes at the median and 127 minutes at the 90th percentile.
- The sample is mostly short tasks: 1,394 of the 2,335 runs come from the two apex-agents benchmarks. 26 runs took two hours or more, and the longest took 19.9 hours. The owner says the long-running tasks in the library have not been run yet.

The deployment runs each trial on a Google machine with 4 vCPU and 16 GiB of memory (`n2-standard-4`) and a 50 GiB disk, at standard prices, not Spot. A trial uses one machine for the agent and then a second one for grading. The recorded run time covers both: a run is marked finished only after grading returns its reward, and 2,306 of the 2,335 successful runs carry one. The machines run one after the other, so the record never counts two at once.

| Run length | n2-standard-4, on demand | n2-standard-4, Spot | 50 GiB disk at the balanced price | Total on demand |
|---|---|---|---|---|
| 16.8 minutes (median) | $0.054 | $0.033 | $0.002 | about $0.06 |
| 27.0 minutes (90th percentile) | $0.087 | $0.052 | $0.003 | about $0.09 |
| 20 hours | $3.88 | $2.33 | $0.14 | about $4.02 |

These figures are list price multiplied by recorded wall-clock time, from the moment a worker claims a run to the moment it is marked finished. That span also holds the wait for each machine to start, the handover between the two phases and any retry gap, so it overstates billed machine time. The figures also assume every run used a cloud machine, and some used local Docker. The figures also price every run on the default machine. The run listing read for this note does not carry the machine each run used, and a run that asked for a larger machine or a GPU cost more than its row here. So the figures run high on time and low for any such run: they are estimates, not bounds.

Summed over all recorded run time, list price comes to about $150 for the successful runs (746 machine-hours) and about $215 for every run, failed and cancelled included (1,070 machine-hours), disk included in both. That is about $0.09 per successful run. The owner reports a whole cloud bill of about $300 and says Cloud SQL and Cloud Storage are a large part of it. The project's billing export holds no data yet, so the bill could not be broken down by service. The sandbox comparisons below are list price against list price, so a sandbox bill would carry the same failed runs.

## Cloud baselines

| Machine | vCPU and memory | On demand, per hour | Spot, per hour |
|---|---|---|---|
| Google e2-standard-2 | 2 and 8 GiB | $0.0670 | $0.0402 |
| Google e2-standard-4 | 4 and 16 GiB | $0.1340 | $0.0804 |
| Google n2-standard-4 | 4 and 16 GiB | $0.1942 | $0.1165 |
| AWS m7i.large | 2 and 8 GiB | $0.1008 | $0.0425 |
| AWS m7i.xlarge | 4 and 16 GiB | $0.2016 | $0.0820 |

Google prices are for `us-central1`. AWS prices are for `us-east-1`, Linux; the Spot figure is the single regional price in AWS's Spot feed as fetched at 16:32 UTC on 2026-10-04, and the feed does not show the spread across availability zones.

Google bills a one-minute minimum and then per second. AWS bills per second with a 60-second minimum. Spot prices move, and a preempted trial is run and paid for again.

## One trial, normalized

The trial is 2 vCPU and 8 GiB of memory held for 30 minutes. Disk, plan fees and free credits are left out.

| Option | Cost | Times Google e2 on demand | Times Google e2 Spot |
|---|---|---|---|
| Hugging Face sandbox (experimental) | $0.005 | 0.15 | 0.25 |
| Google e2 Spot | $0.020 | 0.60 | 1.00 |
| AWS m7i Spot | $0.021 | 0.63 | 1.06 |
| Google e2 on demand | $0.034 | 1.00 | 1.67 |
| AWS m7i on demand | $0.050 | 1.50 | 2.51 |
| Prime Intellect | $0.070 | 2.09 | 3.48 |
| Novita | $0.081 | 2.43 | 4.05 |
| Hyperbrowser | $0.105 | 3.13 | 5.22 |
| E2B, Daytona, Runta | $0.115 | 3.44 | 5.73 |
| LangSmith | $0.131 | 3.92 | 6.54 |
| Cua | $0.134 | 4.00 | 6.66 |
| Beam | $0.160 | 4.77 | 7.94 |
| Blaxel | $0.166 | 4.94 | 8.24 |
| Modal Sandboxes | $0.167 | 4.98 | 8.31 |
| Runloop | $0.209 | 6.23 | 10.38 |
| Islo | $0.230 | 6.86 | 11.44 |

Vercel, Tensorlake, Mosaic and smol bill CPU only while it executes. For a trial that mostly waits on model calls they fall to about 1.5 to 2.5 times the e2 on-demand price. CoreWeave Sandbox publishes no rate. use.computer rents macOS machines by the day and is not comparable.

## The platform's median run on each option

The same 4 vCPU and 16 GiB held for 16.8 minutes:

| Option | Cost |
|---|---|
| Google e2 Spot | $0.023 |
| Google e2 on demand | $0.038 |
| Google n2 on demand (the deployment's machine) | $0.054 |
| AWS m7i.xlarge on demand | $0.056 |
| Prime Intellect | $0.078 |
| Daytona, Runta | $0.129 |
| Modal Sandboxes | $0.187 |
| Runloop | $0.234 |

A 20-hour run on the same shape costs $2.68 on Google e2 on demand, $3.88 on n2, $9.22 at Daytona's and Runta's rates, $13.34 on Modal and $16.69 on Runloop.

Against the n2 machine the deployment runs, the reserved-resource sandboxes list at 1.4 times (Prime Intellect) to 4.7 times (Islo), with E2B, Daytona and Runta at 2.4 times.

E2B publishes the same rate as Daytona and Runta. It lists 8 GiB as its largest memory size without contacting support, so it is left out of this table.

## Hugging Face sandboxes

A Hugging Face sandbox is billed per minute at the price of the machine size chosen. The smallest (2 vCPU, 16 GB) lists at $0.01 an hour and the next (8 vCPU, 32 GB) at $0.03. The platform's median run would cost under $0.01 on either, and a 20-hour run $0.20 to $0.60.

The limits, read in Hugging Face's docs and in Harbor's adapter (version 0.22.0) on 2026-10-04:

- Hugging Face marks sandboxes experimental: "The API, defaults, and behavior may change without notice."
- A task must name a prebuilt image in a public registry. The adapter does not build a task's image.
- Harbor lists no support there for Docker Compose, for cutting off internet access or for limiting a task to named hosts.
- A task cannot start containers inside the sandbox.
- A sandbox runs for at most 24 hours, and an idle one shuts down after 10 minutes by default.
- The smallest machine size is the default, and any size can be chosen.

Why the price is below a cloud machine's was not established.

## GPU machines

Prices per hour, on demand, read on 2026-10-04. Google's figures add the GPU to the machine it attaches to, in US regions. A Hugging Face flavor includes its machine. Modal lists the GPU alone and bills CPU and memory on top.

| GPU | Google, machine and GPU | Google Spot | Hugging Face Jobs | Modal, GPU alone |
|---|---|---|---|---|
| T4 with 4 vCPU and 15 GiB | $0.54 (`n1-standard-4`) | $0.31 | $0.40 | $0.59 |
| L4 with 8 vCPU and about 30 GiB | $0.85 (`g2-standard-8`) | $0.51 | $0.80 | $0.80 |
| A10 or A10G | not priced here | not priced here | $1.00 small, $1.50 large | $1.10 |
| A100 | $3.67 (`a2-highgpu-1g`, 12 vCPU, 85 GiB) | $2.20 | $2.50 (80 GB, 12 vCPU, 142 GB) | $2.10 (40 GB), $2.50 (80 GB) |
| H100 or H200 | $10.98 for an H100 (`a3-highgpu-1g`, 26 vCPU, 234 GiB) | $6.57 | $5.00 (H200, 23 vCPU, 256 GB) | $3.95 (H100), $4.54 (H200) |

A 20-hour L4 run lists at $17.07 on Google and $16.00 on Hugging Face. A 20-hour T4 run lists at $10.80 and $8.00.

- The platform's Google machines run T4 and L4 GPUs today.
- Harbor lists GPU support for daytona, modal, gke, beam, opensandbox and prime.
- Hugging Face is not on that list, and Harbor refuses a GPU task on a sandbox that is not. Hugging Face itself offers GPU sandboxes, so running GPU tasks there needs a change to Harbor's adapter.
- The 24-hour limit on a Hugging Face sandbox applies to GPU runs too.

## When a sandbox is cheaper

- **Very short runs.** A sandbox starts in seconds and bills per second. A fresh machine bills from boot. At E2B's price a sandbox wins only for runs shorter than about 25 to 74 seconds, depending on boot time. No first-party boot-time figure was found, so those bounds rest on assumed boot times of 60 to 180 seconds.
- **Idle capacity.** A machine kept warm bills while empty. A sandbox at 3.44 times the price breaks even when the machine is busy less than 29% of the time. A Batch job that starts one machine per trial and deletes it has no idle time.
- **Waiting.** Providers that bill active CPU charge little while the agent waits on a model.

## Targets that run on the user's own infrastructure

`ec2`, `gke`, `ack`, `openshift`, `skypilot` and self-hosted `opensandbox` and `smol` run on capacity the user already pays a cloud for, at that cloud's prices. GKE adds $0.10 per cluster per hour.

## Not established

- The owner's bill by service. The $300 figure is the owner's, and the billing export is empty.
- Machine boot and image-pull time. The owner says every image is stored on Google, so pulls stay inside one cloud; the time itself was not measured.
- Prices for CoreWeave Sandbox, and cluster fees on Alibaba, OpenShift and SkyPilot. A second attempt on 2026-10-04 found no rate on CoreWeave's pricing page and could not read the Alibaba and Red Hat pages.
- Spot interruption rates, network egress, and negotiated discounts. The owner has decided to stay on standard machines.
- How many library tasks fit the Hugging Face limits: single container, prebuilt public image, no internet cut-off.

## Sources

- Google: [Cloud Billing Catalog API](https://cloudbilling.googleapis.com/v1/services/6F81-5844-456A/skus?currencyCode=USD), [VM pricing](https://cloud.google.com/compute/vm-instance-pricing), [Batch pricing](https://cloud.google.com/batch/pricing), [GKE pricing](https://cloud.google.com/kubernetes-engine/pricing)
- AWS: [EC2 on-demand pricing](https://aws.amazon.com/ec2/pricing/on-demand/), [Spot price feed](https://website.spot.ec2.aws.a2z.com/spot.json)
- Harbor: [supported sandboxes](https://docs.harborframework.com/sandboxes/pre-integrated-sandboxes.md)
- Providers: [Beam](https://www.beam.cloud/pricing), [Blaxel](https://blaxel.ai/pricing), [Cua](https://cua.ai/), [Daytona](https://www.daytona.io/pricing), [E2B](https://e2b.dev/pricing), [Hugging Face Jobs](https://huggingface.co/docs/hub/jobs-pricing.md), [Hyperbrowser](https://www.hyperbrowser.ai/pricing), [Islo](https://islo.dev/pricing/), [LangSmith](https://www.langchain.com/pricing), [Modal](https://modal.com/pricing), [Mosaic](https://sandbox.mosaicos.com/pricing/), [Novita](https://novita.ai/docs/guides/sandbox-pricing.md), [Prime Intellect](https://docs.primeintellect.ai/sandboxes/overview.md), [Runloop](https://runloop.ai/pricing), [Runta](https://runta.com/pricing/), [smol machines](https://smolmachines.com/pricing), [Tensorlake](https://www.tensorlake.ai/pricing), [Vercel Sandbox](https://vercel.com/docs/sandbox/pricing)
