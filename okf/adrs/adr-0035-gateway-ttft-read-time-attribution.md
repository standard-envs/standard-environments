---
type: adr
title: "ADR-0035: Gateway Time to First Token by Read-Time Trial Attribution"
description: "A gateway-routed job's calls reach a trial by its agent window and session when the drain reads them, with no per-trial key or header."
resource: "services/api/src/ge_api/services/gateway_ttft.py"
tags: [adr, gateway, analyze-board, metrics]
timestamp: "2026-12-11"
status: stable
sources:
  - "services/api/src/ge_api/services/gateway_ttft.py"
  - "services/api/migrations/versions/20261212_gateway_call_ttft.py"
  - "services/api/src/ge_api/services/metric_registry.py"
  - "services/api/src/ge_api/services/score_projection.py"
  - "packages/ge-core/src/ge_core/adapters/litellm_route_lifecycle.py"
  - "services/worker/src/ge_worker/call_record_deletion.py"
related:
  - "okf/architectures/platform-gateway.md"
  - "okf/architectures/analyze-board.md"
  - "okf/architectures/lane-contract.md"
links:
  - "https://linear.app/standard-environments/issue/STA-121"
  - "https://linear.app/standard-environments/issue/STA-940"
---

# ADR-0035: Gateway Time to First Token by Read-Time Trial Attribution

## Status

Accepted for [STA-121](https://linear.app/standard-environments/issue/STA-121) on 2026-12-11
(decision 1, option A, and decision 2, per model). Decision 3 builds no judge-model
backfill: 0 of 3,511 rows had a job judge route, and sampled stored reward files
named `judge.agent` but no `judge.model`.

## Context

The gateway records `first_token_at` on every streamed call, but a job's key is minted once per
job with no trial id (`litellm_route_lifecycle.py`). Harbor creates the trial id on the machine
after the key has gone out in the job's frozen channel (`lane-contract.md`). So a call record
names its job and, except where a client sends one, no trial. On 2026-12-11 the 84 calls of the 3
benchmark jobs that used the gateway each fell inside exactly one trial's agent window.

## Decision

The score drain attributes calls when it reads them. A routed job's successful calls to the
route's own model go to the trial they name, else to the one trial whose agent window holds the
call's start, else, where windows overlap, to its session's owner if that trial's window holds the
call. A session gets an owner only when an assigned call names a trial or starts in a unique open
window, and all assigned calls in the session agree on that trial. A
call names the route's model, or its gateway entry where the route stores one (`deployment_alias`:
a login's alias, or a self-hosted endpoint's). Any other call is left out, never guessed. The
registry stores each trial's p50 and p90 delay in milliseconds. Untimed calls can establish
or contradict session ownership. PostgreSQL assigns calls within the paired `(job_id, model)`
partial index scope and computes both exact continuous percentiles. The worker receives one
result per measured trial. Inserting an eligible record or correcting its attribution or timing
queues the job and task family for the existing score drain. The new projector's startup pass
marks trials with retained samples and missing TTFT metrics, so a job that ran before deployment
can be projected too.

## Alternatives considered

- A trial header from each agent CLI: a harbor-patches change for every installed agent, and the
  header is whatever the client sends.
- A per-trial key minted on the machine: it puts the gateway master key on the machine, which the
  lane contract rules out.

## Consequences

Every lane and harness that calls its model through the gateway gets the rows with no client or
key change. Calls made in the verifier phase or before the agent starts, failed or disconnected
calls, judge calls and calls to other models (a harness's background model included) do not count.
Job keys carry no trial id, so a session needs a call in a unique open window to gain an owner unless
the client names a trial. In concurrent attempts or targets in one job, such as pass@k or multi-target
run groups, an attempt whose whole agent window overlaps sibling windows can have all its calls left
unplaced even with a session header. On 2026-12-13 the principal chose to document this limit and
observe overlap in the live two-round concurrent check, rather than add per-trial keys or headers.

Each score rebuild that covers the trial computes TTFT from its remaining calls (`_metric_values`,
`score_projection.py:471`). A rebuild covers a trial when a job in its lineage changes, or when a
change names no job and the whole family is rebuilt (`project_changes`, `score_projection.py:905`).
The records go when their owner asks for deletion (`call_record_deletion.py:107`, rows deleted at
:144), or when they expire (`settle_expiry`, `call_record_deletion.py:265`) 30 days after the
record was stored (`object_created_at`, `call_record_retention.json`, #3888). A rebuild
after that computes no TTFT for the trial, and `project_family` deletes every stored metric value
the rebuild did not compute (`score_projection.py:764-775`). The trial then shows no
`ttft_p50_ms` or `ttft_p90_ms`; a trial no rebuild covers keeps its rows.
