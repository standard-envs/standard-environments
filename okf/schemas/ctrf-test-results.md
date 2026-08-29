---
type: schema
title: "Schema: CTRF and RewardKit Evaluation Results Specification"
description: "Data contracts and JSON schemas for CTRF test result reports, reward.json summary output, and reward-details.json multi-criterion breakdowns."
resource: "packages/ge-core/src/ge_core/models/grading.py"
tags:
  - schema
  - ctrf
  - rewardkit
  - evaluation-results
  - test-reports
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - ".notes/Research/ticket-143-metadata-capture-design.md"
  - "docs/beast-wheel-validation.md"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/research/ticket-143-metadata-capture.md"
  - "okf/runbooks/beast-wheel-validation.md"
depends_on: []
implements: []
supersedes:
  - ".notes/Research/ticket-143-metadata-capture-design.md"
---

# Schema: CTRF and RewardKit Evaluation Results Specification

## Results Model Overview

Evaluation scoring in `general-environments` standardizes on two complementary structured JSON outputs emitted by the RewardKit verifier engine:

1. **`reward.json`**: Top-level summary score consumed by workers and database ingest.
2. **`reward-details.json` / CTRF**: Granular criterion-level test results following the Common Test Report Format (CTRF).

## `reward.json` Schema

```json
{
  "overall_reward": 1.0,
  "status": "PASSED",
  "duration_ms": 4120,
  "error": null,
  "evidence_authority": "batch_attested"
}
```

## `reward-details.json` Schema

```json
{
  "version": "1.0",
  "judge_mode": "llm_rubric",
  "judge_model": "openai/gpt-4o",
  "overall_reward": 1.0,
  "criteria": [
    {
      "id": "crit-01",
      "name": "SQLite Query Accuracy",
      "weight": 0.40,
      "score": 1.0,
      "passed": true,
      "reasoning": "The query accurately joined customers and orders tables and returned expected totals."
    },
    {
      "id": "crit-02",
      "name": "Report Markdown Formatting",
      "weight": 0.60,
      "score": 1.0,
      "passed": true,
      "reasoning": "Markdown summary table matches requested headers and formatting constraints."
    }
  ],
  "raw_judge_output": "...",
  "ctrf": {
    "reportVersion": "1.0.0",
    "summary": {
      "tests": 2,
      "passed": 2,
      "failed": 0,
      "pending": 0,
      "skipped": 0,
      "other": 0,
      "start": 1724932800000,
      "stop": 1724932804120
    }
  }
}
```
