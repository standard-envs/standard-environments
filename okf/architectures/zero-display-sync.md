---
type: architecture
title: "Zero Display Sync Pilot"
description: "Read-only task, trial, job, run-group, analysis-file, campaign and stored leaderboard-page sync, authorized by a stateless Python permission endpoint."
resource: "services/zero/src/launcher.ts"
tags:
  - architecture
  - database
  - authorization
  - display
timestamp: "2026-10-31T12:00:00Z"
status: draft
sources:
  - resource: "services/zero/src/schema.ts"
  - resource: "services/zero/src/queries.ts"
  - resource: "services/zero/src/public-schema.ts"
  - resource: "services/zero/src/handler.ts"
  - resource: "infra/zero/bootstrap.sql"
  - resource: "infra/control-plane/dev/zero.tf"
covers:
  - "services/api/src/ge_api/db/zero_publication.py"
  - "services/api/src/ge_api/db/tables/zero_publication.py"
  - "services/api/migrations/versions/20261106_zero_publication_revision.py"
  - "services/api/src/ge_api/services/stored_leaderboard.py"
  - "services/api/src/ge_api/services/analyze_stats.py"
  - "services/api/src/ge_api/services/sync_reads.py"
  - "services/api/src/ge_api/routers/sync_reads.py"
  - "services/api/src/ge_api/services/zero_grants.py"
  - "services/api/src/ge_api/db/zero_grant_inputs.py"
  - "services/api/src/ge_api/db/tables/zero_grants.py"
  - "services/api/migrations/versions/20261115_zero_read_grants.py"
  - "services/worker/src/ge_worker/zero_grant_check.py"
  - "services/worker/src/ge_worker/workflows/zero_grant_check.py"
  - "services/api/migrations/versions/20261027_stored_leaderboard_page.py"
  - "services/worker/src/ge_worker/main.py"
  - "web/src/lib/zero-leaderboard-page*"
  - "web/src/components/leaderboard-model-groups.tsx"
  - "services/api/src/ge_api/services/leaderboard_model_groups.py"
  - "web/src/lib/comparison-query-keys.ts"
  - "web/src/components/benchmark-analyze.tsx"
  - "web/src/components/leaderboard-group-bar.tsx"
  - "web/src/app/api/zero/authorize/route.ts"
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
stale_after: "2026-12-02T00:00:00Z"
---

# Zero Display Sync Pilot

Model-group leaderboards read their setup's stored page as Standard's group pages are
read (2026-11-02): `leaderboards.modelPage({settingsId})` over `modelLeaderboardPages`
(`analyze_model_stats`) for a benchmark, `leaderboards.datasetModelPage({settingsId})`
over `datasetModelLeaderboardPages` (`analyze_dataset_model_stats`) for a dataset, one
query per table because a Zero query is typed by its table. Both filter on
`allowedLeaderboardPages`. The handler adds each such query's page to the selections it
posts to `/sync/authorize` as `{settingsId, owner}`, `owner` named by `PAGE_QUERIES`, and
`readable_pages` grants it through `leaderboard_model_groups.allowed_setup_page_ids`, which
applies the REST read's rule. The viewer must be able to read the setup's benchmark
(`load_owned`, not being deleted), or the setup must be a published dataset's public setup
or the viewer's own personal one. The viewer must also read everything the page covers
(`reads_stored_setup`), and its board must carry no definition mark.
The publication lists their `settings_id`, `page_id`, `page`, `page_orders`, the two
flags and `computed_at`. The browser's
`useZeroLeaderboardPage` takes either selection; Model groups overlays its page on the
REST query (`pageReadResult`) exactly as the Standard group bar does. The
`modelGroupSettings` table, its `model_group_settings` permission kind and the browser's
shared 30-second fallback timer are gone; while Zero does not show the page, the REST page
is not re-read on a timer (2026-11-03, `okf/architectures/live-events.md`). When Zero holds the
row but cannot cut it (two sort keys, a column with no stored order), `useRestFollowsStoredRow`
re-reads the REST page each time that row's `computed_at` moves, and once when a pass that
changed no number clears its flags, and whenever `scores_stale` changes even while
`scores_updating` remains set. An `updating` mark alone reads nothing. It also re-reads when
the row's stored page changes under one `computed_at` (2026-11-13): a board held for a run
keeps its stamp and its flag while its page takes each score, so without this a page sorted
by two keys or an unstored column stood still until the run ended. One effect and one
query-cache listener decide every re-read (2026-11-14). A change that arrives while the first
REST read is still in flight waits for that read to settle, because TanStack Query answers an
invalidation of a query with no data with the read already in flight, whose answer may predate
the change. Once the query has data, a change re-reads at once, even during a re-read, which
TanStack cancels and restarts. A first row waits for any read in flight, since its check needs
that answer's `computed_at`. However many reasons gather during one wait, its end is followed by
one re-read, or by none when the settled answer's `computed_at` is later than the row's current
one (2026-11-14): REST's `computed_at` is the stored row's own stamp, so that answer came from a
later build, which already holds the change. An equal, older or missing stamp still re-reads,
and the comparison is with the row's current stamp, which may have moved since its first
arrival. Before, the stored-row and flag paths each kept a listener, so a first row and a
page change arriving during the first read re-read twice. Each change adds to a count that never
resets, and the follower records the count it covered at the moment it asks, so a change that
arrives while a re-read is being asked for gets its own re-read rather than being lost.
The follower stops listening to the query cache before that re-read, because the
invalidation notifies the cache while it runs and a listener still installed re-read twice.
On the row's first arrival it re-reads only
when REST's answer, given or still in flight, carries a `computed_at` older than the row's, or,
for a row that arrives with `scores_updating` or `scores_stale` set, one no later than the row's (2026-11-13): a
held board's page changes under one stamp, so an equal stamp does not show the answer is
current, and such an arrival costs one extra read. A
named revision's page is not re-read,
since the row is the current revision's. Model groups opens with no settings read: `/default`
names each audience's saved setup (`settings_ids`), so the page subscribes at once, and
`/summary` carries the saved groups, the visible task count and `settings_id`, which names a first
save `/default` predates. Analyze reads the same `/summary`, which loads no run or slot rows:
`visible_benchmark_group_tasks` names the tasks that ran with a subquery, on every path that calls
it. With no setup there is no page read and no subscription, and the REST page stays off until
the setup is known, because a disabled Zero read reports `fallbackReady`. A saved setup holding no
groups keeps no stored row (`store_model_setup` drops it) and reads no page, but stays subscribed:
the first row arriving means another editor added a group, so the panel re-reads `/summary`. `/settings`, the only one of these that reads the evidence, runs
once when the editor opens, and the editor mounts on an answer newer than the click; while that
read runs or after it fails the panel offers Close, because the panel toggle is disabled while a
draft is open. As Standard's
editor does, an edit or a duplicate takes its group from that answer by `group_id`, because the answer
carries the save token. A group the answer no longer holds is reported as removed and `/summary` is
read again, while an open draft keeps its group and token until its save reports the conflict. Each later
change of the shown page (a new Zero row, a REST
answer, or a refused REST read, which is how a hidden saved task arrives once Zero drops
the row) re-reads `/summary` and marks `/settings` stale, as the Standard group bar re-reads its
groups summary, so another editor's save reaches the management panel. The first is the page
arriving, and the stored row taking over from REST's answer is the same page unless it was computed
after `/summary` was read, so neither reads anything then. A share or role change writes nothing: the next query
transformation rechecks access and removes the row from a reader who lost it.

The optional Zero service synchronizes prepared task and trial documents, run status for up to 100 visible runs (`jobs.viewport`), run-group review events and the stored rows listed below. Cloud SQL remains authoritative. All writes and large playback chunk reads use the existing API. Since 2026-11-06 the raw `tasks`, `trials` and `run_groups` tables are no longer published, and their `get` and `viewport` queries (with `jobs.get`) are gone: no page called them, and `tasks` alone replicated 185,740 rows to the Zero VM. A hidden tab keeps its replica (`hiddenTabDisconnectDelay` is the largest delay `setTimeout` accepts), so showing it reads nothing.

The service pins Zero 1.11.3 (since 2026-11-10), Google's Node Cloud SQL Connector 1.12.1 and npm 10.9.9, matching the immutable Linux image's package manager. The launcher dials the instance's private address when `GE_API_CLOUD_SQL_IP_TYPE=private` (`cloudSqlIpType` in `config.ts`, 2026-11-10), which the Zero VM's environment sets: replication then stays on the app network instead of leaving on the public address, where it billed as internet transfer. A 1.11 client cannot connect to an older zero-cache, so the web and the cache move in one pull request and Deploy releases Zero first. A 1.11 view can report rows as `cached` before `complete`, which the release notes say to treat like `unknown`, and `web/src/lib/zero-reads.tsx` does: the list reads (`useZeroRows`, `useZeroAnalysisFiles`) wait for `complete`, and the single-row hooks (`useZeroDisplay` for trial, task and campaign, and `useOwnedZeroLeaderboardPage` in `zero-leaderboard-page.ts`) show a row as it arrives, as they did `unknown` rows on 1.10. The client keeps its store in memory (`kvStore: "mem"`), so a cached row is one this session already received. Since 2026-10-26 the image runs `.nvmrc`'s Node instead of the Node 22.23.4 inside Zero's upstream image. `images/web/fetch_node.py` with `NODE_LIBC=musl` downloads Node's official Alpine (musl) tarball from nodejs.org and refuses it unless it matches the `x64-musl` checksum in `node-releases.json`. Zero's SQLite binding already ships a prebuild for that release's ABI (`node.abi137.musl.node` for 24.22.1), so nothing is compiled. The layer that refreshes Alpine's `ca-certificates-bundle`, which litestream's backups use, follows `GE_SOURCE_COMMIT`, so every release takes the current bundle. The Node launcher owns a mode-0700 Unix socket created by the connector's `startLocalProxy` adapter, then starts the query service and official cache process. This is an application-owned driver adapter: the connector authenticates Cloud SQL IAM/TLS and the launcher stops all children together. No external database proxy or direct Cloud SQL TCP connection is configured, and connector enforcement remains REQUIRED.

For postgres.js 3.4.7, all three database URIs omit the host authority, while child `PGHOST` names that socket directory, `PGPORT` selects 5432, and `PGUSER`/`PGUSERNAME` name the IAM database user. Its parser ignores a URI `host` query parameter for transport; a `localhost` URI would take precedence over `PGHOST` and attempt TCP. The focused transport regression checks the pinned driver options and connects the actual Zero socket factory to a private Unix listener.

The API enables token minting only with `GE_API_ZERO_ENABLED=true` and its own at-least-32-byte signing secret, separate from the cache admin password. The key check and HS256 mint live in `services/api/src/ge_api/services/signed_tokens.py`, which blog-draft tokens share with their own audience and secret. `NEXT_PUBLIC_GE_ZERO_URL` is a declared web-image build argument and remains absent by default; automatic and recovery builds read the matching repository variable to preserve the accepted setting across releases. The hosted image stages shared schema/query sources plus the handler and body reader imported by the API route test, resolving their dependencies from the web package. Local checks resolve them from web's copies too (2026-11-04): before `make lint-web`, `test-web` and `build-web`, the pre-push gate's web lint and Vitest, and the dispatch Vitest job, each package in `services/zero/package.json`'s dependencies that web has (`@rocicorp/zero`, `zod`) and the git-ignored `services/zero/node_modules` lacks is linked there, so a package added later links on the next check and an installed one stays. `tsc` and Vitest then find them in a fresh checkout. The links are per package, not one link to web's folder, because `npm ci` empties `node_modules` entry by entry and would delete web's packages through such a link. The browser presents a dedicated five-minute sync token. The query handler sends it, and the bounded resource ids and stored-page selections its queries name, to Python `/sync/authorize`, which resolves the current principal and the normal REST visibility rules and answers which of them the viewer may read. The endpoint is read-only: it writes no grant, epoch or document and takes no lock that a writer waits on (a test holds a writer open and asks). Server transformations filter by the answered subset, carried in the query context, and join no authorization table. Five-second retransforms ask the endpoint again, so a revocation reaches the client within the retransform interval plus replication lag; nothing is invalidated at write time and REST-only writes pay nothing. The resource kinds are rows in `READ_KINDS` on both sides (`services/zero/src/kinds.ts`, `services/api/src/ge_api/services/sync_reads.py`); the next kind is a row in each. Downloaded offline content cannot be recalled.

Sync tokens are reusable bearer credentials until their five-minute expiry; `jti` identifies a token but is not a replay ledger. `/sync/authorize` rechecks live identity and visibility on every call and caps requests at 100 resources, but has no per-subject rate limit. Since 2026-11-05 it passes the principal it resolves to `performance.record_user`, so its `api_request` line names the account like any other authenticated call (`okf/architectures/gcp-control-plane.md`, Usage observability). Repeated authorized requests can therefore consume API and database capacity within that lifetime. Since 2026-11-06 the endpoint is one function, `sync_reads.authorize`, which reads the principal with `read_principal` in the request's own session: no second connection, no key-share or identity advisory locks, because the call writes nothing and the next re-check sees a tombstone that lands meanwhile. A marked-board scan runs only for boards that were asked about, and a page's boards are checked for a mark in one read, so a one-page call runs ten statements (`test_a_one_page_authorize_stays_within_ten_statements`; twenty-four before). Since 2026-11-06 a hidden tab keeps its replica (`HIDDEN_TAB_DISCONNECT_MS` in `zero-reads.tsx` is the largest delay `setTimeout` accepts), so it keeps paying the re-check until it closes, and showing it costs no handshake.

The Node query ingress and Web Request handler count incoming bytes and stop uploads above 256 KiB before authorization; chunked requests need not finish before rejection. Named queries return no relationships. The REPLICATION role is privileged infrastructure and can expose WAL beyond ordinary SELECT grants; the publication is a configured payload limit, not a credential isolation guarantee. Production enablement needs explicit acceptance of that boundary and the logical restart. The publication lists safe columns for job submissions, plus prepared display rows and the stored leaderboard page columns of `analyze_group_stats`, `analyze_model_stats` and `analyze_dataset_model_stats`. Job configuration, launch requests, provider credentials, raw Harbor payloads and playback chunks are excluded. Task content requires projector version 1; trial metadata also requires scrub version 1. Source and job-specific scrub-context changes delete old rows before replacement. Account credential changes instead increment `users.display_scrub_generation` without scanning run history. Trial projections capture the actual job submitter in `scrub_owner_id` and its `scrub_generation`; the display query requires a matching current user generation, hiding stale metadata as that update replicates. Only `user_id` and `display_scrub_generation` are published from users, with no named user query. REST reads also reject stale generations and queue preparation for the requested trial. Legacy query and mutation schema features are disabled, legacy permissions grant no rows, and CRUD mutation handling is disabled.

VM startup installs its retrying systemd service before secret access. Each start fetches a fresh ADC token, atomically installs a published environment secret, and pulls/starts Compose; an unpublished secret retries every 30 seconds without a reboot. SQLite sort spills and other child temporary files use the same protected operator directory on the replica disk through `SQLITE_TMPDIR` and `TMPDIR`, so the container root stays read-only. The service refuses to start until the dedicated SSD is mounted; fstab and a Docker service mount dependency also guard container restoration on every boot. First-boot Docker installation verifies a pinned repository-key digest before adding the package source. The Terraform variable defaults the pilot off; development configuration records the explicitly approved enablement and image digest. Enabling it creates an e2-standard-2 in us-east1-b, a 50 GiB SSD replica disk and a separate IAM service account. It also enables Cloud SQL logical decoding, which requires a reviewed restart window. The working monthly estimate is about $63 before variable traffic, logging and WAL/storage growth; region-specific pricing must be confirmed before provisioning. The enabled pilot adds an email alert for WAL storage above 3 GiB for five minutes, using the live-verified `Wal` metric label: checkpoints alone keep up to the 1504 MB `max_wal_size`, so crossing it most likely means something holds WAL (a long heavy burst can also exceed that soft limit). The 1 GiB line and the 80% disk alert it replaced (2026-11-03) fired on ordinary write bursts and on autoresize, which has no limit. Slot retention and consumer backlog still require the runbook SQL checks; no automatic logical-slot lag alert is provided. The new VM accepts cache traffic only from the main VM and SSH only from IAP. The main VM tunnel must route only the Zero sync path, leaving inspector, statz and the query endpoint private.

`services/zero/README.md` defines the shared schema/query contract. `infra/zero/README.md` records the publication/bootstrap sequence, deployment prerequisites, cost assumptions and rollback. Infrastructure activation, publication bootstrap and live browser activation are separately verified operational steps. Static checks and mocked authorization tests cannot establish provider replication or browser acceptance.

Custom-benchmark Leaderboard and Analyze read the stored leaderboard page through `leaderboards.page` (2026-10-28). The Analyze board refresh already computes each saved group's page; it now also stores, on the `analyze_group_stats` row of each partition, the page as the API returns it (`page`), the row order of every sortable column (`page_orders`, built by `leaderboard_sort.sort_rows`, the one place that orders), the group's position and whether the partition is the group's default, the group's entry of the groups summary, `scores_updating` and `scores_stale`, and `page_id`. `page_id` is a UUID derived from the benchmark, group, partition and the sorted trial, run, named-run and task ids the page covers, so a refresh that changes coverage changes it. The permission endpoint (`allowed_page_ids`) answers that id only when the viewer sees everything the page covers: every trial (`authorize_trial_set`), every run it names in any partition (`visible_run_scope`), every task (`visible_to`), and no run of the benchmark the owner does not see. The query filters on the answered ids, so a viewer who cannot see something a page covers is never sent it, and an old allow list never matches a page whose coverage grew. The two flags are kept equal to `scores_state` by a deferred constraint trigger on `score_refresh_queue` (`stored_page_flags`), so a queue change reaches the row in the transaction that makes it. Nothing is stored per viewer, there is no grant table, no epoch and no worker preparation: the 20261027 migration drops `sync_read_grants`, `sync_authorization_epoch`, `comparison_reads`, `comparison_source_versions` and every trigger and function that fed them (its downgrade recreates them inactive, and the round-trip test runs it).

The browser hook `useZeroLeaderboardPage` (`web/src/lib/zero-leaderboard-page.ts`) subscribes to one row per (benchmark, group, partition) and cuts the page itself: it applies one stored single-column order and the offset to the row's items and pages them 50 at a time. A named revision, a sort of two keys or a column with no stored order is read over REST, as is a row Zero answers it does not hold (a `complete` answer with none) and any row while no replica will answer (none is coming, or a connect attempt failed). While a replica will answer (the provider fetching its token, Zero `initializing` or on its first `connecting` attempt with no `reason`, or a connected query not yet `complete`) the page waits, with no fixed delay (`zeroWillAnswer` and `useZeroReadStarting` in `web/src/lib/zero-connection.ts`; 2026-11-07, replacing a 750 ms timer that a cold Zero read outlasted). A removal drops the page and sets a fallback boundary so an earlier REST answer cannot stand in. A removal waits out `ROW_HOLD_MS` (6 s, one 5 s allow-list re-check and its answer) first, on every lane this hook serves (custom benchmark Standard and model pages, dataset model pages): a rebuild that adds a trial moves the row's `page_id`, so the row leaves until the re-check names the new id, and an open page keeps its last row through that with no blank and no REST read. A viewer who really lost access keeps what is already on their screen up to 6 s longer; a disconnect ends the hold at once, since the re-check cannot arrive offline. Otherwise a disconnect keeps the page on screen and reads no REST until Zero reconnects and answers (Open questions Q1, approved 2026-11-06), so a zero-cache restart sends no REST burst; a revocation lands at that first answer. The groups summary is requested over REST beside the page and the REST page waits on it only when no group is named. When the shown page changes (a new stored row, or a second REST answer), the summary is read again under the same query key, so a failing summary read keeps its error state and never holds or re-triggers the page read; a new key per change made each REST answer start another page read while the summary failed (found merging #1259, 2026-10-28). Every stored page carries `computed_at`, which the leaderboard shows as "Calculated <local time>" and hides when null (a live computation). REST still answers cold or unsupported reads and any viewer for whom the stored page does not apply, with the live computation behind `leaderboard_admission`; a stored read takes no admission slot, and the 10 s leaderboard deadline and its 503 are gone everywhere a leaderboard read used it (2026-10-27).

A public dataset's group pages (2026-11-06) read their stored row through `leaderboards.datasetPage({datasetId, groupId, partitionId})`, from the published page columns of `analyze_dataset_stats` (no `task_ids`, coverage or `group_summary`). A dataset page always names its group, as its REST read does, so the table has no position or default and a null partition names the group's only one. Each owner kind's row in `GROUP_OWNERS` (`web/src/data/leaderboard-group-owners.ts`) says which stored page Zero serves (`zeroPage`): a custom benchmark's for any selection, a dataset's once a group is chosen; the next owner kind is one row there and one in `PAGE_QUERIES`. `/sync/authorize` takes the dataset page selection and answers its `page_id` only when `readable_group` finds the group for the viewer (another user's custom group is not found, as `dataset_group_page` answers) and `allowed_dataset_page_ids` finds the viewer reads every trial and task the page covers (`viewer_reads_dataset_page`); a marked board withholds it, as for a benchmark's page.

Analyze boards (2026-10-28) are published from `analyze_board_parts` (`board_id, part, digest, value`, the last read as `content`; its `changes` column, a mark's gathered score changes, is not published), one row per part of a stored board (`okf/architectures/analyze-board.md`). The permission endpoint answers kind `analyze_board` through one `READ_KINDS` row (`_board_loader`, calling `zero_readable_boards`): a board goes only to the viewers it is calculated for. That is every signed-in viewer for a public dataset group's board and the dataset judge pairing, the creator for a custom dataset group's, and the owner alone for a custom benchmark's; never a viewer who would see a task aliased, and never one the REST read would refuse (the trial-set rule, and `viewer_reads_all` for a benchmark's board, so a run deleted since the last refresh withholds its boards). A refresh adds newly scored runs under the same `board_id`, and this narrow rule keeps every allowed viewer inside the REST read rule between re-checks. The named query `analyzeBoards.parts` returns every part of one board in `ctx.allowedBoards`. The board's status read says whether Zero serves the viewer (`replicated`), and the page waits for the replica only then. The web authorization bridge (`/api/zero/authorize`) takes its kinds from the same registry, so `analysis` and `analyze_board` pass it.

Measured on 2026-10-28 with zero-cache 1.10.0, Postgres 18 (`wal_level=logical`), retransform and revalidate intervals of 5 s and a 422 KB page row: one client got its first row in 40 ms; 10 clients on the row in a median of 82 ms (max 82) and 50 clients in a median of 240 ms (max 291), each receiving about 0.41 MB; a refresh reached 1, 10 and 50 clients in 21 ms, a median of 65 ms and a median of 125 ms (max 221) after its commit, every client received it. An id removed from the allow list left the client after 4000, 4001 and 4003 ms. With the permission endpoint down the cached rows stayed (25 s later still shown), an empty list removed the row at once when the endpoint returned, and an endpoint answering 401 for 15 s left the rows in the local store with the connection in `needs-auth`, which the hook treats as no page. Zero's docs (auth, queries, release notes 1.10) state that results stay current through logical replication and that a 401 or 403 from the query endpoint disconnects; they are silent on endpoint failures, row size and many clients, which are the measurements above.

A schema change ships with its merge (2026-10-25). `services/zero/publication.json`, generated from `schema.ts` by `npm run publication` and checked by a test, is the one list of published tables and columns, plus `zero_server_db_login`, the Zero server's database login that is granted them. The Migrate job runs `ge_api.db.zero_publication.converge` after Alembic as the migrator: column grants, then one `ALTER PUBLICATION ... SET TABLE` only when the publication differs; with no publication it does nothing, and any failure is a warning annotation that never fails the job. Build images and Deploy build a `zero` image. zero-cache serves every older client but refuses a newer one (1.10's sync protocol v52 against 1.9), so it is never older than the web it serves (2026-10-26, #1195). A forward release runs `infra/zero/set-zero-release.sh` before the main VM: it writes `zero.json` with a new `attempt` to the release bucket and waits for the Zero VM's `ge-zero-release.sh` to report `running <image> attempt <id>` for that attempt, so a report from before it (a rollback's, or one written before a reboot) cannot release the web. It reads the report every 10 seconds, because Compute Engine allows 10 guest-attribute queries a minute per VM and may drop an attribute being written past that. That poller swaps the image and restores the old one if the new one will not start; the digest is then skipped until a newer release or a new attempt (a Deploy rerun writes one). A forward release fails, and the web stays on the previous release, when it names no Zero image, the swap fails, or no report comes within 10 minutes. A failed Zero build only warns, in Build images and in Deploy: with Zero on its empty ref is what holds the web, and with Zero off (`ge-zero-instance` empty) nothing needs the image. A rollback releases the web first and then writes `zero.json`, which only warns. The version is stated once: `web/package.json`, `landing/package.json`, `services/zero/package.json` and the Dockerfile's base tag must agree (`cli/tests/test_aikido_dependency_floors.py`), and Dependabot's `zero` group bumps all three npm pins in one pull request. The base tag moves in that pull request by hand: Dependabot watches no Docker tag here, because GHCR gives it no publish date to apply the 14-day cooldown to (2026-10-26, #1204). services/zero's postgres pin is the exact version `@rocicorp/zero` depends on, held by the same test, and Dependabot leaves it to the Zero bump. The tfvars `zero_image` is the first-boot default only. The launcher subscribes to `ge_zero_publication_changed` before its first `pg_publication_tables` fingerprint and reads again on committed publication notifications or listener reconnect, with no periodic publication read. It compares the table/column fingerprint and durable publication generation against `published.fingerprint` beside the replica: a difference deletes the replica at startup or exits for a Docker restart while running. Zero compares publication names only (`change-source.js` checkAndUpdateUpstream), and the Zero login cannot create Cloud SQL event triggers. In the browser, `SchemaVersionNotSupported`, `VersionNotSupported` and `NewClientGroup` drop the replica for REST and retry after 30 seconds, then 60, doubling on each further skew up to the longest delay a timer takes, about 24.8 days (back to 30 once a client runs a whole 4-minute refresh unskewed), instead of Zero's default page reload. Rehearsed 2026-10-25 on a local `wal_level=logical` `ge_test` database with the login as a plain REPLICATION role (degraded mode, as Cloud SQL): after `converge` added `analysis_files`, the launcher exited at its next recheck and the restart rebuilt the replica with 11 tables.

Publication notifications (2026-11-05) use the pinned `postgres` client's persistent
LISTEN connection through the launcher's existing Cloud SQL connector. Startup drains
notifications received while its first fingerprint is in flight; reconnect subscribes
before reading durable state again. Reads are serialized and wakes during a read cause
another snapshot. A failed read stops the launcher for its existing container restart,
and shutdown closes the listener before connector sockets. The five-second authorization
revalidation and retransform timers retain their security behavior.

Publication regression tests advance simulated time through both timer APIs without
another watcher read, then deliver a matching notification and observe one new read.
The launcher source check covers direct publication-read intervals; indirect timer
flows require implementation review, and deadlines and keepalives remain permitted.
Migration-preservation assertions name each captured schema property.

`zero_publication.converge` advances a per-publication generation and queues NOTIFY with
its ALTER; bootstrap does both with CREATE/ALTER. For an existing publication, the marker
migration grants the configured Zero login SELECT on the generation name and value; a
failed grant fails the migration. If the publication is absent, bootstrap grants its
chosen login later. A missing row or privilege fails startup. The marker combines that
generation with the fingerprint, so an A→B→A change invalidates the old replica even
after disconnect. A legacy fingerprint resets once. Alembic also compares the same
publication fingerprint before each transaction commits, because table DDL can change a
whole-table publication's columns even when converge subsequently returns "already lists".
That callback is registered before the migration replay guard and armed after the existing
advisory lock. A commit before an autocommit block delivers its notification even if a
later migration operation fails. Existing autocommit blocks change enums or indexes,
which do not change this fingerprint. Publication-affecting DDL must run transactionally
under this hook. Administrative DDL outside these writers must increment the matching
generation and queue `pg_notify('ge_zero_publication_changed', 'ge_zero_display')` in
its DDL transaction. No global DDL event trigger or new service is installed.

The bootstrap contract now checks every table in `publication.json` (seventeen on 2026-11-06: `analyze_board_parts` since 2026-10-28, `campaigns` and `campaign_tasks` since 2026-10-31, `improvement_issues` since 2026-11-01, `public_benchmark_parts` since 2026-11-06), the eleven published columns of `analyze_group_stats` and the runtime role's matching SELECT grants; `GE_ZERO_TEST_ADMIN_USER` can select an existing local test administrator without changing the default `ge` user. `alembic_head()` in `ge_api/db/schema_revision.py` reads the single Alembic head from the migration scripts.

The [2026-10-20 comparison experiment](../research/zero-comparison-2026-10-20.md) records measured query savings and failed acceptance criteria of the retired per-viewer document design; the stored page above replaced it. Browser A/B, authenticated denied-viewer and live-update verification against the hosted stack remain pending.

Analysis files (2026-10-21) are published from `analysis_files` (`analysis_id, path, digest, size_bytes, narrative`), one row per file of a ready analysis. `/sync/authorize` takes kind `analysis` (and `analysis_evidence`, decided with it): it grants `analysis` to every reader `analysis_facts` admits and `analysis_evidence` to readers of the evidence (`may_read_analysis_metrics`: a round analysis's owner or an admin, any reader of another target), and only for an analysis that already has file rows: the endpoint writes nothing and reads no storage, so an analysis filed before rows existed is granted nothing until the first REST open of its files indexes it (2026-10-28; 53 of 66 ready analyses had no rows). The named query `analyses.files` returns narrative rows on the read grant and evidence rows only with the evidence grant, 1,000 a page keyed by `path` (`ANALYSIS_FILE_PAGE`, the page `GET /analyses/{id}/files` returns). A Zero client evaluates a named query itself with its own context, which lacks the server's lists, so a missing list falls back to the requested id; an empty fallback hid the owner's `metrics.json` in the first end-to-end run. `/sync/authorize` grants only ready analyses: staging can make a queued analysis owner-only or clear its public inputs, and once ready its policy columns no longer change (only `deployment` and `previous_analysis_id` do). a path or `after` cursor that cannot name a file (NUL, absolute, dot segments) is refused with 404 before any row lookup. The endpoint is asked again at every retransform, so a revocation arrives within that interval, and deleting an analysis cascades its rows away. The web analysis view walks the pages through Zero when a replica is mounted and REST otherwise, and a revoked replica read is answered by REST. The merge that adds a table publishes it (see the schema-change paragraph); the `upgrade-*.sql` files and `bootstrap.py --upgrade` are gone. End to end on 2026-10-21 (Postgres 18.6 with `wal_level=logical`, the real API, the `zero-cache` launcher and two Node clients): the owner's Zero rows matched REST (five files, `metrics.json` included), another contributor got none where REST answers 404, a new row reached the client in 8 ms and deleting the analysis emptied it in 27 ms.

Analyze boards are rebuilt after the change that marks them: each job end with a trial asks after its commit, at most one pass per owner every 30 s, except that a run's last job ends the wait (2026-11-06, lazily on a reader's ask from 2026-10-30). A job end or edit writes a reserved `["stale"]` part into `analyze_board_parts`, which Zero already publishes, so an open Analyze page sees the mark and its clearing without a poll; the page's 10 s status timer is gone. `/sync/authorize` writes nothing to Postgres and takes no writer lock, but for each allowed marked board (and each allowed stored leaderboard page whose board is marked) it asks for the owner's `AnalyzeBoardRebuildWorkflow`, an idempotent start, so a board on a screen is rebuilt without a REST read. Every 5 s retransform asks again, and the worker's `analyze-rebuild-ask` housekeeping row (every 5 minutes, 2026-11-14) starts any owner whose mark still owes a pass, so a lost start is retried with no viewer and the Zero re-check is no longer the only retry. The permission SQL itself is unchanged. See `okf/architectures/analyze-board.md`, "Marks and the rebuild". The stored leaderboard page row also carries the mark: `refresh_stored_page_flags` and the `stored_page_mark_flag_*` triggers (migration `6e1b9d4a7c25`) set `analyze_group_stats.scores_updating` while the board has a mark, changing it only when the mark appears or goes, so `leaderboardPages` shows "Updating" to every viewer already allowed the page, with no publication, grant or Zero query change.

A stored page carries each row's effort as `effective_reasoning_effort` beside the request
(2026-11-09). The browser reads a page from the replica without the API, so a page stored before
the field parses with it absent and `effortLabel` (`web/src/lib/effort-label.ts`) prints
`default effort` for a default request, never `provider_default`; the API's schema does the same
for a REST read. The effort backfill marks every stored page and board that shows a default effort
(`mark_default_effort_pages`), the owner's rebuild writes the level, and the public listing's
`leaderboard` part, rebuilt by `refresh_listed` after it, follows.

## Signed-out reads

The public site's Benchmarks page (`landing/src/pages/benchmarks/`, 2026-11-06) connects with no `auth` and no `userID`, on `kvStore: "mem"`, so zero-cache posts its transforms with no bearer. `handleRequest` sends such a request to `handlePublicRequest` before any token check. That branch accepts only `publicBenchmark.cards`, `publicBenchmark.page` and `publicBenchmark.runs` from `public-schema.ts` and answers with no call to Python; the last two name a listing by id, and `publicArgs` in `handler.ts` holds each query's argument shape. It refuses anything else with 401, and one private name refuses the whole batch. The answer passes `userID: null`, because zero-cache compares it with the connection's user, and any other value is refused with "Connection userID does not match validated server userID." `public-schema.ts` names one table, `public_benchmark_parts`, with `listing_id`, `part`, `digest` and `value`; `public_benchmarks`, which holds each part's build hash, is not published, because a write to any column of a published row re-sends the whole row: a hash-only update cost a visitor 3,098 bytes on `leaderboard` and 12,138 on `tasks:0` and redrew nothing (measured 2026-11-06). What the documents hold and hide is in "The public site's listing" in `okf/datasets/custom-benchmarks.md`.

A page query reads every part but `runs:*` (70 KB for RandomBench's 275 tasks), and a `runs:<n>` part opens only while "Show all graded runs" covers it. The `analysis` part (2026-11-13) rides this query with no schema, publication or handler change, since the query excludes only `runs:*`; it measured 18,338 bytes on a 330-task, 10-model listing with 12 domains and 36 pairs (test fixture, 2026-11-13). When the socket drops, the open page keeps its last rows, says the results are unavailable and fetches nothing. Zero reconnects on its own.

Two things stop a hand-written query on a signed-out socket. zero-cache refuses a client-supplied query (`ZERO_ALLOW_LEGACY_QUERIES` is unset, and its default is false), and with that allowed the empty permission rule returned no row from any table. `scripts/zero_public_load.mjs tables` names all seventeen published tables on a signed-out socket and exits non-zero if a private row arrives or the socket never connects. It exercises the refusal on the default configuration and the permission rule with `ZERO_ALLOW_LEGACY_QUERIES=true`. Rerun it both ways on every Zero pin move, because both checks are Zero's own behavior.

Measured on 2026-11-06 with zero-cache 1.11.1, Postgres 18 and one sync worker on a laptop, each visitor its own client group, against RandomBench's real documents: one visitor got its first row in 35 ms, 10 in a median of 93 ms (max 94) and 50 in a median of 223 ms (max 301), each receiving about 70 KB; a stored change reached 1, 10 and 50 visitors in 8 ms, a median of 13 ms (max 15) and a median of 23 ms (max 34), every visitor received it, and every connection held past the five-second revalidation. Each visit leaves fifteen rows in Zero's `ge_display_0/cvr` schema until Zero collects them after its default 168 idle hours: one instance, one client, three queries, one desire, one row version and eight rows. A browser walk with the same data opened all 1,468 run rows in 845 ms on the dev server, with no HTTP request to the Zero origin. The 50-visitor run on production is still to come, before the article.

## Human-review invalidation

The named `runGroups.reviewEvents` query serves one row per group holding only
`group_id` and `revision`, under the existing group grant. Review writes bump it from
application code and the first bump creates the row, so a group with no row has no
events. The reader invalidates a batched readiness query on a changed revision, and a
next request refuses after access is lost. No model mapping, vote or document is
replicated through this table. See
[repository human review](repository-human-review.md) for preparation and access.

Campaign boards (2026-10-31) are published from `campaigns` and `campaign_tasks`, named columns only. Since 2026-11-01 `campaigns` also publishes `fired_at`, when the last pledge filled a campaign, so a board and a tile can tell one cancelled while it filled from one that ran. Since 2026-11-06 it publishes `custom_benchmark_id` too, and `dataset_id` may be null: exactly one names the benchmark, so a Community campaign's board links to its custom benchmark. `contributor_user_id`, `join_key`, `group_id`, `started_by`, `setup` and `config_digest` stay out: a `join_key` is a replay key, and a board shows the contributor's label and setup columns instead. `/sync/authorize` takes kind `campaign`, decided by `campaign_readable()` in `services/visibility.py`, the rule REST reads use too: any signed-in viewer reads a started campaign while every member of its Library benchmark is public, or while its Community benchmark is published and live, on every lane; a member going private, or an unpublish or archive, takes the campaign off both. `campaigns.get`, `campaigns.viewport` and `campaigns.tasks` are the named queries, the last returning every tile of one campaign in benchmark order. `useZeroCampaign`, `useZeroCampaignTasks` and `useZeroCampaignCards` in `web/src/lib/zero-reads.tsx` wrap them for the board and the Campaigns tab, and REST answers until the replica delivers. First load and update lag for 10,000 rows to 10 clients were measured on a laptop against local Postgres and one zero-cache; Cloud SQL plus the Zero VM is not measured yet.

Improvement issues (2026-11-01) are published from `improvement_issues`, named columns only: `issue_id`, `state`, `last_seen_at`, `dismissed_reason`, `dismissed_at`. The suggestion, its tasks and its report stay behind `GET /improvement-issues`. `/sync/authorize` takes kind `improvement_issue` and grants an id when the viewer reads the report that raised it (`readable_issue_ids`). Grants are per id, so the Analyze panel lists issues over REST, as the catalog pages do, and `improvementIssues.viewport` keeps up to 100 of those rows live. A new issue appears when a report is filed, because the panel's REST key follows the newest reports.

Run group lists (2026-11-06) are published from `run_group_summaries`, named columns only: `group_id`, `dataset_id`, `custom_benchmark_id`, `created_at` and `summary`. `detail` (children and Harbor aggregates, up to 170 KB a group) stays behind REST, so an expanded row reads its group over `GET /run-groups/{id}`. `summary` is the list item REST returns, less those two fields, plus the two facts a collapsed row would otherwise derive from children (`has_nonterminal_child`, `has_analyzable_slots`). It holds counts and progress, targets as display labels (harness, model, effort, and the funding credential's kind, never a credential), the settings REST shows (retry policy, concurrency cap, environment, skill overlay label) and `root_error`, the first failed child's error, which REST already shows the same viewers. No job configuration (`harbor_job_config`), launch request, credential value or raw Harbor payload is in it. A stockout keeps its marks and `ttl_seconds`, and the browser ages them as `stockout_read` does, with one timer at the soonest mark's expiry. `/sync/authorize` takes `group_lists`, one per source (a dataset or a custom benchmark), at most 100 in the API and the bridge, the most queries a Zero request names (`wireRequest` in `handler.ts`), so only a call made by hand can reach it; a benchmark page asks for one. The bound counts sources, not run groups: each source still lists all of its groups. `readable_group_lists` answers every source in one read (`group_list_visibility` applied once, the sources as `IN` lists). It answers each with the ids `group_list_filters` lists for the viewer, the rule `GET /run-groups` uses, as kind `run_group_list` into `ctx.listedGroups`; a single-group grant (`run_group`) never adds to a list. The named query `runGroups.forSource` returns a source's rows in REST's order, newest first and then by group id. `useRunGroups` pages them in the client, and reads REST with its live subjects only until the replica delivers, while it is disconnected, or when a row will not parse. Every `useZeroRows` reader (boards, campaigns, issues, run group lists, run status) answers from REST while the replica is not connected, and after a reconnect shows rows only once they are delivered again. A group created or shared after the last permission re-check reaches the list at the next one (every 5 s), once its stored row is written; this is the lag a derived display may have, as with the counts. The handler no longer bounds `allowed` at 200, because a list grant is built per source on the server and the request cap bounds the rest.

## Read grants

Since 2026-11-15 Postgres keeps, in the commit that changes what decides it, who may read each row Zero serves. Zero does not read these rows yet: `/sync/authorize` and its 5-second re-checks still decide every read, and a second change (B2) moves the Zero filter onto them once the account check below shows 0 mismatches in production.

- `zero_read_grants(grantee, kind, resource_id, allow)` holds one row per grantee and served id. A grantee is an account id, `*` (every active account), `class:member` or `class:admin`; `zero_grantees(grantee, user_id)` maps each active account to itself, `*` and its class. `allow` defaults to true; a false row is one account's deny, which wins over its class's allow. An account reads an id when one of its grantees has an allow row for it and it has no deny row of its own (`granted_to`). B2's filter has the same shape: `exists(allow for my grantees) and not exists(deny for me)`.
- The kinds are the rows of `GRANT_KINDS` in `services/api/src/ge_api/services/zero_grants.py`, each with the read rule the permission endpoint uses, every id, the subjects that change it, and its holders. Holders are the accounts named by owner and share columns (contributor, sharers, submitter, launcher, benchmark people, saved-group creators, and any account with its own row on a trial, run or task a stored page covers). No rule is evaluated per account on a write: for the ids a write reaches, the projector runs the member and admin probes once and writes a class row, then runs each holder's own rule over the ids it holds. A holder that reads more than its class gets its own allow; a holder its class admits but its rule refuses gets a deny. The stored leaderboard page needs denies: a page is served only to a viewer who sees exactly what it covers, so a holder who sees a run the benchmark owner does not (its own owner-only or draft run) reads it live. The owner itself never gets one: `viewer_sees_no_extra_run` returns early for the owner. A run reads through its lineage (a retry, a judge's re-grade, a source-agent job reads as the run it came from), so every job and trial fan-out also reaches each job descended from what it reached (`_descendants`); without it, unsharing a benchmark left the sharer's allow on every re-grade of its runs.
- `GRANT_INPUTS` in `services/api/src/ge_api/db/zero_grant_inputs.py` lists every table a rule reads; the migration installs a trigger on each that queues subjects into `zero_grant_dirty`, and a `before_commit` listener flushes the commit's pending writes and settles an async session's subjects in the same commit. A settle error fails the commit, so a revoke never lands while its allow stays; a row another commit wrote since this one read it is upserted, not a key error. A commit that bypasses the listener is settled by the `zero-grant-reconcile` row of the shared reconcile, whose first pass after the migration drains `all:` (the backfill). A deleted row queues its own id as a subject; since a subject's fan-out finds only rows that still exist, `settle` also rewrites every named id that still holds grant rows, and `all:` includes every held id, so a purge removes its grants. An account or role change (`user:`, `role:`) syncs grantees and regrants only the ids the account holds, since only holders get their own rows; it runs no rule over every id.
- Two checks, split by what each proves. Each reconcile pass re-derives what the projector writes (probes, holder allows and denies) for every id and logs per kind the stored rows it would not write and the rows it would write that are missing (`projection_drift`); its cost grows with ids and holders, not accounts, and it catches a missed trigger or a lost write. The per-account invariant, that every account outside the holders answers as its class's probe, is proved by `account_drift`, which compares each active account's effective grants with the rule over every id. It runs once per deployment as `ZeroGrantCheckWorkflow` (`zero-grant-check.<deployment>`), started by the first control worker of a deployment with no finished check; it first settles every queued subject, the migration's `all:` included, waiting on any drain the reconcile is running, so a check that starts before the first reconcile pass does not compare an empty table; then one transaction per account, and a retried attempt resumes after the last account its heartbeat reported. Its result is a `zero_grant_checks` row (accounts, kinds, mismatches, and per kind the extra and missing reads). B2's gate is the latest row: `SELECT * FROM zero_grant_checks ORDER BY finished_at DESC LIMIT 1` must show 0 mismatches. A hand rerun starts the same workflow under another id: `temporal workflow start --type ZeroGrantCheckWorkflow --task-queue ge-runs-control.<deployment> --workflow-id zero-grant-check.<deployment>.<date> --input '{"heartbeat_seconds": 120}'`.

## Server authorization experiment

The isolated `services/zero/proof/auth-events.ts` experiment (2026-11-05) applies a
source-hash-checked `proof/auth-events-patch.ts` patch to Zero 1.11.3 in its own
worktree; the production image copies only `src`. The patcher rejects roots outside
`.worktrees` before writing; proof cleanup attempts every owned resource and reports
close failures. An installation carrying an earlier patch must be restored with
`npm ci` before applying a newer one. Its access transaction
bumps a published fixture revision. The cache compares revisions from the old and
new SQLite snapshots before delivering any data changes, clears cached permission
filters and runs connection validation plus full retransforms under its existing
lock. Failed authorization retains cached rows and blocks new data until a retry
succeeds; verified token expiry uses one deadline and an outgoing-send check.

Two fixed-token clients on Node 24.22.1 and native Postgres 18.6 made 12 actual
authorization calls per quiet 16-second baseline window and zero in each of three
patched windows, with equal data. A normal comparison requires windows and
successful baseline reads from each client. Same-transaction revoke/write, user disable,
outage recovery, principal mismatch and cache restart catch-up passed. The expiry
proof waits for an allowed control to receive a later write before checking the
expired clients. Valid fixture tokens with missing, unsafe or past server expiry
metadata must receive the deadline guard's rejection and no row.

Two independent raw sockets in one client group also passed: the error frame
arrived 0 ms after expiry in one run and 103 ms after expiry in a later barrier run;
those runs did not timestamp socket closure. A later run observed the close event
101 ms after expiry. The proof accepts a close from 0 to less than 1000 ms after
expiry; its valid peer
received a later write without another authorization call. Revocation delivered
a row deletion and withheld later writes; disabling the user closed that peer.
The proof waits for an allowed user in a separate group to receive each later
write before checking the denied wire. The raw clients validate text frames
against the pinned downstream schema, decode pokes with `PokeHandler`, and never
refresh auth or reconnect.

The busy-lock case pauses both outgoing sends before the deadline check while a
real ViewSyncer operation holds its lock, queues another WAL write and releases
after token expiry. The expired socket must receive neither write while its
valid peer receives both. Assertions retain raw wire bytes as well as decoded
pokes because disconnect clears `PokeHandler` buffers. The proof waits for the
expired socket to close before checking its wire, and requires the later disabled
socket to be open before disablement and closed before its own expiry. This barrier
belongs only to the proof. The warm fixed-token fixture fails if setup misses
its verified deadline; it does not promise acceptance under arbitrary host load.

The launcher retains its five-second authorization checks; publication
fingerprints follow committed notifications and listener reconnect. The fixture
revision changes every
client group and is not a production invalidation design: production must target
affected subjects/resources without resetting unrelated benchmarks. Python expiry
metadata must cover token refresh and demotion, which the fixed-token proof does
not exercise. Durable demanded-owner Analyze rebuild retries remain required
before removal, as does hosted acceptance of the implemented publication notifications
and startup/reconnect fingerprints.
The experiment does not verify Cloud SQL, Linux runtime images or browser delivery.
