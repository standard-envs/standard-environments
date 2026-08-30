---
type: runbook
title: "Runbook: Agent Execution, LLM Judging, and Independent Ticket Review"
description: "Standard operating procedures for running implementation agents, invoking LLM judges, generating proof packets, and executing code reviews."
resource: ".notes/runbooks/agent-and-review.md"
tags:
  - runbook
  - code-review
  - llm-judge
  - proof-packets
  - engineering-standards
status: stable
sources:
  - resource: ".notes/runbooks/agent-and-review.md"
  - resource: ".notes/tickets/functional/141-best-practices-scrub.md"
generated:
  by: "process:okf-protocol-sync"
  at: "2026-08-30T12:31:48-04:00"
verified:
  by: "ge-okf/0.1.0"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29T00:00:00Z"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/schemas/ctrf-test-results.md"
depends_on: []
implements: []
supersedes:
  - ".notes/runbooks/agent-and-review.md"
---

# Runbook: Agent Execution, LLM Judging, and Independent Ticket Review

## Purpose

This runbook establishes strict standard operating procedures for executing implementation subagents, invoking LLM judges via RewardKit, generating immutable proof packets, and conducting independent peer code reviews across the monorepo.

## Implementation Agent Protocol

When executing an engineering ticket via autonomous agent:

1. **Pre-Implementation Proof Packet**:
   - The agent MUST draft a structured plan in `.agents/<worker_id>/` before modifying source files.
   - The plan MUST identify affected packages, interfaces, and test strategies.
2. **Strict Test-Driven Modification**:
   - Write or update automated tests covering intended behavioral changes.
   - Avoid "tautological tests" that assert mocked return values without testing real logic.
3. **Execution Guardrails**:
   - Follow the minimal-change principle: avoid unrelated cosmetic refactoring.
   - Re-read every target file immediately before editing.

## RewardKit LLM Judge Invocation Protocol

When invoking LLM judges (`RewardKit`):

```bash
# Execute LLM Judge with Structured Rubric
uv run python -m harbor_rewardkit.judge \
  --rubric tests/rubric.toml \
  --judge-model openai/gpt-4o \
  --artifacts-dir /tmp/trial_artifacts \
  --output reward-details.json
```

### Invariants for LLM Judges:
- **Temperature = 0.0**: Judges must run deterministically.
- **Strict Schema Adherence**: Judge reasoning and numerical criteria scores must parse cleanly into CTRF-compatible JSON.
- **Fail-Safe Formatting**: If model response fails JSON extraction, the validator returns score 0.0 with `error: "invalid_judge_json"`.

## Independent Monorepo Review Protocol

Reviewers (human engineers or QA verification subagents) must enforce the following checklist:

- [ ] **Zero Hardcoded Facades**: Ensure logic maintains real state rather than returning hardcoded strings or mock constants.
- [ ] **Schema & Typings Integrity**: All public models must have Pydantic v2 schemas and strict field validations.
- [ ] **Test Coverage**: Run `uv run pytest` across affected packages to confirm 100% pass rate.
- [ ] **Lint and Formatting**: Confirm zero warnings via `uv run ruff check` and `uv run ruff format --check`.
