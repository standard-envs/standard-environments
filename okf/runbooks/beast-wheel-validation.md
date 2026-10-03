---
type: runbook
title: "Runbook: Beast RewardKit Wheel Validation"
description: "What scripts/validate_beast_wheel.py checks in a Beast-built harbor-rewardkit wheel, its weights, statuses and exit codes."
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
  - "scripts/validate_beast_wheel.py"
verified:
  by: "claude/fold-docs-into-okf"
  at: "2026-10-03T18:32:42Z"
  details: "Docs folded into okf (2026-10-03): the frontmatter no longer names docs/beast-wheel-validation.md as a source and superseded document, deleted with the docs/ tree. Body unchanged. Earlier: OKF sweep (2026-10-02): rewrote Purpose and Scope, CLI usage, the weight table, and replaced the success-criteria gate with statuses and exit codes."
  method: "Docs folded into okf (2026-10-03): attestation only for the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Compared the legacy file's section outline with this note before deleting it; no legacy text was ported. Earlier: OKF sweep (2026-10-02): read scripts/validate_beast_wheel.py (without running it) and docs/beast-wheel-validation.md. Earlier: Harbor fork chain (2026-09-30): Purpose and Scope now points at okf/architectures/harbor-fork-chain.md for where production wheels come from; the validator procedure itself was not re-verified. Earlier: automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/schemas/ctrf-test-results.md"
  - "okf/architectures/harbor-fork-chain.md"
  - "okf/runbooks/worker-loop.md"
depends_on: []
implements: []
supersedes: []
covers:
  # Deleted with docs/ (2026-10-03); kept so a change at this path still maps here.
  - "docs/beast-wheel-validation.md"
---

# Runbook: Beast RewardKit Wheel Validation

## Purpose and Scope

This runbook covers `scripts/validate_beast_wheel.py`, which scores a Beast-built `harbor-rewardkit` wheel by what it can do. It installs the wheel into a fresh target directory, runs a probe in a child interpreter, and prints a text or JSON report. The report informs whether to accept the wheel. It does not gate any image build.

Production images do not install a validated `dist/` wheel. They build `harbor` and `harbor-rewardkit` from the pinned fork commit at image build time and record them in a wheel manifest, as the [Harbor fork chain](../architectures/harbor-fork-chain.md) describes.

## Validation Script CLI Usage

```bash
# Offline checks only (80 of 100 points)
uv run python scripts/validate_beast_wheel.py /path/to/harbor_rewardkit-*.whl

# Add one authenticated AGY call (100 of 100 points) and a JSON report
uv run python scripts/validate_beast_wheel.py /path/to/harbor_rewardkit-*.whl \
  --live-agy-model gemini-3.7-flash-low \
  --live-agy-effort low \
  --json
```

Other flags are `--live-agy-timeout` and `--install-timeout`, both 180 s by default. `--live-agy-effort` (`low`, `medium` or `high`) requires `--live-agy-model`. The live call uses the operator's AGY authentication and may use provider quota. The script executes code from the wheel, so run it only where that is acceptable.

## Capability Scoring and Coverage Model

The report (`schema_version` `beast-wheel-validation-v1`) carries two numbers:

1. **`capability_score`**: passed weight divided by executed weight, times 100.
2. **`validation_coverage`**: executed weight divided by 100, times 100.

A check that is not run adds nothing to either weight.

### Weight Breakdown Table

| Check | Weight | What it checks |
|---|---|---|
| `wheel_archive` | 5 | The archive has one `dist-info/METADATA` and its distribution name is `harbor-rewardkit` |
| `rewardkit_import` | 10 | The wheel installs with `uv pip install --target` and `rewardkit` imports |
| `judge_registry` | 15 | `agy`, `claude-code` and `codex` are registered agent backends |
| `agent_reference` | 15 | `AgentJudge` has a `reference` field |
| `agy_command` | 20 | The AGY backend builds a command with the expected flags, `--effort low` and `--model` |
| `agy_result_parser` | 15 | The AGY backend parses a structured-output result |
| `agy_live` | 20 | One authenticated AGY structured-output call returns score `yes` with reasoning; run only with `--live-agy-model` |

If the archive check fails, the later checks are `not_run` with the detail "blocked by prior failure".

## Statuses and Exit Codes

- `rejected`: an offline check failed. Exit code 2.
- `compatible`: every offline check passed and no live call passed. An offline-only run reports 100.0 capability at 80.0 coverage and exits 0. A requested live call that fails also leaves `compatible`, at 80.0 capability and 100.0 coverage, and exits 3.
- `live_validated`: the offline checks and the live call passed, at 100.0 and 100.0. Exit code 0.
