---
type: adr
title: "ADR-0053: Sequential team roles use a bundled strategy"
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

# ADR-0053: Sequential team roles use a bundled strategy

## Decision

A team launch selects the GE-owned `role-relay` strategy by name. A task supplies
ordered roles, prompt files, writable folders, durations, a verdict and fix
rounds in `team/team.json`. GE loads the strategy from its own installed package.
The runner sends each role its own prompt, and the roles exchange plans and
feedback on the existing team board. `team/` stays on the runner: a role's
sandbox gets main, which the hub seeds from Harbor's `environment/` upload.

The checker verdict counts only from the top level of a complete JSON object.
A missing file, invalid or unfinished JSON or a missing key is recorded as
missing and does not pass, so a fix round runs when one is left.

Before a role starts, the runner clears its workdir and declared hide paths in
that sandbox. It first checks the whole set. A path that is a symlink or is
reached through one, or that equals, contains or sits inside a non-root mount from the sandbox's
mount table or a harness seat folder, fails the step before anything is
cleared. Hide paths are checked again after the clone, which can check out a
committed symlink.

The trial hub accepts fast-forward Git pushes to main within each role's
declared folders. The harness's team repository already refuses
non-fast-forward pushes and deletions, and GE's hook runs the harness hook
first. The hook checks both the resulting tree and the new commits. Only the
running role may push: the runner authorizes its identity before launching it
and withdraws that after collecting its folders, so a process a finished role
left behind cannot change main.
Harbor exports that tree and runs the task's grader using its selected verifier
mode. A separate verifier runs in a separate container on the team's Batch VM.

## Alternatives considered

Loading a Python strategy from the task bundle would run dataset code on the
runner host. Keeping the strategy in GE leaves datasets in control of role data
and keeps the existing named strategies on their upstream execution path.
