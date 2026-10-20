---
type: architecture
title: "Zero Display Sync Pilot"
description: "Read-only task, trial, job and run-group metadata sync with Python authorization and live epoch revocation."
resource: "services/zero/src/launcher.ts"
tags:
  - architecture
  - database
  - authorization
  - display
timestamp: "2026-10-18T23:31:00Z"
status: draft
sources:
  - resource: "services/zero/src/schema.ts"
  - resource: "services/zero/src/queries.ts"
  - resource: "services/zero/src/handler.ts"
  - resource: "infra/zero/bootstrap.sql"
  - resource: "infra/control-plane/dev/zero.tf"
covers:
  - "services/api/src/ge_api/services/comparison_reads.py"
  - "services/api/src/ge_api/comparison_contracts.py"
  - "services/api/src/ge_api/services/sync_reads.py"
  - "services/api/src/ge_api/routers/sync_reads.py"
  - "services/api/src/ge_api/db/tables/comparison_reads.py"
  - "services/api/migrations/versions/20261019_comparison_reads.py"
  - "services/worker/src/ge_worker/main.py"
  - "web/src/lib/zero-comparison*"
  - "web/src/lib/comparison-query-keys.ts"
  - "web/src/components/benchmark-analyze.tsx"
  - "web/src/components/leaderboard-group-bar.tsx"
  - "web/src/app/(app)/benchmarks/custom/[id]/custom-benchmark-detail.tsx"
  - "services/zero/**"
  - "infra/zero/**"
  - "infra/control-plane/dev/zero.tf"
  - "infra/control-plane/dev/tests/zero.tftest.hcl"
related:
  - "okf/architectures/gcp-control-plane.md"
  - "okf/runbooks/main-vm.md"
depends_on:
  - "okf/architectures/gcp-control-plane.md"
implements: []
supersedes: []
stale_after: "2026-11-17T00:00:00Z"
---

# Zero Display Sync Pilot

The optional Zero service synchronizes bounded task, trial, job and run-group metadata and prepared task documents. Cloud SQL remains authoritative. All writes and large playback chunk reads use the existing API. Catalog discovery still uses REST; the client submits up to 100 visible IDs for live metadata.

The service pins Zero 1.9.0, Google's Node Cloud SQL Connector 1.12.0 and npm 10.9.8, matching the immutable Linux image's package manager. The Node launcher owns a mode-0700 Unix socket created by the connector's `startLocalProxy` adapter, then starts the query service and official cache process. This is an application-owned driver adapter: the connector authenticates Cloud SQL IAM/TLS and the launcher stops all children together. No external database proxy or direct Cloud SQL TCP connection is configured, and connector enforcement remains REQUIRED.

For postgres.js 3.4.7, all three database URIs omit the host authority, while child `PGHOST` names that socket directory, `PGPORT` selects 5432, and `PGUSER`/`PGUSERNAME` name the IAM database user. Its parser ignores a URI `host` query parameter for transport; a `localhost` URI would take precedence over `PGHOST` and attempt TCP. The focused transport regression checks the pinned driver options and connects the actual Zero socket factory to a private Unix listener.

The API enables token minting only with `GE_API_ZERO_ENABLED=true` and its own at-least-32-byte signing secret, separate from the cache admin password. `NEXT_PUBLIC_GE_ZERO_URL` is a declared web-image build argument and remains absent by default; automatic and recovery builds read the matching repository variable to preserve the accepted setting across releases. The hosted image stages only shared schema/query sources, resolving their dependencies from the web package. The browser presents a dedicated five-minute sync token. The query handler sends it and the bounded resource IDs to Python `/sync/authorize`, which resolves the current principal and normal REST visibility rules. Server transformations filter the returned allowed subset and join account/resource read grants to the current authorization epoch. Migrations leave database authorization inactive and install no authorization triggers, so REST-only writes incur no epoch update or lock. Publication bootstrap atomically locks all authorization and comparison source tables, waits for in-flight disabled-source writes, installs statement transition triggers, clears old grants and enables a fresh epoch; `/sync/authorize` refuses inactive database authorization and every query requires the enabled epoch. Authorization-changing SQL statements increment that epoch once per statement, removing old results as the transaction replicates. The active pilot intentionally serializes those statements and grant publication on the singleton epoch; watched-column comparisons include primary keys so cross-account role swaps still invalidate. Migrator deactivation takes the same source-table locks, removes the triggers, clears grants and disables a new epoch; reactivation cannot restore stale grants. Five-second retransforms reauthorize unchanged access; revocation is bounded by replication lag. Downloaded offline content cannot be recalled.

Sync tokens are reusable bearer credentials until their five-minute expiry; `jti` identifies a token but is not a replay ledger. `/sync/authorize` rechecks live identity and visibility on every call and caps requests at 100 resources, but has no per-subject rate limit. Repeated authorized requests can therefore consume API and database capacity within that lifetime.

The Node query ingress and Web Request handler count incoming bytes and stop uploads above 256 KiB before authorization; chunked requests need not finish before rejection. Named queries never return authorization tables or relationships. The REPLICATION role is privileged infrastructure and can expose WAL beyond ordinary SELECT grants; the publication is a configured payload limit, not a credential isolation guarantee. Production enablement needs explicit acceptance of that boundary and the logical restart. The publication lists safe columns for tasks, trials, job submissions and run groups, plus prepared display and grant/epoch tables. Job configuration, launch requests, provider credentials, raw Harbor payloads and playback chunks are excluded. Task content requires projector version 1; trial metadata also requires scrub version 1. Source and job-specific scrub-context changes delete old rows before replacement. Account credential changes instead increment `users.display_scrub_generation` without scanning run history. Trial projections capture the actual job submitter in `scrub_owner_id` and its `scrub_generation`; the display query requires a matching current user generation, hiding stale metadata as that update replicates. Only `user_id` and `display_scrub_generation` are published from users, with no named user query. REST reads also reject stale generations and queue preparation for the requested trial. Legacy query and mutation schema features are disabled, legacy permissions grant no rows, and CRUD mutation handling is disabled.

VM startup installs its retrying systemd service before secret access. Each start fetches a fresh ADC token, atomically installs a published environment secret, and pulls/starts Compose; an unpublished secret retries every 30 seconds without a reboot. SQLite sort spills and other child temporary files use the same protected operator directory on the replica disk through `SQLITE_TMPDIR` and `TMPDIR`, so the container root stays read-only. The service refuses to start until the dedicated SSD is mounted; fstab and a Docker service mount dependency also guard container restoration on every boot. First-boot Docker installation verifies a pinned repository-key digest before adding the package source. The Terraform variable defaults the pilot off; development configuration records the explicitly approved enablement and image digest. Enabling it creates an e2-standard-2 in us-east1-b, a 50 GiB SSD replica disk and a separate IAM service account. It also enables Cloud SQL logical decoding, which requires a reviewed restart window. The working monthly estimate is about $63 before variable traffic, logging and WAL/storage growth; region-specific pricing must be confirmed before provisioning. The enabled pilot adds email alerts for Cloud SQL disk utilization above 80% and WAL storage above 1 GiB for five minutes, using the live-verified `Wal` metric label. Slot retention and consumer backlog still require the runbook SQL checks; no automatic logical-slot lag alert is provided. The new VM accepts cache traffic only from the main VM and SSH only from IAP. The main VM tunnel must route only the Zero sync path, leaving inspector, statz and the query endpoint private.

`services/zero/README.md` defines the shared schema/query contract. `infra/zero/README.md` records the publication/bootstrap sequence, deployment prerequisites, cost assumptions and rollback. Infrastructure activation, publication bootstrap and live browser activation are separately verified operational steps. Static checks and mocked authorization tests cannot establish provider replication or browser acceptance.

Custom-benchmark Leaderboard and Analyze can now consume `comparisons.page` directly: a viewer-scoped, versioned benchmark display, group summary, exact leaderboard page and supported selected-row observability inputs. The worker calls the existing authoritative readers rather than duplicating scoring, resolving an omitted group to the same first group selected by the UI. REST still handles cold/unsupported reads, fresh mutation/editor authorization, analysis reports/history, public catalogs and other lists. REST placeholders match named viewer, evidence, comparison and authorization dimensions instead of positional key indexes. The benchmark header owns its default page subscription and shares the result with matching descendant views; different offsets, revisions or selected-Metrics keys retain separate subscriptions. A ready replica page removes its corresponding aggregate GETs as rendering prerequisites. Retained selections outside the current page use the authorized REST reader immediately when a ready document lacks their Metrics; on-page selections waiting for their synced Metrics and absent or revoked documents still honor the fallback boundary. Source implementation alone does not prove hosted browser delivery or navigation latency.

Benchmark and group UUIDs are canonicalized before browser subscription, so uppercase routes use the same ready comparison. Comparison requests have a stable route/selection key, fixed page size 50, at most eight selected candidate IDs, a 4 MiB document cap enforced before accumulating each metric snapshot, 32 active keys per viewer and 256 globally. Statement-level transition triggers batch OLD/NEW membership, task-family and retry/regrade dependencies only while database sync is active; disabled benchmark creation still seeds a zero counter for later activation. A private per-benchmark source counter records changes even without an active comparison; preparation checks it at claim and publication so concurrent first registration cannot lose an invalidation. The worker sequences typed lease acquisition, bounded document building and conditional publication helpers, with its lease and publication transaction boundaries kept explicit. Publication briefly locks the benchmark, counter and snapshot in that order, waiting for source changes before rejecting an obsolete result. Active counter upserts acquire benchmark IDs in ascending order, even without viewers; the counter table is not published to Zero. Published documents carry the captured source version, so Analyze discards accumulated pages when that shared version changes across offsets or selected Metrics, while open reports and report-cache scope remain stable for unchanged evidence and authorization; ordinary updates retain the last authorized consistent document during rebuilding; generation/lease/epoch checks prevent stale publication. Epoch changes require a fresh authorized publication, including conservative topology changes that may briefly withhold the page. Purge/deletion clears data synchronously; deleting benchmarks refuse preparation. Mounted-key renewal is independent of rendering, runs every 60 seconds and reacts promptly to authorization loss. Inactive requests expire after ten minutes; worker cleanup runs every 60 seconds and clears stale documents only while data remains, avoiding repeated replica writes. Dirty failures stop serving an old document after ten minutes, subject to that cleanup interval. Mounted heartbeats preserve exhausted unavailable preparations, including oversized documents and unknown revisions, until source or authorization changes admit new work; transient failures and retained-page retries remain retryable. Missing or denied renewal keys return 404 so the browser discards the comparison, stops its rejected client renewal loop and uses fresh authorized fallback while reauthorizing; a fresh client can register keys removed by TTL cleanup.

A comparison renewal returning 401, 403 or 404 invalidates the shared browser provider, clearing task, trial and comparison snapshots together. Every denial strictly advances the comparison fallback timestamp, including repeated denials after a row returns, so an earlier authorized REST cache entry cannot satisfy the new read. Task and trial consumers retain a revocation marker until a fresh row arrives from the replacement client, requiring fresh REST fallback meanwhile. Reauthorization waits 30 seconds and constructs a new memory-only client; callbacks from the rejected client cannot invalidate its replacement.

The application migration/release and the existing pilot's publication/image upgrade remain distinct. `upgrade-comparisons.sql` extends only the derived display allowlist and is repeatable through the existing migrator connector. The Zero image still needs a separately reviewed immutable-digest metadata rollout, followed by runtime/browser acceptance; no new VM, IAM permission or spending change is introduced by this path.

The bootstrap contract now checks all ten publication tables, the ten allowed comparison columns and the runtime role's matching SELECT grants; `GE_ZERO_TEST_ADMIN_USER` can select an existing local test administrator without changing the default `ge` user. The runtime schema constant matches comparison migration `f62c8a1d93b0`. The comparison hook spells out replacement-client, disconnected-row and removal-time fallback boundaries without changing their behavior.

The [2026-10-20 comparison experiment](../../docs/evidence/zero-comparison-2026-10-20.md) records measured query savings and failed acceptance criteria; comparison rollout remains pending same-release browser A/B, authenticated denied-viewer and live-update verification.
