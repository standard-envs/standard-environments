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
  at: "2026-10-04T17:55:00Z"
  method: "An Opus 5.5 research session fetched each provider's pricing page or pricing feed on 2026-10-04 and quoted the price lines; its full report with every quote is in the owner's notes under scratch/2026-10-04-vision-market/04-sandbox-pricing.md. Google prices came from the Cloud Billing Catalog API and AWS prices from the feeds behind the EC2 pricing pages. The writer re-read these on the live pages the same day: E2B's per-second vCPU and memory rates, Daytona's hourly rates, Hugging Face's Jobs price table and per-minute billing, Google Cloud Batch's 'no additional cost' statement and Prime Intellect's sandbox rates. The other rows were not re-read by the writer. Run durations were computed by the writer from all 3,371 run records returned by the development deployment's runs API; the machine type and boot disk size were read in infra/gcpbatch/variables.tf. The list-price cost per run is list price multiplied by recorded duration. The cloud spend of about $300 was stated by the owner on 2026-10-04 and was not read from a billing export."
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

1. **Hosted sandboxes cost more than plain cloud machines.** Of 19 hosted Linux sandbox products with public prices, 18 list above a Google e2 machine for the same reserved CPU and memory.
2. **The gap is 2 to 7 times on demand.** Sandboxes that bill for reserved resources run from 2.09 times (Prime Intellect) to 6.86 times (Islo) the Google e2 on-demand price, and 3.5 to 11.4 times the Spot price. E2B, Daytona and Runta publish identical rates at 3.44 times.
3. **One exception.** Hugging Face sandboxes bill as Jobs, and its smallest flavor (2 vCPU, 16 GB) lists at $0.01 an hour, below any machine here. The feature is marked experimental.
4. **A run on the platform costs cents.** The owner reports about $300 of cloud spend for 2,335 successful runs, about $0.13 each. List price for the machine time of a median run is about $0.04.
5. **Google Cloud Batch adds no fee.** Its pricing page says "There is no additional cost for using Batch."

## What a run costs the platform

From the development deployment's run records on 2026-10-04:

- 3,371 runs recorded; 2,335 succeeded with a model.
- Those runs took a median of 16.8 minutes from start to finish, 20.6 minutes at the 75th percentile and 27.0 minutes at the 90th. 101 of them (4.3%) took 45 minutes or more.
- Counted from submission, the median is 33.4 minutes and 947 runs (41%) took 45 minutes or more. The difference is time waiting to start: 4.0 minutes at the median and 127 minutes at the 90th percentile.
- 543 runs were cancelled and 477 failed.
- The sample is mostly short tasks: 1,394 of the 2,335 runs come from the two apex-agents benchmarks. 26 runs took two hours or more, and the longest took 19.9 hours. The owner says the long-running tasks in the library have not been run yet.

A trial on Google Cloud Batch runs on `e2-standard-4` (4 vCPU, 16 GiB) with a 100 GiB boot disk, the defaults in `infra/gcpbatch/variables.tf`. Its agent phase and grading phase run one after the other on separate machines.

| Run length | Machine, on demand | Machine, Spot | 100 GiB disk at the balanced price | Total on demand |
|---|---|---|---|---|
| 16.8 minutes (median) | $0.038 | $0.023 | $0.004 | about $0.04 |
| 27.0 minutes (90th percentile) | $0.060 | $0.036 | $0.006 | about $0.07 |
| 20 hours | $2.68 | $1.61 | $0.27 | about $2.95 |

These figures are list price multiplied by recorded run time. They assume every run used the cloud machine for its whole recorded duration. Some runs used local Docker, and machine boot time before a run starts is not in the record.

Summed over all recorded run time, list price comes to about $110 for the successful runs (746 machine-hours) and about $158 for every run, failed and cancelled included (1,070 machine-hours), disk included in both. The owner reports the actual cloud spend as about $300, which is about $0.13 per successful run and about 1.9 times the list-price total. The remaining gap is not broken down. The sandbox comparisons below are list price against list price, so a sandbox bill would carry the same failed runs.

## Cloud baselines

| Machine | vCPU and memory | On demand, per hour | Spot, per hour |
|---|---|---|---|
| Google e2-standard-2 | 2 and 8 GiB | $0.0670 | $0.0402 |
| Google e2-standard-4 | 4 and 16 GiB | $0.1340 | $0.0804 |
| Google n2-standard-4 | 4 and 16 GiB | $0.1942 | $0.1165 |
| AWS m7i.large | 2 and 8 GiB | $0.1008 | $0.0425 |
| AWS m7i.xlarge | 4 and 16 GiB | $0.2016 | $0.0820 |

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
| AWS m7i.xlarge on demand | $0.056 |
| Prime Intellect | $0.078 |
| E2B, Daytona, Runta | $0.129 |
| Modal Sandboxes | $0.187 |
| Runloop | $0.234 |

A 20-hour run on the same shape costs $2.68 on Google e2 on demand, $9.22 at E2B's, Daytona's and Runta's rates, $13.34 on Modal and $16.69 on Runloop.

E2B lists 8 GiB as its largest memory size without contacting support, so the 16 GiB shape is above its published limit.

## When a sandbox is cheaper

- **Very short runs.** A sandbox starts in seconds and bills per second. A fresh machine bills from boot. At E2B's price a sandbox wins only for runs shorter than about 25 to 74 seconds, depending on boot time. No first-party boot-time figure was found, so those bounds rest on assumed boot times of 60 to 180 seconds.
- **Idle capacity.** A machine kept warm bills while empty. A sandbox at 3.44 times the price breaks even when the machine is busy less than 29% of the time. A Batch job that starts one machine per trial and deletes it has no idle time.
- **Waiting.** Providers that bill active CPU charge little while the agent waits on a model.

## Targets that run on the user's own infrastructure

`ec2`, `gke`, `ack`, `openshift`, `skypilot` and self-hosted `opensandbox` and `smol` run on capacity the user already pays a cloud for, at that cloud's prices. GKE adds $0.10 per cluster per hour.

## Not established

- What makes up the owner's bill beyond list-price machine time. The $300 figure is the owner's and was not read from a billing export.
- Machine boot and image-pull time on Google or AWS.
- Prices for CoreWeave Sandbox, and for clusters on Alibaba, OpenShift and SkyPilot.
- Spot interruption rates, network egress, and negotiated discounts.
- Which Hugging Face Jobs flavors back a sandbox.

## Sources

- Google: [Cloud Billing Catalog API](https://cloudbilling.googleapis.com/v1/services/6F81-5844-456A/skus?currencyCode=USD), [VM pricing](https://cloud.google.com/compute/vm-instance-pricing), [Batch pricing](https://cloud.google.com/batch/pricing), [GKE pricing](https://cloud.google.com/kubernetes-engine/pricing)
- AWS: [EC2 on-demand pricing](https://aws.amazon.com/ec2/pricing/on-demand/), [Spot price feed](https://website.spot.ec2.aws.a2z.com/spot.json)
- Harbor: [supported sandboxes](https://docs.harborframework.com/sandboxes/pre-integrated-sandboxes.md)
- Providers: [Beam](https://www.beam.cloud/pricing), [Blaxel](https://blaxel.ai/pricing), [Cua](https://cua.ai/), [Daytona](https://www.daytona.io/pricing), [E2B](https://e2b.dev/pricing), [Hugging Face Jobs](https://huggingface.co/docs/hub/jobs-pricing.md), [Hyperbrowser](https://www.hyperbrowser.ai/pricing), [Islo](https://islo.dev/pricing/), [LangSmith](https://www.langchain.com/pricing), [Modal](https://modal.com/pricing), [Mosaic](https://sandbox.mosaicos.com/pricing/), [Novita](https://novita.ai/docs/guides/sandbox-pricing.md), [Prime Intellect](https://docs.primeintellect.ai/sandboxes/overview.md), [Runloop](https://runloop.ai/pricing), [Runta](https://runta.com/pricing/), [smol machines](https://smolmachines.com/pricing), [Tensorlake](https://www.tensorlake.ai/pricing), [Vercel Sandbox](https://vercel.com/docs/sandbox/pricing)
