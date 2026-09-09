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
timestamp: "2026-09-09T20:58:14Z"
status: stable
sources:
  - "docs/benchmark-onboarding.md"
  - ".notes/tickets/PROGRESS.md"
  - ".notes/tickets/functional/done/182-infrastructure-failure-retry-policy.md"
verified:
  by: "claude/lane-233a-provenance"
  at: "2026-09-09T20:58:14Z"
  method: "233a: runner image bakes ge.source_commit, ge.source_branch, ge.built_at and ge.ge_core_version; GCP and AWS runners surface them in runner_image_info and log one WARNING when the image commit is proven not an ancestor of the worker's (never a refusal); build refuses a dirty tree unless --allow-dirty (test_build_info.py, test_build_batch_runner_image_script.py, test_gcp_batch_registry.py); then as before: source-inspection; runtime not re-executed; re-attested for ticket 187 (PR 252), which added a submit-time runner-image schema preflight in gcp_batch_runner.py and registry.py and names the failing predicate in local_runner.read_handle; this page's subject matter is unchanged"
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

### Ticket 182: regrading a retained output preserves the isolation invariant
A grader-stage `capacity_unavailable` retry submits a grader-only job
(`_submit_grading_only`) that never places an agent VM at all. Its secret
payload carries the judge credential only (`credential=None`), so the
invariant this ADR mandates -- the agent side never sees judge material --
degrades to "there is no agent side" rather than being weakened. See
[Two-VM GCP Batch Execution Architecture](../architectures/two-vm-gcp-batch.md#grader-only-regrade-of-a-foreign-jobs-output-ticket-182).
