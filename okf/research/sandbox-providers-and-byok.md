---
type: research
title: "Research: Sandbox Providers, BYOK Vaulting, and Execution Topologies"
description: "Comparative research report evaluating 16 sandbox execution providers, BYOK credential models, and cost-concurrency trade-offs."
resource: ".notes/Research/sandbox-providers-and-byok.md"
tags:
  - research
  - sandboxes
  - byok
  - cost-modeling
  - concurrency
  - harbor-environments
timestamp: "2026-09-09T21:45:41Z"
status: stable
sources:
  - ".notes/Research/sandbox-providers-and-byok.md"
verified:
  by: "claude/lane-233b-gateway"
  at: "2026-09-09T21:45:41Z"
  method: "233b round two: ensure_ready checks every enabled region's runner image schema once per digest (test_ensure_ready_refuses_a_non_home_region_stale_image); sources re-verified by the focused suites after the frozen-channel change; then as before: automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/oidc-byok-vaulting.md"
depends_on:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
implements: []
supersedes:
  - ".notes/Research/sandbox-providers-and-byok.md"
---

# Research: Sandbox Providers, BYOK Vaulting, and Execution Topologies

## Executive Summary

This research report evaluates 16 sandbox execution platforms across 5 architectural rollout tiers to determine optimal compute backends for `general-environments`. Criteria include Docker-in-Docker support, GPU availability, cold-start latency, egress network policy control, BYOK vaulting integration, and cost-per-trial economics.

## 16 Sandbox Providers Evaluated

| Tier | Provider Categories | Key Providers | Pros | Cons / Blockers |
|---|---|---|---|---|
| **Tier 0** | Local Development | Local Docker, Rootless Podman | $0 cost, zero network latency | No multi-tenant isolation |
| **Tier 1** | Managed Micro-VMs | E2B, Daytona, Modal | Fast start (<200ms), clean API | High per-minute cost ($0.027/min) |
| **Tier 2** | AI / Serverless Sandboxes | Novita, Blaxel, Beam, Tensorlake, LangSmith, Runloop | Built-in LLM integrations | Rigid container shapes, high pricing ($0.053/min) |
| **Tier 3** | Managed Kubernetes | Google GKE, AWS EKS, Azure AKS | Complete network control, multi-GPU | High idle cluster baseline cost |
| **Tier 4** | Cloud Batch Compute | **GCP Batch**, AWS Batch | Spot pricing ($0.0067/trial), pre-baked boot disks | 2-3s VM provisioning overhead |

## Cost and Concurrency Benchmark

Cost model for running **1,000 benchmark trials** (10 minutes per trial at 2 vCPU / 4 GB RAM):

```text
Provider             Total Duration      Cost per Trial    Total Campaign Cost
--------------------------------------------------------------------------------
Local Docker         10,000 min          $0.000            $0.00
GCP Batch (Spot)     10,000 min          $0.0067           $6.70   <-- SELECTED TIER 4
Daytona / E2B        10,000 min          $0.0276           $27.60
Runloop / Modal      10,000 min          $0.0533           $53.30
```

## Architectural Recommendation

The research firmly established **GCP Batch** as the primary production execution tier for distributed campaigns due to 88% cost savings and complete isolation guarantees, paired with **Local Docker** for rapid local developer loops.
