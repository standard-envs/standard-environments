---
type: adr
title: "ADR-0048: Per-User Transfer Metering, Watermarks, and Charges Projection"
description: "Bytes sent and received are recorded once per transfer, with who and what they were for; a registered writer prices and settles them, and bytes a VM reports about itself are never billed."
resource: "services/api/src/ge_api/services/transfer_metering.py"
tags:
  - adr
  - billing
  - compute-usage
  - ledger
  - organizations
timestamp: "2026-12-24T00:00:00Z"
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

Accepted 2026-12-13 for [STA-957](https://linear.app/standard-environments/issue/STA-957),
amending [ADR-0019](adr-0019-public-address-in-the-run-charge.md), which had left transfer out of
the books. On 2026-12-24 (STA-1062) the prices, the rounding, the settlement and the monthly
projection moved out of this repository, to the build that takes payments and owns that code. This
note keeps the part that code here follows; without a registered writer an event holds its bytes
and attribution only.

## Context

Pulls and outbound transfer are metered per account and organization. Two rules bind the design:
accounts never see our cost, the markup or a rate ([ADR-0020](adr-0020-accounts-see-charges-not-cost.md)),
and no polling timer or in-memory total across requests is permitted (Code rules 10 and 13).

## Decision

`record_transfer_event` accepts the byte count and attribution from the adapter.
A deployment can register a `TransferAccounting` writer (STA-1050,
[ADR-0062](adr-0062-public-core-private-hosted-boundary.md)). The writer must
preserve the payer and event key, price on the Pacific event date and settle
in the caller's transaction. Without a writer the recorder inserts the event with its bytes and
attribution: the four cost and charge columns stay NULL, ingress included. This repository maps
`transfer_usage_events` and no other table of these.

1. **Append-only `transfer_usage_events` table.** Protected by `compute_usage_append_only()` (`UPDATE`/`DELETE` refused), holding soft references (`user_id`, `organization_id`, `subject_kind`, `subject_id`), exact `bytes`, and exact `Numeric` micro-dollar columns (`cost_micros_per_gib`, `charge_micros_per_gib`, `cost_micros`, `charge_micros`), plus optional unique `event_key` for idempotency. An `AFTER INSERT` statement trigger appends affected Pacific `YYYY-MM` months into `compute_usage_view_asks` (waking `queue:compute-usage`).
2. **Settling belongs to the writer.** It settles in the event's transaction, so an event and what
   it moved commit together.
3. **`TransferKind` names the kinds** (`ge_core.metering.transfer`). Ingress costs nothing, and a
   route no price matches stays unpriced. The price of each kind is the writer's.
4. **Shared ASGI metering wrappers (`MeteredStreamingResponse`, `MeteredResponse`).** Count exact transmitted body bytes after ASGI `send` on non-`HEAD` 2xx responses and record one event in `finally:` under `anyio.CancelScope(shield=True)` with a fresh pooled session, logging DB errors fail-open so metering never breaks downloads.
5. **Showing transfer belongs to the build that shows charges.** Nothing here sums these events.

6. **Local transfers ([STA-958](https://linear.app/standard-environments/issue/STA-958)).** The API meters task archives, harness and MCP source archives and raw source files, trial files and reports, saved Task QA trace attachments, and saved workflow manifests and ATIF files. The prepaid launch credit check returns the exact organization charged for bytes sent. HEAD, GitHub redirects, inline previews and platform admin diagnostics have no local transfer charge. An owner's download of a whole workflow (`GET /workflows/{workflow_id}/archive`, STA-1417) is not metered and asks for no credit, since it gives people their own data back.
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
   from authorization to bill. Eval
   Batch VM transfer stays unbilled while VM-reported totals remain untrusted
   ([STA-987](https://linear.app/standard-environments/issue/STA-987); see item 9).

   The runner collects the counters per phase (STA-988): CAS `bytes_read`, the host
   NIC delta from the phase's start to its `usage.json`, and one
   `observed_layer_bytes` call per image store. The Docker store gives evidence only
   when `docker info` reports the containerd snapshotter that QA-STA-988-STORE
   verified on Batch: a layer printed `Download complete` is fetched, `Already exists`
   is cached, and a line or status the runner image's pinned CLI does not print, a
   layer neither cleanly fetched nor cached, or a pull reported both up to date and
   downloaded withholds its pull. An AR image Harbor pulled itself
   is unobserved. Any withheld pull or ID, incomplete builder, unreadable store or
   unobserved pull makes the phase's registry total `None`, even beside confirmed bytes,
   so a stored total is never a partial lower bound (STA-988 ruling (a), 2026-12-21).

   BuildKit plain progress yields [layer candidates](../architectures/per-task-image-builds.md)
   with unknown delivery (STA-985, STA-1006). An ingest offset may include a
   retained prefix, and a local OCI import can commit the same digest as a
   registry pull. A builder name and an approved pin cannot establish the
   initial store state or which endpoint supplied the layer. Keep these
   observations out of measured bytes until the phase, store, complete ingest
   through commit and single supplier are independently established.

9. **Cloud monitor per-machine counter.** A cloud monitor's per-machine counter, read from outside the machine, is an accepted source for VM transfer billing; eval machines stay unbilled ([STA-987](https://linear.app/standard-environments/issue/STA-987)).

## Consequences

- A failed event is logged and never breaks the download it measured.
- Batch VM totals are stored as observations and bill nobody.
