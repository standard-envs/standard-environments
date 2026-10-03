---
type: index
title: "Open Knowledge Format (OKF v0.2) Knowledge Base"
description: "Graph-validated OKF foundation for selected general-environments architecture, operations, dataset, and research knowledge."
tags:
  - okf
  - knowledge-base
  - index
  - architecture
  - documentation
status: stable
sources:
  - resource: "docs/benchmark-onboarding.md"
  - resource: "docs/beast-wheel-validation.md"
  - resource: "docs/harbor-harness-provider-matrix.md"
generated:
  by: "process:security-threat-model-index-sync"
  at: "2026-09-03T18:47:09-04:00"
verified:
  by: "claude/drop-archipelago-checksum"
  at: "2026-10-03T16:01:20Z"
  details: "Checksum runbook removed (2026-10-03): the runbook index drops the archipelago skills checksum entry; that note pinned plugin skills from another repository by laptop path and is deleted."
  method: "Checksum runbook removed (2026-10-03): checked that no other note, script or policy file links okf/runbooks/archipelago-checksum-validation.md and that validate and impact pass without it. Earlier: AWS Batch retired (2026-10-02): checked the index line against okf/architectures/aws-batch.md, now a deprecated tombstone. Earlier: automated-schema-and-graph-check"
  status: pass
stale_after: "2027-08-29T00:00:00Z"
related:
  - "okf/agents/README.md"
  - "okf/architectures/security-threat-model.md"
  - "okf/architectures/conversion-import-boundary.md"
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/aws-batch.md"
  - "okf/architectures/run-outcome-classification.md"
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/architectures/content-addressed-storage.md"
  - "okf/architectures/oidc-byok-vaulting.md"
  - "okf/architectures/auth-byok-run-security-spec.md"
  - "okf/architectures/auth-byok-user-flows.md"
  - "okf/runbooks/workos-auth-foundation.md"
  - "okf/architectures/temporal-orchestration.md"
  - "okf/architectures/ui-lab-consoles.md"
  - "okf/architectures/dataset-loading-pipeline.md"
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
  - "okf/runbooks/benchmark-onboarding.md"
  - "okf/datasets/harbor-task-shape.md"
  - "okf/research/sandbox-providers-and-byok.md"
  - "okf/schemas/okf-frontmatter-v02.md"
depends_on: []
implements: []
supersedes: []
---

# Open Knowledge Format (OKF v0.2) Knowledge Base

## Welcome to the Canonical Knowledge Base

This directory is the graph-validated foundation for structured `general-environments` knowledge. It summarizes selected material from `docs/` and `.notes/`; those complete legacy documents remain authoritative until their migrations are individually verified.

Every concept document is a UTF-8 Markdown file adhering to the [OKF v0.2 Frontmatter Specification](schemas/okf-frontmatter-v02.md), with automated link resolution and graph verification.

## Internal authority and evidence

This is an internal engineering knowledge base. `.notes` is the owner's private
Obsidian notebook and remains an external companion; it is not public onboarding
material. Use current source to resolve implementation claims, dated run/deployment
records for operational claims, and ADRs for historical decisions. An automated
schema-check badge does not certify the prose or a deployed service.

Start with [OKF integrity and maintenance](architectures/knowledge-integrity.md),
[run submission](architectures/run-submission.md), and the
[freshness triage](research/okf-freshness-triage.md). Updated pages distinguish
implemented, deployed, runtime-proven, and planned behavior. Other pages may still
need the reconciliation explicitly recorded in the triage ledger.

## Knowledge Base Domains

### [Agents and harnesses](agents/README.md)

Benchmark-authored policies ported directly to Harbor, their source provenance,
task requirements, and [real-run qualification](agents/qualification-2026-09-10.md).

### 1. [Architectures](architectures/)
System blueprints, component topologies, and runtime data flows:
- [General Environments Threat Model](architectures/security-threat-model.md)
- [Conversion and Import Boundary Architecture](architectures/conversion-import-boundary.md)
- [Two-VM GCP Batch Execution Architecture](architectures/two-vm-gcp-batch.md)
- [AWS Batch Resilience Lane](architectures/aws-batch.md) — retired 2026-10-02 (tombstone).
- [Run Outcome Classification](architectures/run-outcome-classification.md) — how a trial's outcome is decided at ingest and partitioned by a run group.
- [Harbor Harness and Provider Matrix Architecture](architectures/harbor-harness-matrix.md)
- [Self-Hosted Model Relay Architecture](architectures/self-hosted-model-relay.md)
- [Content-Addressed Storage Architecture](architectures/content-addressed-storage.md)
- [OIDC and BYOK Credential Vaulting Architecture](architectures/oidc-byok-vaulting.md)
- [Auth and BYOK Security Specification](architectures/auth-byok-run-security-spec.md)
- [Auth and BYOK User Flows](architectures/auth-byok-user-flows.md)
- [WorkOS Authentication Foundation](runbooks/workos-auth-foundation.md)
- [Temporal Workflow Orchestration Architecture](architectures/temporal-orchestration.md)
- [UI Lab and Workbench Console Architecture](architectures/ui-lab-consoles.md)
- [Dataset Loading Pipeline Architecture](architectures/dataset-loading-pipeline.md)
- [Platform Gateway Architecture](architectures/platform-gateway.md)
- [GCP Control Plane Architecture](architectures/gcp-control-plane.md)

### 2. [Architectural Decision Records (ADRs)](adrs/)
Immutable historical records of key engineering decisions:
- [ADR-0001: Separate Dataset Conversion from Harbor Import](adrs/adr-0001-conversion-import-boundary.md)
- [ADR-0002: Content-Addressed Storage and Immutable Task Bundles](adrs/adr-0002-content-addressed-task-store.md)
- [ADR-0003: Provider-Neutral Model Gateway and Credential Isolation](adrs/adr-0003-provider-neutral-model-gateway.md)
- [ADR-0004: Two-VM Isolated Execution Topology on GCP Batch](adrs/adr-0004-two-vm-isolated-execution.md)
- [ADR-0005: Temporal Workflow Engine for Long-Running Operations](adrs/adr-0005-temporal-workflow-orchestration.md)
- [ADR-0006: Self-Hosted Model Endpoints Reach the Platform Through a Platform-Owned Relay](adrs/adr-0006-self-hosted-endpoints-via-platform-relay.md)
- [ADR-0007: The Platform LiteLLM Gateway Runs on Cloud Run with a Cloud SQL Key Store](adrs/adr-0007-platform-gateway-on-cloud-run.md)
- [ADR-0008: Subscription Tokens in the Vault Are Refreshed by the Platform](adrs/adr-0008-platform-owned-subscription-refresh.md)
- [ADR-0010: Invite-Only Access with a Dev Role, on One Hosted VM](adrs/adr-0010-invite-only-hosted-dev.md)

### 3. [Runbooks](runbooks/)
Operational procedures, validation checklists, and execution workflows:
- [Runbook: Benchmark Onboarding onto GCP Batch](runbooks/benchmark-onboarding.md)
- [Runbook: Beast RewardKit Wheel Validation](runbooks/beast-wheel-validation.md)
- [Runbook: Task Execution through the Internal Worker Queue](runbooks/worker-loop.md)
- [Runbook: Agent Execution, LLM Judging, and Independent Ticket Review](runbooks/agent-and-review.md)
- [Runbook: Connect a Self-Hosted Model Server](runbooks/connect-self-hosted-server.md)
- [Runbook: Relay Operations](runbooks/relay-operations.md)
- [Runbook: Isolated Worktree Dev Stack for Real Trials](runbooks/isolated-worktree-dev-stack.md)
- [Runbook: Platform Gateway on Cloud Run](runbooks/platform-gateway-cloud-run.md)
- [Runbook: GE Development Database Cloud SQL Cutover](runbooks/cloud-sql-database-cutover.md)
- [Runbook: Main VM](runbooks/main-vm.md)
- [Runbook: Nightly Database Dumps](runbooks/nightly-database-dumps.md)

### 4. [Datasets](datasets/)
Dataset taxonomy, task shapes, corpus inventories, and conversion adapters:
- [Canonical Harbor Task Shape Specification](datasets/harbor-task-shape.md)
- [Dataset Taxonomy and Publication Pipeline](datasets/dataset-taxonomy-publication.md)
- [Custom Benchmarks and One-Step Forks](datasets/custom-benchmarks.md)
- [Supported Benchmark Suites and Corpus Inventory](datasets/benchmark-suites.md)
- [APEX Benchmark Adapter and Conversion Specification](datasets/apex-adapter.md)

### 5. [Research](research/)
Empirical findings, provider evaluations, probe matrices, and audit records:
- [Research: Sandbox Providers, BYOK Vaulting, and Execution Topologies](research/sandbox-providers-and-byok.md)
- [Research: Task Artifacts to Composed Images Gap Matrix](research/ticket-133-task-artifact-gap-matrix.md)
- [Research: Run and Trial Metadata Inventory and Capture Design](research/ticket-143-metadata-capture.md)
- [Research: Local Model Endpoints and Hugging Face Probes](research/ticket-144-local-endpoint-hf-probes.md)
- [Research: Local Model Server Facts (LM Studio, Ollama, vLLM, LiteLLM)](research/local-model-server-facts.md)
- [Research: Relay and Tunnel Options for Self-Hosted Model Servers](research/relay-and-tunnel-options.md)
- [Research: S4 Acceptance Trials and Model-Agent Journey Verification](research/acceptance-trials.md)
- [Research: Milestone Ticket History and Monorepo Roadmap Reconciliation](research/milestone-ticket-history.md)

### 6. [Schemas](schemas/)
Formal JSON and TOML contracts, data models, and specification standards:
- [Schema: Harbor task.toml Specification](schemas/task-toml.md)
- [Schema: Harbor Dataset Manifest v1 Specification](schemas/harbor-dataset-manifest-v1.md)
- [Schema: CTRF and RewardKit Evaluation Results Specification](schemas/ctrf-test-results.md)
- [Schema: Agent Roster and Harness Interface Contract](schemas/agent-roster.md)
- [Schema: OKF v0.2 YAML Frontmatter Specification](schemas/okf-frontmatter-v02.md)
- [Schema: Graphify Structural Knowledge Graph Specification](schemas/graphify-knowledge-graph.md)

## Tooling & Validation

The OKF knowledge base is managed and verified using the repository's `ge-okf` toolchain:

```bash
# Validate portable OKF and the stricter GE graph profile independently
uv run ge-okf validate okf/ --profile okf-v0.2
uv run ge-okf validate okf/ --profile ge-graph --strict --external-root .notes

# Rebuild the knowledge graph by hand; the git hooks do it after a pull or checkout
uv run ge-okf graph okf/ -o okf/ --format all

# Run deterministic freshness audit
uv run ge-okf freshness okf/ --external-root .notes

# Require governed source changes to update a covering concept
uv run ge-okf impact okf/ --base origin/main --policy okf/coverage-policy.json

# Reject newly introduced findings; retain existing warnings in the report
uv run ge-okf freshness okf/ --no-strict --external-root .notes --base origin/main
```

The strict repository gate declares `.notes` as an external companion root because
that tracked symlink points to a separately managed local knowledge repository that
is intentionally absent from a portable checkout. References under that exact root
are excluded, but should be included separately if it is pertinant; missing repository-owned links 
continue to fail validation.
