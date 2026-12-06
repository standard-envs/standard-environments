---
type: adr
title: "ADR-0023: The Alert-Triage Eval Is Graded From World State With Tiered Rubrics"
description: "The alert-triage eval's grader reads only the state the apps hold when the run ends, never the agent's own account; each case has a tiered rubric scored item by item as met, half or not met, by an LLM judge comparing the world against a golden for that case."
resource: "packages/plugins/alert-triage/evals/goal.md"
tags:
  - adr
  - alert-triage
  - evals
  - grading
timestamp: "2026-12-06"
status: stable
related:
  - "okf/architectures/alert-triage.md"
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
  - "okf/adrs/adr-0021-alert-triage-eval-one-multi-step-task.md"
  - "okf/adrs/adr-0022-alert-triage-eval-apps-are-our-mcp-servers.md"
depends_on: []
links:
  - "https://linear.app/standard-environments/document/alert-triage-eval-decisions-and-plan-2026-12-06-supersedes-the-rebuild-b2a54cad8a1c"
  - "https://linear.app/standard-environments/issue/STA-537"
---

# ADR-0023: The Alert-Triage Eval Is Graded From World State With Tiered Rubrics

## Status

Accepted.

## Date

2026-12-06

## Context

The deleted eval's verifier was never run against a real agent. An agent's summary of what it did is
not evidence: it can claim a pull request is ready when review threads are still open. A single pass or
fail score also hides what to tune. The principal commented on the grader in the Linear decisions note
on 2026-12-06: "If the grader does something right and something's wrong, it should get half score. It
should be tiered so we know what to fine-tune".

## Decision

1. **World state only.** The grader reads what the apps hold when the run ends (the diff, the pull
   request and its threads, checks, Gmail labels, Slack messages, the message log), never what the
   agent says it did. The end state each case should reach comes from `evals/goal.md`, revised for the
   rebuild.
2. **Tiered rubric per case.** Each case has a rubric of roughly 10 to 20 items in tiers. Each item
   scores met, half (partly right) or not met, and the result is reported per item and per tier, so a
   run that scores 18 of 20 shows which two items to tune in the model or the prompts.
3. **LLM judge against a golden.** An LLM judge scores the rubric from that world-state evidence,
   comparing it against a golden for the case. The golden is the real merged fix where a finished one
   exists; otherwise it is a real Opus run in Claude Code, hooked and logged, that took the case from
   alert to solved. A golden is never written by hand.
4. **Deterministic checks first.** Facts code can read exactly (a label, an open thread, a pushed
   branch) are checked by code before the judge runs.

## Alternatives considered

- **Pass or fail per case.** Refused: it does not say what to tune.
- **A judge reading the agent's transcript or final answer** (as most MiMo rewards do). Refused: it
  grades the agent's claims, not the result.
- **Hand-written goldens.** Refused: a golden must come from a real finished fix or a real run.

## Consequences

- The world state reaches the grader as the run's declared artifact, under the two-VM rule of ADR-0004
  (the grader's VM sees only declared files). Since 2026-12-07 ADR-0004 also lets a team run grade in
  place on the agent VM; which of the two this eval uses is open under ADR-0025.
- The judge's model, prompt, calibration against the goldens and cost per trial are designed on STA-537,
  and the judge is run on real material before it is trusted.
- `evals/goal.md` still names a needs-you ending; ADR-0024 removes it, so the rubrics drop it.
