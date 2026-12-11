---
type: adr
title: "ADR-0027: CLI Live Gateway Tracing"
description: "Reuse SE API keys, GET /live/stream change wakes, and owner-scoped gateway_call_records reads for zero-polling CLI live tracing."
resource: "services/api/src/ge_api/services/gateway_calls.py"
tags:
  - adr
  - gateway
  - live-events
  - cli
  - tracing
timestamp: "2026-12-11"
status: stable
sources:
  - "services/api/src/ge_api/services/gateway_calls.py"
  - "services/api/src/ge_api/routers/gateway_calls.py"
  - "services/api/src/ge_api/services/live_changes.py"
  - "services/api/migrations/versions/20261211_gateway_call_records_live.py"
related:
  - "okf/architectures/platform-gateway.md"
  - "okf/architectures/live-events.md"
  - "okf/adrs/adr-0013-self-service-api-keys.md"
links:
  - "https://linear.app/standard-environments/issue/STA-774"
  - "https://linear.app/standard-environments/issue/STA-296"
---

# ADR-0027: CLI Live Gateway Tracing

## Status

Accepted for [STA-774](https://linear.app/standard-environments/issue/STA-774) (parent [STA-296](https://linear.app/standard-environments/issue/STA-296)).

## Context

Users authenticating with `ge-sk-` SE API keys already route inference through the platform gateway and index metadata in `gateway_call_records`, but no owner-facing reader or `ge_live_changes` trigger existed for zero-polling live tailing.

## Decision

1. **Reuse `ge-sk-` auth and `GET /live/stream`:** Add `"gateway_calls": "self"` to `LIVE_KINDS` and statement-level `AFTER INSERT`/`AFTER DELETE` triggers on `gateway_call_records` emitting `pg_notify('ge_live_changes', 'gateway_calls:' || user_id)` once per affected owner per statement.
2. **Owner-scoped REST reader with immediate deletion cutoff:** Mount `GET /settings/gateway-calls/records` and `/sessions` under `/settings/gateway-calls` (`Cache-Control: private, no-store`), scoped strictly to `principal.user_id` with no admin bypass, honoring `gateway_call_deletions` on REST reads immediately (while live streams wake when the worker deletes the rows), and omitting raw GCS `object_name` paths.
3. **Keyset ordering by `(created_at, object_name)`:** Add concurrent index `ix_gateway_call_records_user_created_object` and opaque base64url keyset cursors on index insertion time; live tailers pair `created_after` overlap windows with `call_id` deduplication so neither slow-finishing calls nor out-of-order concurrent worker commits are skipped.
4. **Metadata-only Phase 1:** Defer GCS body reads pending API `storage.objects.get` IAM and `ge_core.scrubber`; keep live gateway tracing separate from offline `se traces` and Zero-synced key-run summaries.

## Alternatives considered

- **Dedicated SSE endpoint:** Duplicates `GET /live/stream` framing, heartbeats, reconnects, and per-wake REST re-auth.
- **Cursor by `started_at`:** Skips slow-finishing calls that started before an already-indexed fast call.
- **Body reads in Phase 1:** Blocked by missing GCS read IAM and incomplete redaction.

## Consequences

Clients can tail gateway calls live with zero polling and immediate revocation on each REST read; writes to `gateway_call_records` add one B-tree index update and one per-statement `pg_notify` per distinct owner.
