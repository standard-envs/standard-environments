---
type: runbook
title: "Temporal host outage, 2026-10-07"
description: "What stalled every worker schedule and gcpbatch run for nine hours on 2026-10-07, how it was recovered, and what is still open."
resource: "infra/temporal/dynamicconfig.yaml"
tags: [runbook, temporal, incident, gcp]
timestamp: "2026-10-08T01:45:41Z"
status: stable
verified:
  by: "claude/docs/temporal-outage-2026-10-07"
  at: "2026-10-08T01:45:41Z"
  method: "Written the night of the outage from the evidence gathered during recovery: worker logs in Cloud Logging, ge-dev-temporal's serial console, Cloud Monitoring CPU and memory series, journalctl on the VM, python -X importtime as the signer user, and job_submissions and trials rows. Each fix is read against the merged code of PRs 775, 776 and 778."
  details: "New note (2026-10-07): timeline, causes, recovery steps and open follow-ups for the Temporal host outage."
  status: pass
sources:
  - resource: "infra/temporal/dynamicconfig.yaml"
  - resource: "infra/temporal/temporal-server.service"
  - resource: "infra/runner-builder/provision.sh"
  - resource: "services/api/src/ge_api/services/model_catalogs.py"
related:
  - "okf/runbooks/temporal-server.md"
  - "okf/runbooks/worker-loop.md"
  - "okf/adrs/adr-0012-user-model-lists-on-main-vm.md"
---

# Temporal host outage, 2026-10-07

## What happened

From 15:37 UTC on 2026-10-07 every connection from the main VM's worker to the
Temporal frontend (`10.122.0.2:7233`) timed out, until a reset at about 00:58 UTC
on 2026-10-08. `ge-dev-temporal` (e2-small, 2 GB) still reported RUNNING, but SSH
did not answer and its serial console showed log lines arriving 15 minutes late.
Memory had sat near 1.86 GB all week, and CPU averaged 73% that day. No out-of-memory
line was captured, because the console buffer only reached back to 21:57 UTC, so
memory starvation is the most likely cause, not a proven one. Peering and
firewall rules were unchanged throughout.

Everything that runs through Temporal stopped with it: the worker's schedules
(CLI model listing, lane and orphan reconcile, secret GC) and runner image
preparation. A gcpbatch batch submitted at 00:19 UTC waited on "Preparing runner
image: waiting for registry" until it was cancelled.

Three unrelated symptoms surfaced the same evening and were easy to blame on it:

- **Missing Claude models.** The CLI and judge pickers lacked Haiku 5.5 because a
  stored model list was fetched only when a sign-in had none; the Claude list was
  from Oct 3. The outage only kept a manual refresh from running.
- **Docker runs failing as `grader_transport` (13:43 to 16:53 UTC).** Their trials
  were `AgentTimeoutError` with a grade, the case PR 765 fixed the same night.
- **Local dev "connection refused" on `127.0.0.1:17233`.** That port is the IAP
  tunnel (`mise run temporal:tunnel`) the local worker uses to reach the hosted
  Temporal for runner images. It exits on any drop and nothing restarts it; the
  VM reset killed it.

## Recovery

1. Reset the VM: `gcloud compute instances reset ge-dev-temporal --zone us-east1-b`.
   An agent session cannot run this; the principal does.
2. Wait for SSH, then `mise run temporal:provision` from a fast-forwarded `main`.
3. Confirm the main VM reaches 7233 and the worker logs no `Failed client connect`.
4. Check `ge-runner-image-builder` on the Temporal VM is `active`. After this reset
   it looped on its 120-second start deadline: its read-only release held no
   compiled bytecode, so every start recompiled `ge_api` (117 of 130 seconds,
   measured). Compiling the release once as root brought it up at 01:19 UTC.
5. Restart a local `mise run temporal:tunnel` if local gcpbatch runs need images.

## What changed

- **PR 775:** Temporal's history cache holds 512 workflows and events stay in one
  16 MB cache, each for 5 minutes with background eviction, and
  `GOMEMLIMIT=1200MiB` sets a soft Go heap target (`infra/temporal/dynamicconfig.yaml`).
  A cache miss re-reads the workflow from Postgres.
- **PR 776:** a stored model list older than six hours is still shown and a fresh
  listing is queued, so new provider models appear without a manual refresh.
- **PR 778:** the signer's provisioner precompiles its bytecode on every install.

## Still open

- **Confirm the memory limits hold.** Read Temporal's memory a day after the
  provision; it was about 1.0 GB right after. On 2026-10-18 `temporal-server` held
  743 MB (peak 757 MB) and the runner signer 416 MB (peak 653 MB), leaving 365 MB
  free; no OOM kill was logged. The signer's share came from importing the API and
  reading whole Git bundles; PR 1042 removed both. Measured on the VM after its
  release `b895bd4` was installed: the signer idles at 132 MB (was 416 MB), leaving
  662 MB free. Run on the VM against two real Git bundles (319 MB),
  the archive-and-hash step now peaks at 87 MB, the same as its imports alone; the
  old whole-file reads peaked at 378 MB, and both produced the same archive hash.
  Re-read `temporal-server` after a day to confirm its own limit holds.
- **512 history shards on one small node.** The shard count is fixed for the
  cluster's life. If memory or CPU stays high, a fresh cluster with a small count
  is the next lever.
- **CPU headroom.** A week at 73% is above what a shared-core e2-small sustains.
  Done 2026-10-29: the VM moved to `e2-standard-2` after a second stall ([the server runbook](temporal-server.md)).
- **The image builder runs from a git checkout on this VM**, not a baked image as
  the API, worker and web do, and it shares the VM's CPU with Temporal. It came
  up at 113 of its 120 seconds while the VM was busy; a longer start limit or a
  baked image would remove that margin problem.
- **Nothing alerted.** The outage ran nine hours and was found by a user. An alert
  on the worker's Temporal connection errors would have caught it in minutes. Source
  adds Temporal to the existing API uptime probe; deployment and alert delivery are unverified.
- **The local tunnel.** Pointing the local runner-image endpoint at the tailnet
  (`ge-temporal:7233`, which the Mac reaches directly) removes it; the worker's
  mTLS handshake against that name is not yet tested.
- **Runs that failed during the outage keep their status**; resubmit them.
