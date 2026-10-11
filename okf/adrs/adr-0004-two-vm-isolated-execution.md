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
timestamp: "2026-10-02T06:39:13Z"
status: stable
sources:
  - ".notes/tickets/PROGRESS.md"
  - ".notes/tickets/functional/done/182-infrastructure-failure-retry-policy.md"
verified:
  by: "claude/ge-analyze-launch"
  at: "2026-10-11T04:00:00Z"
  details: "Attestation only (ge-analyze launch, 2026-10-10): this branch adds JobSpec.agent_secret_env and SecretPayload.agent_secret_env (agent phase only, scrubbed), Settings.web_origin, the analysis launch routes and schemas, the analysis_plugins table and migration b81d5c3f0a62, and job API keys; nothing this note describes changed. Earlier: Docs folded into okf (2026-10-03): the frontmatter no longer names docs/benchmark-onboarding.md as a source and superseded document, deleted with the docs/ tree. Body unchanged."
  method: "Attestation only (ge-analyze launch, 2026-10-10): searched the body for SecretPayload, secret payload, scrubber, JobSpec, agent channel, web origin, API key, schema head and analyses; every hit describes a mechanism this branch extends without changing, so no claim moved. Earlier: Docs folded into okf (2026-10-03): attestation only for the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Earlier: U9 (2026-10-02): searched the body for the batch bucket, batch_cas, sha256/, GE_CODE_STORE, wheels, tree location and configured_content_stores; hits only on unrelated ge-batch-vpc / image-family names; nothing this note decides changed. Earlier: Grader failure stage (2026-09-30): gcp_batch_runner.py records a FAILED phase job under that phase's stage; the two-VM split is unchanged; re-read against gcp_batch_runner.py. Earlier: Runner provider guard (2026-09-30): gcp_batch_runner.py refuses a runner image whose entrypoint starts another provider's runner; the two-VM decision is unchanged; re-read against gcp_batch_runner.py. Earlier: Zone stock-out placement (2026-09-28): re-read against gcp_batch_runner.py; the change is placement only (stock-out reports, one pass per poll, insert-failure wait, grader phase gate) and leaves the two-VM isolation decision unchanged; no body change. Earlier: Runner code per job (2026-09-23): reviewed against this note after a change to a file this concept is also mapped to (the runner image now carries only the toolchain; the 233c-2 rebuild queue, its settings, schema fields and job column are removed); nothing this note documents changed. Earlier: 426 / PR 424 (rebased onto #418, 2026-09-17T11:35:55Z): runner contract is the manifest schema plus the Harbor pin; the snapshot probes its own contract before a build; ge-core runner/contract/provenance suites 264 passed; then as before: Re-attested after 233c-2a build-on-demand: runner_image_builds table, executor registry, worker poller, readiness rebuild note; then as before: Re-attested after 233c-1 runner-contract digest and the 232/289 main merge; runner code unchanged in behaviour; then as before: 233a: main merged after PR 291 (frozen gateway channel); ensure_ready checks every enabled region's runner image once per digest and feeds those labels to provenance without a second read; then as before: 233b round two: ensure_ready checks every enabled region's runner image schema once per digest (test_ensure_ready_refuses_a_non_home_region_stale_image); sources re-verified by the focused suites after the frozen-channel change; then as before: source-inspection; runtime not re-executed; re-attested for ticket 187 (PR 252), which added a submit-time runner-image schema preflight in gcp_batch_runner.py and registry.py and names the failing predicate in local_runner.read_handle; this page's subject matter is unchanged"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/runbooks/benchmark-onboarding.md"
depends_on: []
implements: []
supersedes: []
covers:
  # Deleted with docs/ (2026-10-03); kept so a change at this path still maps here.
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


## Runner preparation (2026-10-01)

Both phases now select verified provider-specific runner publications through the Temporal preparation workflow. Image recovery does not share agent and grader VMs or their credentials; GCP still creates each phase separately.
