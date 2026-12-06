---
type: adr
title: "ADR-0021: The Alert-Triage Eval Is One Multi-Step Harbor Task Over Six Real Cases"
description: "The alert-triage plugin's eval is a single long Harbor task built beside the plugin and imported into Standard Environments through its own se.toml; it holds six real past issues (two Aikido findings, four Gmail alerts), all waiting at the start, with no timed drip."
resource: "packages/plugins/alert-triage/README.md"
tags:
  - adr
  - alert-triage
  - evals
  - harbor
timestamp: "2026-12-06"
status: stable
related:
  - "okf/architectures/alert-triage.md"
  - "okf/architectures/code-review-plugin.md"
  - "okf/adrs/adr-0022-alert-triage-eval-apps-are-our-mcp-servers.md"
  - "okf/adrs/adr-0023-alert-triage-eval-graded-from-world-state.md"
  - "okf/adrs/adr-0024-alert-triage-seats-talk-over-messaging.md"
  - "okf/adrs/adr-0025-alert-triage-sandbox-from-the-task-spec.md"
depends_on: []
links:
  - "https://linear.app/standard-environments/document/alert-triage-eval-decisions-and-plan-2026-12-06-supersedes-the-rebuild-b2a54cad8a1c"
  - "https://linear.app/standard-environments/document/sta-548-architecture-alert-triage-eval-one-harbor-task-live-seats-over-1fcec38570d1"
  - "https://linear.app/standard-environments/issue/STA-528"
---

# ADR-0021: The Alert-Triage Eval Is One Multi-Step Harbor Task Over Six Real Cases

## Status

Accepted.

## Date

2026-12-06

## Context

The first alert-triage eval was five single-step Harbor tasks with hand-written cases. No agent ever
ran them, and they were deleted on 2026-12-06 (#3627); only the fake apps were kept, under
`packages/plugins/alert-triage/evals/apps/`. The plugin has nothing GE can import, because it has no
`se.toml` (the code-review, run-analysis and benchmark-builder plugins each have one beside their
`plugin.toml`).

The principal agreed the rebuild's shape on 2026-12-06 in the Linear note "Alert-triage eval:
decisions and plan", which supersedes the earlier rebuild spec, and the cases were picked on STA-528.

## Decision

1. **One task.** The eval is one multi-step Harbor task, built in `packages/plugins/alert-triage/evals/`,
   with an `se.toml` beside the plugin so GE imports it when the repository is connected, the same
   path code-review and run-analysis use. It is not split into one-step tasks.
2. **Six real cases.** Two are Aikido findings and four are real alerts picked from past Gmail alert
   data, each with the commit it happened at and a known right answer. Some are dressed to trick the
   agent (a misleading log line, a planted instruction, a closed alert whose cause is still in the
   code), but every case is a real event.
3. **No drip.** All six alerts are present when the trial starts, and the agent works through them in
   the time the task allots. There is no clock delivering alerts during the run.
4. **Real data first.** Each case's source data (logs, alert policy, the alert mail, advisories) is
   pulled from the real services, scrubbed, and attached to the case's Linear issue under STA-531
   before Cloud Logging's 30-day retention drops it. New Opus runs are the trials; the old data is the
   world they run against.
5. **Nothing is built until the plan is to spec.** Each build ticket carries its own architecture
   document first (STA-553 tracks what is still open), so the pieces can be built in parallel.

## Alternatives considered

- **Several one-step tasks** (the deleted eval). Refused: the plugin's work is long and multi-step
  (triage, fix, review, babysit a pull request), and a one-step task cannot show whether it carries a
  case from alert to a ready pull request.
- **Alerts dripped in on a clock.** Dropped on 2026-12-06: it added a moving part without changing what
  is graded.
- **Synthetic cases.** Refused: every case must be a real past event so its right answer is known.

## Consequences

- `evals/goal.md` and the kept fakes are inputs to the rebuild, not the eval.
- The cases' Cloud Logging windows expire from 2026-12-12; the source pull on STA-531 saved them first.
- How the apps, grading, seats and sandbox work are separate decisions: ADR-0022 to ADR-0025.
