---
type: adr
title: "ADR-0033: Gateway Time to First Token by Read-Time Trial Attribution"
description: "A gateway-routed job's calls reach a trial by its agent window and session when the drain reads them, with no per-trial key or header."
resource: "services/api/src/ge_api/services/gateway_ttft.py"
tags: [adr, gateway, analyze-board, metrics]
timestamp: "2026-12-11"
status: stable
sources:
  - "services/api/src/ge_api/services/gateway_ttft.py"
  - "services/api/src/ge_api/services/metric_registry.py"
  - "services/api/src/ge_api/services/score_projection.py"
  - "packages/ge-core/src/ge_core/adapters/litellm_route_lifecycle.py"
related:
  - "okf/architectures/platform-gateway.md"
  - "okf/architectures/analyze-board.md"
  - "okf/architectures/lane-contract.md"
links:
  - "https://linear.app/standard-environments/issue/STA-121"
---

# ADR-0033: Gateway Time to First Token by Read-Time Trial Attribution

## Status

Accepted for [STA-121](https://linear.app/standard-environments/issue/STA-121) on 2026-12-11
(decision 1, option A, and decision 2, per model).

## Context

The gateway records `first_token_at` on every streamed call, but a job's key is minted once per
job with no trial id (`litellm_route_lifecycle.py`). Harbor creates the trial id on the machine
after the key has gone out in the job's frozen channel (`lane-contract.md`). So a call record
names its job and, except where a client sends one, no trial. On 2026-12-11 the 84 calls of the 3
benchmark jobs that used the gateway each fell inside exactly one trial's agent window.

## Decision

The score drain attributes calls when it reads them. A routed job's successful calls to the
route's own model go to the trial they name, else to the one trial whose agent window holds the
call's start, else, where windows overlap, to the trial that holds all its session's other calls. A
call names the route's model, or its gateway entry where the route stores one (`deployment_alias`:
a login's alias, or a self-hosted endpoint's). Any other call is left out, never guessed. The
registry stores each trial's p50 and p90 delay in milliseconds.

## Alternatives considered

- A trial header from each agent CLI: a harbor-patches change for every installed agent, and the
  header is whatever the client sends.
- A per-trial key minted on the machine: it puts the gateway master key on the machine, which the
  lane contract rules out.

## Consequences

Every lane and harness that calls its model through the gateway gets the rows with no client or
key change. Calls made in the verifier phase or before the agent starts, failed or disconnected
calls, judge calls and calls to other models (a harness's background model included) do not count. Two trials of one job that run
at once with no session header leave their shared calls unplaced. Until a run of two or more
concurrent trials is measured, how often that happens is unknown.
