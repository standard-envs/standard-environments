---
type: adr
title: "ADR-0048: Per-User Transfer Metering, Watermarks, and Charges Projection"
description: "Record per-user transfer events in exact micro-dollars, settle whole-cent debits via per-organization ledger watermarks, and project monthly transfer charges into Settings → Charges without exposing cost or rates."
resource: "services/api/src/ge_api/services/transfer_metering.py"
tags:
  - adr
  - billing
  - compute-usage
  - ledger
  - organizations
timestamp: "2026-12-14T02:00:00Z"
status: stable
sources:
  - "services/api/migrations/versions/20261214_transfer_metering.py"
  - "services/api/src/ge_api/db/tables/compute_usage.py"
  - "packages/ge-core/src/ge_core/metering/transfer.py"
  - "packages/ge-core/src/ge_core/metering/pricing.py"
  - "packages/ge-core/src/ge_core/models/market.py"
  - "services/api/src/ge_api/services/transfer_accounting.py"
  - "services/api/src/ge_api/services/transfer_metering.py"
  - "services/api/src/ge_api/services/local_transfer.py"
related:
  - "okf/adrs/adr-0019-public-address-in-the-run-charge.md"
  - "okf/adrs/adr-0020-accounts-see-charges-not-cost.md"
  - "okf/adrs/adr-0039-compute-charges-post-to-ledger.md"
  - "okf/adrs/adr-0043-organization-balance-and-grants.md"
  - "okf/adrs/adr-0047-stripe-usage-meter-delivery.md"
  - "okf/architectures/compute-usage-metering.md"
depends_on:
  - "okf/adrs/adr-0019-public-address-in-the-run-charge.md"
  - "okf/adrs/adr-0020-accounts-see-charges-not-cost.md"
  - "okf/adrs/adr-0039-compute-charges-post-to-ledger.md"
  - "okf/architectures/compute-usage-metering.md"
links:
  - "https://linear.app/standard-environments/issue/STA-957"
  - "https://linear.app/standard-environments/issue/STA-922"
  - "https://linear.app/standard-environments/issue/STA-66"
  - "https://linear.app/standard-environments/issue/STA-958"
---

# ADR-0048: Per-User Transfer Metering, Watermarks, and Charges Projection

## Status

Accepted for [STA-957](https://linear.app/standard-environments/issue/STA-957) (Transfer Metering PR 1 of 3), amending [ADR-0019](adr-0019-public-address-in-the-run-charge.md) Decision 5 per the principal's 2026-12-13 ruling on [STA-66](https://linear.app/standard-environments/issue/STA-66) (*"NAT pulls we def have to chartge for cause they be pushing and pulling from local"*). Route wiring (PR 2) and Batch VM measurements (PR 3) follow in separate PRs.

## Context

`ADR-0019` Decision 5 kept local pulls and outbound egress inside the 1.25× compute markup. On 2026-12-13, the principal reversed that decision so pulls and outbound transfer are metered and charged per account/organization at GCP list price × `compute_markups`.

Two constraints govern the design:

1. **Sub-cent rounding:** At `$0.12/GiB × 1.25 = $0.15/GiB` (`150,000` micro-dollars/GiB), every pull under `34.13 MiB` rounds to `$0.00` under per-event whole-cent rounding (100% revenue leakage), while ceiling to 1 cent per pull would overcharge tiny pulls by >1,000×.
2. **ADR-0020 & Code rules 10/13:** Accounts never see cost, markup, or per-GiB rates; no polling timer or cross-request in-memory aggregation is permitted.

## Decision

`record_transfer_event` accepts the byte count and attribution from the adapter.
A deployment can register a `TransferAccounting` writer (STA-1050,
[ADR-0062](adr-0062-public-core-private-hosted-boundary.md)). The writer must
preserve the payer and event key, price on the Pacific event date and settle
in the caller's transaction. The event and settlement steps below are that
writer's. Since STA-1061 slice 1.6, without a writer the recorder inserts the
event with its bytes and attribution only: the four cost and charge columns stay
NULL, ingress included, and no watermark, ledger entry or delivery is written.
Since slice 1.8 the projection in decision 5 belongs to a build that keeps stored views; this
repository has no `sync_charges` and no month document. Since slice 1.11 the pricing registry in
decision 3 is code of a build that prices usage; `TransferKind` stays here. Since slice 1.16
that build also maps `transfer_ledger_watermarks` and `ledger_entries`; this repository maps
only `transfer_usage_events`.

1. **Append-only `transfer_usage_events` table.** Protected by `compute_usage_append_only()` (`UPDATE`/`DELETE` refused), holding soft references (`user_id`, `organization_id`, `subject_kind`, `subject_id`), exact `bytes`, and exact `Numeric` micro-dollar columns (`cost_micros_per_gib`, `charge_micros_per_gib`, `cost_micros`, `charge_micros`), plus optional unique `event_key` for idempotency. An `AFTER INSERT` statement trigger appends affected Pacific `YYYY-MM` months into `compute_usage_view_asks` (waking `queue:compute-usage`).
2. **Exact sub-cent ledger accumulation (`transfer_ledger_watermarks` + `transfer_charge`).** For enrolled organizations (`organizations.charges_from IS NOT NULL AND occurred_at >= charges_from`, [ADR-0039](adr-0039-compute-charges-post-to-ledger.md)), the writer atomically upserts/locks `transfer_ledger_watermarks(organization_id)` via `INSERT ... ON CONFLICT (organization_id) DO UPDATE ... RETURNING unposted_micros` in the event's transaction. Whenever `unposted_micros >= 10,000`, it subtracts whole cents and posts one `LedgerEntry(kind='transfer_charge', debit_account='organization:<id>', credit_account='platform:transfer', transaction_id=event_id, ref_type='transfer_usage_event', ref_id=event_id)`. For that posted whole-cent debit, when `organizations.stripe_usage_from` also covers `occurred_at`, the same transaction inserts a `stripe_usage_deliveries` row (`attempt_id = NULL`, `transfer_event_id = event_id`, `identifier = ge:transfer:{event_id}`) and sends `queue:stripe-usage` ([ADR-0047](adr-0047-stripe-usage-meter-delivery.md)). Because `trg_ledger_entries_balance` ([ADR-0043](adr-0043-organization-balance-and-grants.md)) is `DEFERRABLE INITIALLY DEFERRED`, lock order is strictly `transfer_ledger_watermarks(org_id)` -> (at commit) `organization_billing(org_id)`, eliminating deadlocks with concurrent transfers and compute closes.
3. **Unified pricing registry (`TRANSFER_SKU`) & catalog/export sync.** `ge_core.metering.transfer` defines `TransferKind`. The registry defines SKU prefixes for API egress, Cloud Storage internet and inter-region routes, Artifact Registry inter-region routes and Cloud NAT. Ingress has no SKU and costs zero. Route prices are selected only from SKUs classified to that kind; unknown or unpriced routes remain unpriced. `prices_sku()` accepts transfer SKUs while `part_of()` leaves them `other` so `RUN_COMPUTE` pool allocation is untouched. `CATALOG_SERVICES` includes Cloud Storage (`95FF-2EF5-5EA1`), Artifact Registry (`149C-F9EC-3994`) and Networking (`E505-1604-58F8`) beside Compute Engine and Cloud Run; Cloud NAT processing uses global scope for the verified `Networking Cloud Nat Data Processing` prefix and legacy `NAT Gateway: Data processing charge` alias while other NAT SKUs stay unpriced, and the bill import (in the build that has a billing pass, not here, since STA-1061 slice 1.10) learns transfer SKU prices from `compute_bill_lines` as fallback (converting `byte`, `gigabyte`, and `gibibyte` units to micro-dollars per GiB). Local pushes remain `$0` transfer charge (free GCP ingress); Cloud SQL remains in the markup.
4. **Shared ASGI metering wrappers (`MeteredStreamingResponse`, `MeteredResponse`).** Count exact transmitted body bytes after ASGI `send` on non-`HEAD` 2xx responses and record one event in `finally:` under `anyio.CancelScope(shield=True)` with a fresh pooled session, logging DB errors fail-open so metering never breaks downloads.
5. **ADR-0020-safe `Settings → Charges` projection & `VIEWS_VERSION = 6`.** `sync_charges` groups user-paid non-ingress transfer events by `(month, organization_id, user_id, feature)`, sums exact `charge_micros`, rounds half-up to whole cents (`transfer_charge_cents`), and writes one `subject_kind='transfer_month'`, `subject_id=month` row in `compute_charges` while merging into `compute_charge_totals` (zero new columns, zero cost/rate exposure). `compute_usage_month_views` raised `VIEWS_VERSION` from 4 to 5 in STA-957, adding an owner-only `transfer` reconciliation summary (estimated cost vs charged vs billed egress/NAT lines outside `RUN_COMPUTE`) without altering `month_lines` or `compute_month_closes`; STA-993 raised it from 5 to 6 so stored owner month views recompute the Cloud NAT processing billed reconciliation, and the shared attempt projection version moves with the same constant.

6. **Local transfers ([STA-958](https://linear.app/standard-environments/issue/STA-958)).** The API meters task archives, harness and MCP source archives and raw source files, trial files and reports, saved Task QA trace attachments, and saved workflow manifests and ATIF files. The prepaid launch credit check returns the exact organization charged for bytes sent. HEAD, GitHub redirects, inline previews and platform admin diagnostics have no local transfer charge.
7. **Upload volume.** Task and trace session finalization record the verified size of needed files once per session. Multipart bundle uploads record the compressed bundle part, and harness and skill overlay uploads record the compressed request body. A live workflow session (STA-1139) sends many small batches, so its accepted request bytes add up on `trace_sessions.byte_count` and each end records what came since the last one as one `trace_push` event for the session; an event per batch would wake the usage worker on every one. `trace_sessions.metered_bytes` holds how much the ends have recorded, so a resumed session is metered in full and a repeated end records nothing; it moves only when the event was recorded, so a failed one is tried again at the next end and never fails the end itself. A session never ended records no event, and bytes after its last end wait for the next one. Ingress costs and charges are zero. The owner reconciliation includes ingress volume.

Local routes select a feature and subject from `LocalTransfer`, using the transfer
table's existing classifications. Harness and skill uploads use `task_push`.
Trace ingress is keyed to its upload session and uses the organization admitted for
conversion. Saved conversation attachments use
the conversation ID as their `attempt` subject, and analysis reports use the trial ID.

8. **Batch VM transfer evidence ([STA-998](https://linear.app/standard-environments/issue/STA-998), [STA-984](https://linear.app/standard-environments/issue/STA-984)).** A Batch phase prices only bytes it observed. CAS reads come from each storage adapter's `bytes_read`, the payload bytes it received. Artifact Registry pulls come from `RegistryImageResolver.observed_layer_bytes`, which bills a layer one image store reported fetching. The layer must match a unique full digest in its pinned, hash-checked and well-formed manifest for the exact platform, and one AR location alone must have supplied it. A manifest pulled with no index proves that platform through its hash-checked config blob. A pull with any malformed descriptor, blank platform part or ambiguous ID is withheld whole, and other pulls keep their bytes. Only a reported ID that matches exactly one layer of its pull's eligible manifest claims that layer's size, even when a different ID withholds the pull; a descriptor no pull reported claims none, and a blob with two claimed sizes is withheld. Each call takes one store's evidence for one phase and bills each layer once, at its descriptor size. Cache absence, a new local image, configuration and manifest bytes and VM interface totals never price a pull. Unavailable evidence stays unknown, a pull is zero only when its store confirmed the image was cached, and withheld evidence is listed rather than read as zero.

   On close, the worker stores the four VM-reported scalar totals (`cas_read_bytes`,
   `registry_pull_bytes`, `net_rx_bytes`, `net_tx_bytes`) on `compute_usage_measurements`
   as untrusted observations through the existing measurement path, normalizing transfer
   byte values above signed 64-bit `BIGINT` (`2**63 - 1`) to `None` so an out-of-range
   transfer byte observation cannot roll back a compute close (STA-987). It emits no
   `transfer_usage_events` or transfer charges from them: the shared Batch VM identity
   can overwrite `jobs/` objects and a privileged VM controls its own usage file (TM-27,
   [ADR-0036](adr-0036-gcp-batch-job-write-isolation.md)), so collection stays separate
   from authorization to bill. Phase counter collection is tracked in STA-988, and eval
   Batch VM transfer stays unbilled while VM-reported totals remain untrusted
   ([STA-987](https://linear.app/standard-environments/issue/STA-987); see item 9).

   BuildKit plain progress yields [layer candidates](../architectures/per-task-image-builds.md)
   with unknown delivery (STA-985, STA-1006). An ingest offset may include a
   retained prefix, and a local OCI import can commit the same digest as a
   registry pull. A builder name and an approved pin cannot establish the
   initial store state or which endpoint supplied the layer. Keep these
   observations out of measured bytes until the phase, store, complete ingest
   through commit and single supplier are independently established.

9. **Cloud monitor per-machine counter.** A cloud monitor's per-machine counter, read from outside the machine, is an accepted source for VM transfer billing; eval machines stay unbilled ([STA-987](https://linear.app/standard-environments/issue/STA-987)).

## Consequences

- Sub-cent pulls never leak revenue and never overcharge; an enrolled organization's prepaid balance tracks exact accrued transfer charges within `< 1¢` in real time.
- Existing `Settings → Charges` tables and Zero queries need zero schema changes; a build that registers the Charges or Compute usage panel labels the features `Task pulls`, `Harness pulls`, `MCP pulls`, `Artifact downloads`, and `VM transfer`.
- Batch VM measurements are covered by Transfer Metering PR 3.
