---
type: adr
title: "ADR-0051: Gateway key run summaries"
description: "A run is the gateway's stored session within one owner's SE key; gateway_key_runs keeps each run's totals, changed in the same transaction as the call row."
resource: "services/worker/src/ge_worker/gateway_key_runs.py"
tags: [adr, gateway, call-records, zero]
status: stable
timestamp: "2026-12-15"
sources:
  - "packages/ge-core/src/ge_core/gateway_key_runs.py"
  - "services/worker/src/ge_worker/gateway_key_runs.py"
  - "services/worker/src/ge_worker/batch_events.py"
  - "services/worker/src/ge_worker/call_record_backfill.py"
  - "services/worker/src/ge_worker/call_record_deletion.py"
  - "services/api/src/ge_api/db/tables/gateway_routes.py"
  - "services/api/migrations/versions/20261206_gateway_key_runs.py"
related:
  - "okf/architectures/platform-gateway.md"
  - "okf/runbooks/worker-loop.md"
  - "okf/adrs/adr-0029-cli-live-gateway-tracing.md"
links:
  - "https://linear.app/standard-environments/issue/STA-509"
---

# ADR-0051: Gateway key run summaries

## Status
Accepted for [STA-509](https://linear.app/standard-environments/issue/STA-509), ruled in its
2026-12-06 comment `130b2248`.

## Context
Settings > API keys is to list each SE key's runs with their calls, tokens and cost, kept live.
`gateway_call_records` holds one row per call. On 2026-12-06 it held 40,573 SE calls across 8
owner/key pairs, 34,179 of them on one key. Zero cannot group rows, so the page cannot sum calls
itself without syncing every call. Every stored W3C `traceparent` then belonged to exactly one
call, so grouping by a client trace ID would have shown no runs.

## Decision
1. **A run is the gateway's stored `session`,** within one owner and SE key prefix. A call with
   no session is a run of its own, shown as "no session". The
   `traceparent` stays stored and is not used for grouping. The run id is a SHA-256 of the owner,
   key prefix and session (or the call's object name), so the summary copies neither.
2. **One summary row per run.** `gateway_key_runs` keys on `(user_id, se_key_prefix, run_id)` and
   holds the call count, prompt, completion, cache-read and cache-write tokens and cost, a known
   count beside each (an unknown value is not a zero), and the earliest start and latest end.
   `gateway_call_records.run_summary_id` names the run that has counted a call.
3. **The writer that changes a call changes its run, in the same transaction.** The index insert
   adds only the rows its `ON CONFLICT DO NOTHING` returns, so a redelivered notice adds nothing.
   Each delete (owner deletion, expiry, the creation-time backfill) subtracts the rows its
   `RETURNING` names. The legacy metadata fill moves a row's contribution under its row lock.
   A removal recomputes start and end from the remaining calls and deletes a run left with none.
4. **History through the existing backfill.** `call_record_backfill --apply` marks and counts
   unmarked SE rows in keyset batches under row locks, without reading objects. The migration
   changes no data, and no timer rebuilds the summaries.
5. **Settings reads through Zero only.** The owner's Zero query reads the summaries.
   When Zero is unavailable the panel says "unavailable", with no REST fallback and no polling.
   Separately, the [workflow API](adr-0079-live-agent-tracing.md) uses the worker's
   shared ID function to look up retained session costs for the workflow owner.

## Alternatives considered
- **A client-sent W3C trace ID:** no stored trace spans two calls, so no run would show today.
- **Calls grouped by a time gap:** a guess the stored data does not support.
- **Summing call rows on each read:** Zero has no `GROUP BY`, and a REST read would need polling
  to stay live.
- **A timer that rebuilds summaries:** Code rule 10 forbids it, and it would be stale between runs.

## Consequences
An index insert adds one summary upsert for each 500 runs its calls touch, in the same
transaction. A delete adds an upsert, a start/end recompute and an empty-run delete for each 500
runs it touches. Calls indexed by a
worker from before this change stay uncounted until the backfill runs after the new worker
replaces it.
