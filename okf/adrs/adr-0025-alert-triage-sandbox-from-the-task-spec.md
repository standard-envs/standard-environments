---
type: adr
title: "ADR-0025: The Alert-Triage Eval's Sandbox Comes From the Task's Sandbox Spec, on Linux"
description: "The sandboxes the alert-triage seats run in are configured by the task's own sandbox spec (task.toml and its compose file, enforced by GE under the two-VM rule), run on Linux, and are proven only by a real agent trial; Docker Desktop on a Mac and oracle runs are not evidence."
tags:
  - adr
  - alert-triage
  - evals
  - sandbox
timestamp: "2026-12-06"
status: stable
related:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/lane-contract.md"
  - "okf/architectures/alert-triage.md"
  - "okf/adrs/adr-0021-alert-triage-eval-one-multi-step-task.md"
  - "okf/adrs/adr-0024-alert-triage-seats-talk-over-messaging.md"
depends_on:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
links:
  - "https://linear.app/standard-environments/issue/STA-561"
  - "https://linear.app/standard-environments/issue/STA-562"
  - "https://linear.app/standard-environments/document/sta-548-architecture-alert-triage-eval-one-harbor-task-live-seats-over-1fcec38570d1"
---

# ADR-0025: The Alert-Triage Eval's Sandbox Comes From the Task's Sandbox Spec, on Linux

## Status

Accepted for the principle. The concrete spec (the exact `task.toml` and compose file, and whether
each seat gets its own sandbox) is being written on STA-561 and STA-562 and will extend this record.

## Date

2026-12-06

## Context

A first sandbox design drew the seats around a hub container of our own and was proven only on Docker
Desktop on a Mac, by an oracle run. The principal rejected it on 2026-12-06: "this is mac and sandboxes
are linux.. the sandbox isnt a hub thing and needs to be configured by the sandbox spec". Docker Desktop
runs containers inside a Linux VM whose isolation differs from a Linux host's, and an oracle run is a
pipeline check, not an agent.

On 2026-12-07, for MAC Bench, CooperBench and TeamBench, GE gained a team runner (STA-571, #3659,
`ge_core.harbor.ge_docker_backend`). It puts each agent of a `team-agent` run in its own container on
one Batch VM, reaching only a hub, and the shared verifier grades the hub's repository and board in
place on that VM. ADR-0004 now records that exception to the two-VM split.

## Decision

1. **The task's spec configures the sandbox.** What each seat's sandbox is (image, users, network and
   egress, mounts, environment, resources, kernel floor, timer, declared artifacts) is written in the
   task's `task.toml` and compose file and enforced by GE (`okf/schemas/task-toml.md`), not designed
   around the eval's app servers.
2. **Two-VM rule.** The run keeps ADR-0004's split: agents run on one VM, the grader on a separate clean
   VM that sees only the declared artifacts, so the world state the grader reads (ADR-0023) is exported
   as a declared artifact.
3. **Linux.** Sandboxes run on Linux hosts (GCP Batch, or the Linux box GE runs trials on). Docker
   Desktop on a Mac is a convenience for reading files, not evidence of isolation.
4. **Only a real trial validates.** A claim about the sandbox counts once a real agent trial has
   exercised it; unit tests, mocks and oracle or nop runs are lint gates.

## Alternatives considered

- **A hub-centred layout of our own** (both seats as users in one container beside a hub sidecar).
  Withdrawn: it was not configured by the spec, and it was proven only on a Mac.
- **Testing isolation on Docker Desktop.** Refused as evidence, for the reason above.

## Consequences

- GE can now give each seat its own sandbox with the team runner, but that runner grades in place, not on
  a second VM as decision 2 says, and is built around a hub. Whether this eval uses it, or decision 2
  changes, is open on STA-561/562 and recorded here when agreed.
- Every secret the sandbox needs is inventoried (its own Linear issue) before the spec is final.
- No trial runs until the plugin's messaging refactor (ADR-0024) and the spec are planned.
