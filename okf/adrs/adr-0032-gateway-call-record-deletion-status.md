---
type: adr
title: "ADR-0032: Gateway Call Record Deletion Status"
description: "Settings follows the caller's durable deletion request in committed generation order."
resource: "web/src/data/api-keys-hooks.ts"
tags: [adr, gateway, settings, live-events]
timestamp: "2026-12-10"
status: stable
sources:
  - "services/api/src/ge_api/services/gateway_call_deletion.py"
  - "services/api/src/ge_api/routers/settings.py"
  - "services/zero/src/schema.ts"
  - "services/zero/src/queries.ts"
  - "web/src/data/api-keys-hooks.ts"
related:
  - "okf/architectures/platform-gateway.md"
  - "okf/architectures/zero-display-sync.md"
  - "okf/architectures/live-events.md"
links:
  - "https://linear.app/standard-environments/issue/STA-98"
---

# ADR-0032: Gateway Call Record Deletion Status

## Status

Accepted for [STA-98](https://linear.app/standard-environments/issue/STA-98) on 2026-12-10.

## Context

The worker may settle a deletion while the REST request is still returning. Two tabs can
also request deletion, and the worker can reopen a settled request when a late record arrives.
A response's arrival time does not identify its order in the database.

## Decision

GET and POST expose the durable row's generation, null before the first request. The POST
uses the generation returned by its upsert. Settings selects the greatest generation from
its authorized REST and Zero answers; an older pending or settled answer cannot replace it.
Zero publishes only the owner ID, generation and pending flag. A commit-triggered self
subject wakes the existing REST fallback when Zero cannot answer. After provider revocation,
the shared gate requires a fresh REST read even if the replica recovers; the provider stamp
keeps REST enabled for that session.

## Alternatives considered

- Use the time that a tab dispatched a request: it has no knowledge of another tab or the worker.
- Refresh REST on an interval: the update already exists as a committed row change.

## Consequences

The button disables while a deletion waits. Another tab can submit before it learns of a
request, so the existing cutoff and generation fence still govern concurrent requests.
A newer pending row can replace a completed one. The recording switch, byte deletion,
account-deletion scope and retention settings keep their existing rules.
