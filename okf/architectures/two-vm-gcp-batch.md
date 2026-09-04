---
type: architecture
title: "Two-VM GCP Batch Execution Architecture"
description: "Isolated two-phase evaluation architecture on GCP Batch running agent interaction and rubric verification across distinct virtual machines."
resource: "packages/ge-core/src/ge_core/adapters/gcp_batch_runner.py"
tags:
  - architecture
  - gcp-batch
  - execution-topology
  - sandbox
  - isolation
  - regrade
timestamp: "2026-09-04T19:00:00Z"
status: stable
sources:
  - "docs/benchmark-onboarding.md"
  - ".notes/planning/cloud-provider.md"
  - ".notes/tickets/functional/138-run-flow-architecture.md"
  - resource: "packages/ge-core/src/ge_core/config.py"
  - resource: "services/api/src/ge_api/services/sandbox.py"
  - resource: "services/api/src/ge_api/services/task_runtime_backfill.py"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-09-04T19:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/content-addressed-storage.md"
  - "okf/architectures/oidc-byok-vaulting.md"
  - "okf/runbooks/benchmark-onboarding.md"
depends_on:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
  - "okf/schemas/task-toml.md"
implements:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
supersedes:
  - "docs/benchmark-onboarding.md"
---

# Two-VM GCP Batch Execution Architecture

## Architecture Overview

The Two-VM GCP Batch Execution Architecture provides cryptographic isolation, anti-cheating guarantees, and credential segmentation for untrusted agent evaluations. By physically decoupling the **Agent Interaction Phase** from the **Rubric Verification Phase** across distinct Google Cloud Platform (GCP) Batch virtual machines, the platform guarantees that agent processes can never inspect evaluation code, observe gold reference solutions, or tamper with scoring logic.

```
                                  GCP BATCH EXECUTION TOPOLOGY

     ========================== PHASE 1: AGENT VM ==========================
    |                                                                        |
    |   Resident Boot Image: ge-batch-<dataset> (Pre-baked Docker layers)    |
    |                                                                        |
    |   +----------------------------------------------------------------+   |
    |   | Runner Container (batch-runner@sha256)                         |   |
    |   |                                                                |   |
    |   |   1. Pulls task bundle from CAS (SHA-256)                      |   |
    |   |   2. Starts Agent Container (<dataset>-env:<version>)          |   |
    |   |   3. Injects Agent Credential (e.g. AGY / Claude OAuth)        |   |
    |   |   4. Streams trajectory & agent actions via SSE                |   |
    |   |   5. Collects explicitly declared artifacts (e.g. /workdir)    |   |
    |   +-------------------------------+--------------------------------+   |
    |                                   |                                    |
     ===================================|====================================
                                        |
                             Artifact Hand-off via CAS
                             (e.g., solution diff, output files)
                                        |
     ========================= PHASE 2: GRADER VM ===========================
    |                                   v                                    |
    |   Resident Boot Image: ge-batch-<dataset>                              |
    |                                                                        |
    |   +----------------------------------------------------------------+   |
    |   | Runner Container (batch-runner@sha256)                         |   |
    |   |                                                                |   |
    |   |   1. Mounts Phase 1 artifacts into verifier sandbox            |   |
    |   |   2. Builds per-task verifier (tests/Dockerfile) on top of     |   |
    |   |      resident grader base (<dataset>-grader:<version>)         |   |
    |   |   3. Injects Judge Credentials (e.g. REWARDKIT_JUDGE)          |   |
    |   |   4. Executes tests/test.sh calling RewardKit                  |   |
    |   |   5. Emits CTRF reward.json & reward-details.json              |   |
    |   |   6. Signs output with _ge_evidence_authority="batch_attested" |   |
    |   +----------------------------------------------------------------+   |
     ========================================================================
```

## Core Execution Lifecycle

### Phase 1: The Agent Virtual Machine
1. **VM Provisioning**: GCP Batch provisions a compute instance (typically `n2-standard-4` or spot instance) utilizing a pre-baked resident boot image (`ge-batch-<dataset>`).
2. **Container Launch**: The runner container initializes the agent container (`<dataset>-env:<ver>`).
3. **Credential Scoping**: Only agent-scoped credentials (e.g., OpenRouter API key, model gateway token, or subscription OAuth session) are injected into the agent environment. Judge credentials and rubrics are absent.
4. **Execution & Streaming**: The agent harness interacts with the environment tools and shell. The runner monitors execution and streams trajectory chunks back to the central platform.
5. **Artifact Extraction**: Upon completion or timeout, the runner extracts only the file paths explicitly declared in `task.toml` under `artifacts = [...]`. These files are hashed, bundled, and uploaded to CAS.

### Phase 2: The Grader Virtual Machine
1. **VM Provisioning**: GCP Batch provisions a clean, isolated grader instance running the grader image family.
2. **Verifier Build**: The runner mounts the Phase 1 CAS artifacts into the workspace and builds the task verifier (`tests/Dockerfile`) on top of the resident base image (`<dataset>-grader:<ver>`).
3. **Judge Ingestion & Execution**: The runner injects LLM judge credentials (`REWARDKIT_JUDGE`, `OPENAI_API_KEY`, etc.) and executes `tests/test.sh`.
4. **Scoring & Reward Packaging**: RewardKit executes deterministic checks, heuristic evaluations, or LLM-based rubric grading, emitting structured `reward.json` and `reward-details.json`.

## Resident Boot Disk Image Baking

To eliminate cold-pull container latency during distributed batch runs, General Environments implements a resident boot image baking workflow:

- **Golden Image Family**: Boot images are created under the `ge-batch-<dataset>` image family via Packer/Terraform (`infra/gcpbatch/`).
- **Pre-cached Layers**: All heavy base layers (`<dataset>-env`, `<dataset>-grader`, and `batch-runner`) are baked directly into the root filesystem.
- **Sub-Second Warm Start**: VM instances transition from boot to container execution in under 2 seconds without network image pulls.

## Runtime Metadata Compatibility Gate

Task rows may carry derived runtime metadata for verifier mode, explicit steps, and image references. These fields accelerate GCP Batch admission, but they are not authoritative task content; the immutable task bundle in content-addressed storage remains authoritative.

Strict enforcement is disabled by default. When any derived runtime field is absent, a task with a stored archive is admitted without the derived checks and the remote runner pulls that archive from CAS. A task without a stored archive is still refused because there are no task bytes to execute.

This compatibility behavior is necessary while the database and authoritative ingestion artifacts can live on different machines. `ge-ingest task-runtime-backfill` must not be an execution prerequisite on a host that does not own or cannot reach the authoritative task artifacts.

Set `GE_GCPBATCH__REQUIRE_TASK_RUNTIME_METADATA=true` to restore fail-closed enforcement. In strict mode, missing fields produce `task runtime metadata is not indexed`; any backfill must run from an artifact-capable ingestion environment.

Strict mode should become the default only after all active catalog tasks are indexed during ingestion, deployment can verify complete coverage, and missing-index counts are observable. Until those conditions hold, the derived index is an optional optimization rather than an admission boundary.

## Security Invariants and Scrubber Guarantees

1. **Strict Credential Segregation**: The Agent VM is architecturally denied access to verifier tokens, rubric definitions, and gold solutions.
2. **Log and Output Scrubbing**: All stdout/stderr streams and captured artifacts pass through regex-based credential scrubbers removing all tokens matching `*KEY*`, `*TOKEN*`, `*SECRET*`, or `*AUTH*`.
3. **Evidence Attestation**: Successful two-VM runs produce an attestation record marked `_ge_evidence_authority = "batch_attested"`, ensuring verification integrity cannot be forged.
