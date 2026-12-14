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
  - "services/api/migrations/versions/20261214_vm_transfer_and_stripe.py"
  - "services/api/src/ge_api/db/tables/compute_usage.py"
  - "services/api/src/ge_api/db/tables/stripe_billing.py"
  - "packages/ge-core/src/ge_core/adapters/gcs_storage.py"
  - "packages/ge-core/src/ge_core/adapters/local_runner.py"
  - "packages/ge-core/src/ge_core/adapters/local_storage.py"
  - "packages/ge-core/src/ge_core/gcp_batch/registry.py"
  - "packages/ge-core/src/ge_core/gcp_batch/runner.py"
  - "packages/ge-core/src/ge_core/gcp_batch/usage.py"
  - "packages/ge-core/src/ge_core/harbor/image_build.py"
  - "packages/ge-core/src/ge_core/metering/pricing.py"
  - "packages/ge-core/src/ge_core/metering/charges.py"
  - "packages/ge-core/src/ge_core/adapters/price_catalog.py"
  - "packages/ge-core/src/ge_core/models/market.py"
  - "services/worker/src/ge_worker/billing_sync.py"
  - "services/worker/src/ge_worker/metering.py"
  - "services/worker/src/ge_worker/service.py"
  - "services/api/src/ge_api/services/transfer_metering.py"
  - "services/api/src/ge_api/services/local_transfer.py"
  - "services/api/src/ge_api/services/compute_charges.py"
  - "services/api/src/ge_api/services/compute_usage.py"
  - "services/api/src/ge_api/services/compute_usage_projection.py"
  - "services/api/src/ge_api/services/compute_usage_stored.py"
  - "web/src/lib/compute-feature-label.ts"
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
  - "okf/adrs/adr-0047-stripe-usage-meter-delivery.md"
  - "okf/architectures/compute-usage-metering.md"
links:
  - "https://linear.app/standard-environments/issue/STA-957"
  - "https://linear.app/standard-environments/issue/STA-960"
  - "https://linear.app/standard-environments/issue/STA-922"
  - "https://linear.app/standard-environments/issue/STA-66"
  - "https://linear.app/standard-environments/issue/STA-958"
---

# ADR-0048: Per-User Transfer Metering, Watermarks, and Charges Projection

## Status

Accepted for [STA-957](https://linear.app/standard-environments/issue/STA-957) (Transfer Metering PR 1 of 3), extended by [STA-958](https://linear.app/standard-environments/issue/STA-958) (PR 2: local transfer metering and prepaid download gate) and [STA-960](https://linear.app/standard-environments/issue/STA-960) (PR 3: Batch VM transfer measurement and Stripe transfer meter delivery), amending [ADR-0019](adr-0019-public-address-in-the-run-charge.md) Decision 5 per the principal's 2026-12-13 ruling on [STA-66](https://linear.app/standard-environments/issue/STA-66) (*"NAT pulls we def have to chartge for cause they be pushing and pulling from local"*).

## Context

`ADR-0019` Decision 5 kept local pulls and outbound egress inside the 1.25× compute markup. On 2026-12-13, the principal reversed that decision so pulls and outbound transfer are metered and charged per account/organization at GCP list price × `compute_markups`.

Two constraints govern the design:

1. **Sub-cent rounding:** At `$0.12/GiB × 1.25 = $0.15/GiB` (`150,000` micro-dollars/GiB), every pull under `34.13 MiB` rounds to `$0.00` under per-event whole-cent rounding (100% revenue leakage), while ceiling to 1 cent per pull would overcharge tiny pulls by >1,000×.
2. **ADR-0020 & Code rules 10/13:** Accounts never see cost, markup, or per-GiB rates; no polling timer or cross-request in-memory aggregation is permitted.

## Decision

1. **Append-only `transfer_usage_events` table.** Protected by `compute_usage_append_only()` (`UPDATE`/`DELETE` refused), holding soft references (`user_id`, `organization_id`, `subject_kind`, `subject_id`), exact `bytes`, and exact `Numeric` micro-dollar columns (`cost_micros_per_gib`, `charge_micros_per_gib`, `cost_micros`, `charge_micros`), plus optional unique `event_key` for idempotency. An `AFTER INSERT` statement trigger appends affected Pacific `YYYY-MM` months into `compute_usage_view_asks` (waking `queue:compute-usage`).
2. **Exact sub-cent ledger accumulation (`transfer_ledger_watermarks` + `transfer_charge`).** For enrolled organizations (`organizations.charges_from IS NOT NULL AND occurred_at >= charges_from`, [ADR-0039](adr-0039-compute-charges-post-to-ledger.md)), `record_transfer_event` atomically upserts/locks `transfer_ledger_watermarks(organization_id)` via `INSERT ... ON CONFLICT (organization_id) DO UPDATE ... RETURNING unposted_micros` in the event's transaction. Whenever `unposted_micros >= 10,000`, it subtracts whole cents and posts one `LedgerEntry(kind='transfer_charge', debit_account='organization:<id>', credit_account='platform:transfer', transaction_id=event_id, ref_type='transfer_usage_event', ref_id=event_id)`. Because `trg_ledger_entries_balance` ([ADR-0043](adr-0043-organization-balance-and-grants.md)) is `DEFERRABLE INITIALLY DEFERRED`, lock order is strictly `transfer_ledger_watermarks(org_id)` -> (at commit) `organization_billing(org_id)`, eliminating deadlocks with concurrent transfers and compute closes.
3. **Unified pricing registry (`TRANSFER_SKU`) & catalog/export sync.** `packages/ge-core/src/ge_core/metering/pricing.py` defines `TRANSFER_SKU` (`api_egress`, `gcs_internet_egress`, `gcs_inter_region_na`, `ar_inter_region_us`, `cloud_nat_processing`, and `$0` `ingress`). `prices_sku()` accepts transfer SKUs while `part_of()` leaves them `other` so `RUN_COMPUTE` pool allocation is untouched. `CATALOG_SERVICES` adds Cloud Storage (`95FF-2EF5-5EA1`) beside Compute Engine (`6F81-5844-456A`) and Cloud Run (`152E-C115-5142`), and `billing_sync._refresh_prices` learns transfer SKU prices from `compute_bill_lines` as fallback (converting `byte`, `gigabyte`, and `gibibyte` units to micro-dollars per GiB). Local pushes remain `$0` transfer charge (free GCP ingress); Cloud SQL remains in the markup.
4. **Shared ASGI metering wrappers (`MeteredStreamingResponse`, `MeteredResponse`).** Count exact transmitted body bytes after ASGI `send` on non-`HEAD` 2xx responses and record one event in `finally:` under `anyio.CancelScope(shield=True)` with a fresh pooled session, logging DB errors fail-open so metering never breaks downloads.
5. **ADR-0020-safe `Settings → Charges` projection & `VIEWS_VERSION = 5`.** `sync_charges` groups user-paid non-ingress transfer events by `(month, organization_id, user_id, feature)`, sums exact `charge_micros`, rounds half-up to whole cents (`transfer_charge_cents`), and writes one `subject_kind='transfer_month'`, `subject_id=month` row in `compute_charges` while merging into `compute_charge_totals` (zero new columns, zero cost/rate exposure). `compute_usage_month_views` bumps `VIEWS_VERSION` from 4 to 5, adding an owner-only `transfer` reconciliation summary (estimated cost vs charged vs billed egress/NAT lines outside `RUN_COMPUTE`) without altering `month_lines` or `compute_month_closes`.
6. **Local transfers ([STA-958](https://linear.app/standard-environments/issue/STA-958)).** The API meters task archives, harness and MCP source archives and raw source files, trial files and reports, and saved Task QA trace attachments. The prepaid launch credit check returns the exact organization charged for bytes sent. HEAD, GitHub redirects, inline previews and platform admin diagnostics have no local transfer charge.
7. **Upload volume.** Task and trace session finalization record the verified size of needed files once per session. Multipart bundle uploads record the compressed bundle part, and harness and skill overlay uploads record the compressed request body. Ingress costs and charges are zero. The owner reconciliation includes ingress volume.
8. **Batch VM transfer measurement & Stripe meter delivery ([STA-960](https://linear.app/standard-environments/issue/STA-960)).** `PhaseUsage` (`usage.json`) and `compute_usage_measurements` add four nullable `BigInteger` columns (`cas_read_bytes`, `registry_pull_bytes`, `net_rx_bytes`, `net_tx_bytes`, each `>= 0`, added with `NOT VALID` + `VALIDATE CONSTRAINT` in an autocommit block alongside the `stripe_usage_deliveries` XOR check, with `uq_stripe_usage_deliveries_transfer_event_id` built via `CREATE UNIQUE INDEX CONCURRENTLY` + `ADD CONSTRAINT ... UNIQUE USING INDEX` in the same autocommit block), and `PhaseUsage` also carries nullable `registry_pull_bytes_by_region` (`dict[str, int]`); `net_rx_bytes` and `net_tx_bytes` are stored strictly as raw host NIC telemetry (Cloud NAT metering is deferred to [STA-961](https://linear.app/standard-environments/issue/STA-961), which separates Private Google Access from NAT via Terraform `private.googleapis.com` DNS; production runs `external_ip=true`). The in-VM Batch runner (`ge_core.gcp_batch.runner`) records exact CAS download bytes from `GcsStorage`/`LocalFileStorage.bytes_read`, actual transferred Artifact Registry wire rx bytes per source region (`registry_pull_bytes_by_region`, summed into `registry_pull_bytes`) by bracketing each `stage_images` `docker pull --quiet` and fail-open pre-pull of active-role direct digest-pinned `*-docker.pkg.dev` task/Compose `(ref, platform)` targets (restricting split `AGENT` runs with `verifier.disable=True` to `environment` roles, resolving Compose `${VAR:-default}` / `${VAR:+alt}` interpolation via `LocalHarborRunner.compose_interpolation_env` — Harbor's Docker-client allowlist + reviewed `JOB_ENV_SELECTOR_NAMES` + container limits + `environment`-section task secrets + `SERVICE_CHANNEL_NAMES` judge slice plus per-task `task.toml` `[environment.env]`, never ambient `os.environ` such as `GE_RUNNER_IMAGE` and replacing sensitive/credential values with a non-empty `"1"` sentinel so no secret ever enters `docker pull` argv or logs — across `services.*.image`, `services.*.platform`, and `volumes` `{type: image, source: ...}` mounts, skipping `pull_policy in {"never", "build"}` and non-empty `profiles`, passing `--platform` when declared, reading only Harbor's executed `docker-compose.yaml` (`EXECUTED_COMPOSE_FILE`, never unused `docker-compose.yml` sibling files), preserving partial NIC rx bytes when a pre-pull fails, restricting on-demand source-build host pre-pulls to Compose `type: image` volume mounts so builder-managed service images are never double-pulled, and diffing post-Harbor platform-aware `(repo@digest, platform)` `local_repo_digests` against pre-Harbor digests so only actually completed platform pulls are metered) with `/proc/net/dev` rx deltas (falling back only for: (a) source-build dependencies recorded per independent builder `image-build-*.jsonl` in first-observed transfer order via `pulled_targets`, `pulled_refs`, per-ref `pulled_ref_platforms`, and per-target `pulled_ref_blobs` (completed `(ref, platform)` pulls from `TaskImageBuilder.command`'s pre-1 MiB `_BuildPullTracker`, scoped to the active role/recipe's approved dependencies, matching each BuildKit step to its header platform or exact Dockerfile `(stage, ref)` platform via `image_sources.dockerfile_stage_platforms` with BuildKit automatic platform ARGs (`BUILDPLATFORM`/`TARGETPLATFORM` et al.), full `ARG` + recipe `args` expansion, and explicit-alias precedence over generated `stage-<idx>` keys, parsing BuildKit fetch headers with strict full-ref equality, exact context alias, and unique-digest fallback (attributing platformless external Dockerfile syntax frontend fetches to the builder `host_platform()` independently of `--platform` and `FROM` stages) and requiring observed layer transfer before `DONE`, never declared-only recipe lists or `RUN` echoes, measured in one per-builder `targets=[(ref, platform), ...]` resolver call with `cached_diff_ids=()`, tracked by cache identity (independent of host Docker `staged_images` / `measured_pull_targets` so sidecar-equal source dependencies are metered per builder), preserved transfer order + per-target `transferred_blobs` attribution with `_parse_platform` canonicalization (`amd64/v1`, `arm64/v8`, `arm/v7`) so shared layers deduplicate across all platforms of one builder and credit the supplying region without wildcarding higher variants, summed across builders) and per-`(ref, platform)` `partial_pull_blobs_by_platform` / `partial_pull_bytes_by_platform` / `partial_pull_bytes` (actual BuildKit transferred bytes for cancelled partial pulls, deduplicated by blob digest across all platforms within one builder retaining the max observation per shared partial blob and excluding blobs already downloaded by completed pulls or counted by completed manifests in that builder, summed across builders), or (b) runtime `lock.json` refs and newly pulled direct AR digests confirmed in the post-Harbor local Docker image store via `RegistryImageResolver.compressed_layer_bytes_by_region` with per-phase host Docker `RootFS.Layers` diff-ID reconciliation (returning `None` as unknown transfer usage when a nonempty `cached_diff_ids` baseline cannot be reconciled against manifest config `diff_ids`, never billing cached layers as uncached) and shared `host_seen_blobs` (`exclude_blobs` / `seen_blobs_out`) deduplication across host fallback groups (excluding pre-Harbor cached layers for clean Harbor pulls while reconciling failed-prepull completions against the baseline minus layers cached by failed pre-pulls before subtracting prior failed pre-pull rx bytes once) and capped by remaining host NIC rx bytes, excluding host-pulled `runner_image`; `registry_region_for` normalizes numeric default HTTPS ports (`:443`, `:0443`, ...) while `RegistryImageResolver._bearer` enforces strict no-port `^[a-z0-9]+(?:-[a-z0-9]+)*-docker\.pkg\.dev$` host validation plus parsed `httpx.URL(url).host` verification before attaching any Bearer credential), and raw host `/proc/net/dev` start/end deltas excluding `lo`, `docker*`, `br-*`, and `veth*`. On winning `Payer.USER` closes (and once on the conflict path when late usage inserts the attempt's first `compute_usage_measurements` row after a `usage=None` final close, using the committed close's `payer` and `ended_at`), `record_close` uses `VmTransferContext` (deriving `cas_region` from `StorageSettings.region` or `GcsStorage.location` before falling back to `GcpBatchSettings.region`, plus `cas_data_locations` from `StorageSettings.data_locations` or `GcsStorage.data_locations` for configurable dual-regions; `GcsStorage._validate_bucket` retries transient `bucket.reload()` errors and sets `placement_known=False` if reload is denied/fails so multi-region or unset settings without explicit `data_locations` withhold inter-region CAS charges instead of falsely billing exempt dual-region member reads; `GcpBatchRunner._adopt` persists launch-time `cas_region`, `cas_data_locations`, and `cas_placement_known` on `PhaseRecord` / `PhaseEnding` so late closes classify reads against the bucket placement active when the attempt launched, falling back to live settings only on legacy handles) atomically alongside `_record_estimate` and `_record_charge` — isolated from finished jobs by `close_job_attempts`'s savepoint (which retains `usage_close_pending = True` for `close_terminal_attempts` to retry durably) and `JobUsageMeter.ended`'s rollback — to emit idempotent `vm_transfer` events (`occurred_at = ended_at`, `event_key = vm:{attempt_id}:{transfer_kind}`) for inter-region CAS (1:1 `TransferKind`s across all 6 within-zone GCS inter-region SKUs and all 28 cross-zone GCS pair SKUs via `GCS_ZONE_PAIR_KIND` over the 8 GCS zones NA/EU/Asia/Indonesia/Oceania/LatAm/ME/Africa, matching Google's live `Network Data Transfer GCP Inter Region within/between ...`, `Network Data Transfer GCP Multi-region within ...`, and legacy `GCP Storage Data Transfer between ...` SKU descriptions normalized to `global` and preserving `ctx.cas_region` on each non-NA leg, exempting exact single-region, configurable dual-region `cas_data_locations`, and predefined GCS dual-region `nam4`/`eur4`/`eur5`/`eur7`/`eur8`/`asia1` members — NOT plain multi-region `us`/`eu`/`asia` per GCS pricing) and inter-region AR (1:1 `TransferKind`s across all 8 live Artifact Registry inter-region egress SKUs: `ar_inter_region_us`/`eu`/`asia`/`me`, `ar_inter_continental_oceania`, `ar_inter_continental_africa`, `ar_inter_continental_me`, and `ar_inter_continental` matching `Artifact Registry Network Inter Region Egress Intercontinental (Excl Oceania)` so Oceania/Africa/ME and non-Oceania routes price independently without prefix shadowing, normalized to `global` and preserving `src_region` on each non-NA leg, classifying each source region in `registry_pull_bytes_by_region` independently against `attempt.region` with multi-region `us`/`europe`/`asia` scope matching, falling back to `ctx.registry_region` for legacy payloads). In `transfer_metering._accumulate_and_post_ledger`, whole-cent `transfer_charge` ledger postings also atomically enqueue `StripeUsageDelivery(attempt_id=None, transfer_event_id=event_id, identifier=ge:transfer:{event_id}, event_occurred_at=min(occurred_at, now))` and send `queue:stripe-usage` when `stripe_usage_from` covers `occurred_at` ([ADR-0047](adr-0047-stripe-usage-meter-delivery.md)); any sub-cent watermark remainder accumulated before `stripe_usage_from` rides into the first post-`stripe_usage_from` whole-cent debit.

Local routes select a feature and subject from `LocalTransfer`, using the transfer
table's existing classifications. Harness and skill uploads use `task_push`.
Trace ingress is keyed to its upload session and uses the organization admitted for
conversion. Saved conversation attachments use
the conversation ID as their `attempt` subject, and analysis reports use the trial ID.

## Consequences

- Sub-cent pulls never leak revenue and never overcharge; an enrolled organization's prepaid balance tracks exact accrued transfer charges within `< 1¢` in real time.
- Existing `Settings → Charges` tables and Zero queries need zero schema changes; `computeFeatureLabel` displays `Task pulls`, `Harness pulls`, `MCP pulls`, `Artifact downloads`, and `VM transfer`.
- PR 1 (`STA-957`) ships schema, pricing, recorder, ASGI wrappers, and projections; PR 2 (`STA-958`) wires local pull/download metering, upload telemetry, and prepaid balance gating; PR 3 (`STA-960`) wires Batch VM inter-region CAS/Artifact Registry metering, raw VM NIC telemetry, and Stripe Billing Meter delivery for whole-cent `transfer_charge` entries (per-VM Cloud NAT metering deferred to `STA-961`).
