---
type: adr
title: "ADR-0004: Two-VM Isolated Execution Topology on GCP Batch"
description: "Architectural Decision Record mandating separate agent and grader virtual machines for secure, untrusted benchmark evaluation on GCP Batch."
resource: "packages/ge-core/src/ge_core/adapters/gcp_batch_runner.py"
tags:
  - adr
  - gcp-batch
  - execution-topology
  - sandbox
  - security-isolation
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - "docs/benchmark-onboarding.md"
  - ".notes/tickets/PROGRESS.md"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/runbooks/benchmark-onboarding.md"
depends_on: []
implements: []
supersedes:
  - "docs/benchmark-onboarding.md"
---

# ADR-0004: Two-VM Isolated Execution Topology on GCP Batch

## Status
Accepted

## Date
2026-08-26

## Context
When running benchmarks against autonomous AI agents (especially models with code execution capabilities), evaluating the agent inside the same container or virtual machine that runs grading logic poses severe security and integrity risks:
- **Test Cheating / Reward Hacking**: The agent could inspect `/tests/test.sh`, discover test criteria, read gold answers, or tamper with the test runner binary.
- **Credential Exfiltration**: Verifier environments often require privileged LLM judge credentials (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`) or database passwords that must never be exposed to the agent.
- **Resource Contention & Interference**: Agent background processes or altered system libraries could disrupt verifier execution.

## Decision
We mandate a **Two-VM Isolated Execution Topology** on GCP Batch for all production benchmark runs:

1. **Phase 1: Agent Execution VM**:
   - Provisions an isolated VM running the dataset environment image (`<dataset>-env:<ver>`).
   - Injects only agent credentials.
   - Executes the agent harness and captures trajectory logs.
   - Collects only explicitly declared output files listed under `artifacts = [...]` in `task.toml`.
   - Uploads collected artifacts to Content-Addressed Storage (CAS).

2. **Phase 2: Grader Execution VM**:
   - Provisions a clean, isolated VM running the dataset grader base image (`<dataset>-grader:<ver>`).
   - Mounts the Phase 1 CAS artifacts into the verifier workspace.
   - Injects judge credentials (`REWARDKIT_JUDGE`, etc.).
   - Executes RewardKit verification and emits `reward.json`.

3. **Batch Attestation**:
   - Only trials executed through the verified two-VM pipeline receive the cryptographic attestation header `_ge_evidence_authority = "batch_attested"`.

## Consequences

### Positive
- Total protection against prompt injection attacks attempting to steal test rubrics or judge credentials.
- Clean separation between agent execution errors and grader execution errors.
- Independent scaling and resource allocation (e.g. GPU for agent, CPU for grader).

### Negative
- Higher latency due to provisioning two VMs per trial (mitigated via resident boot disk image pre-baking).
- Slight increase in GCP compute costs compared to single-container execution.
