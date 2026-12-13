---
type: adr
title: "ADR-0042: Sequential team roles use a bundled strategy"
description: "GE runs a task's ordered team roles through a bundled, data-driven Harbor orchestration strategy."
tags: [adr, harbor, team-runner]
timestamp: "2026-12-13"
status: stable
related:
  - "okf/architectures/lane-contract.md"
  - "okf/architectures/run-submission.md"
  - "okf/architectures/two-vm-gcp-batch.md"
links:
  - "https://linear.app/standard-environments/issue/STA-893"
---

# ADR-0042: Sequential team roles use a bundled strategy

## Decision

A team launch selects the GE-owned `role-relay` strategy by name. A task supplies
ordered roles, prompt files, writable folders, durations, a verdict and fix
rounds in `team/team.json`. GE loads the strategy from its own installed package.
The runner sends each role its own prompt, and the roles exchange plans and
feedback on the existing team board.

The trial hub accepts fast-forward Git pushes to main within each role's
declared folders. The hook checks both the resulting tree and the new commits.
Harbor exports that tree and runs the task's grader using its selected verifier
mode. A separate verifier runs in a separate container on the team's Batch VM.

## Alternatives considered

Loading a Python strategy from the task bundle would run dataset code on the
runner host. Keeping the strategy in GE leaves datasets in control of role data
and keeps the existing named strategies on their upstream execution path.
