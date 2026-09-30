---
type: runbook
title: "Runbook: Beast RewardKit Wheel Validation"
description: "Procedure for validating Beast-built harbor-rewardkit wheels using automated capability scoring and coverage verification."
resource: "scripts/validate_beast_wheel.py"
tags:
  - runbook
  - rewardkit
  - wheel-validation
  - beast
  - judge-registry
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - "docs/beast-wheel-validation.md"
  - "scripts/validate_beast_wheel.py"
verified:
  by: "claude/parity-wheels"
  at: "2026-09-30T20:49:26Z"
  method: "Harbor fork chain (2026-09-30): Purpose and Scope now points at okf/architectures/harbor-fork-chain.md for where production wheels come from; the validator procedure itself was not re-verified. Earlier: automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/schemas/ctrf-test-results.md"
  - "okf/architectures/harbor-fork-chain.md"
  - "okf/runbooks/worker-loop.md"
depends_on: []
implements: []
supersedes:
  - "docs/beast-wheel-validation.md"
---

# Runbook: Beast RewardKit Wheel Validation

## Purpose and Scope

This runbook outlines the validation procedure for pre-release Python wheels of `harbor-rewardkit` built on the Beast build server. The validation script (`scripts/validate_beast_wheel.py`) executes an exhaustive series of capability checks, verifying judge registries, structured output schemas, CLI command construction, and live LLM judging.

Production images do not install a validated `dist/` wheel. They build `harbor` and `harbor-rewardkit` from the pinned fork commit at image build time and record them in a wheel manifest, as the [Harbor fork chain](../architectures/harbor-fork-chain.md) describes.

## Validation Script CLI Usage

Run the wheel validator against the target distribution wheel:

```bash
# Basic Validation (Offline Tests: 80 Points Total)
uv run python scripts/validate_beast_wheel.py dist/harbor_rewardkit-*.whl

# Full Validation with Live Antigravity LLM Judge (100 Points Total)
uv run python scripts/validate_beast_wheel.py dist/harbor_rewardkit-*.whl \
  --live-agy-model openai/gpt-4o \
  --live-agy-effort medium \
  --json
```

## Capability Scoring and Coverage Model

The validator reports two distinct metrics:

1. **`capability_score`**: The ratio of passed test weight to executed test weight:
   $$\text{Capability Score} = \frac{\text{Passed Weight}}{\text{Executed Weight}} \times 100$$
2. **`validation_coverage`**: The percentage of total possible test capability executed in this run:
   $$\text{Validation Coverage} = \frac{\text{Executed Weight}}{\text{Total Available Weight (100)}} \times 100$$

### Weight Breakdown Table

| Stage | Test Category | Max Weight | Description |
|---|---|---|---|
| 1 | **Wheel Archive Integrity** | 5 pts | Validates ZIP structure, metadata files, and entrypoints |
| 2 | **Import & Symbol Export** | 10 pts | Tests clean Python imports in an isolated virtual environment |
| 3 | **Judge Registry Probing** | 15 pts | Probes registered judge classes (`LLMJudge`, `CodeJudge`, `RubricJudge`) |
| 4 | **Reference Acceptance** | 15 pts | Evaluates reference test suites with known truth fixtures |
| 5 | **AGY Command Construction** | 20 pts | Validates deterministic CLI argument building for Antigravity runners |
| 6 | **Structured JSON Parsing** | 15 pts | Tests resilient CTRF and `reward-details.json` schema decoders |
| 7 | **Live LLM Judge Execution** | 20 pts | Executes an end-to-end evaluation against a live model endpoint |

## Success Criteria and Quality Gate

- A wheel passes **offline gate** if `capability_score == 100.0` and `validation_coverage >= 80.0`.
- A wheel passes **full production gate** if `capability_score == 100.0` and `validation_coverage == 100.0`.
- Any non-zero failure code halts the deployment pipeline and blocks updating base grader container images.
