# Self-hosted Zero display pilot

Zero is a read replica for task/trial display metadata and prepared task content. Cloud SQL remains authoritative, all mutations use the existing API, and large playback chunks stay on the bounded authenticated REST path.

The exact `@rocicorp/zero` pin is **1.12.0**, published **2026-11-12T11:06:54.833Z**. `npm install --save-exact --before=2026-11-17T00:00:00Z @rocicorp/zero@1.12.0` under npm 11.19.1 refreshes the lock. `packageManager` pins npm 11.19.1, the npm Node 24.22.1 bundles, so Dependabot's lock rewrites use npm 11 and keep the native packages' Linux `libc` metadata. The service image runs the upstream npm 10.9.9 with the repository's Node 24.22.1. The `analyze-query` executable was removed upstream in 1.12. Use [`runAnalyzeCLI`](https://zero.rocicorp.dev/docs/debug/analyze-query-cli) from a script.

## Identity and authorization

The main API must explicitly set `GE_API_ZERO_ENABLED=true` and a dedicated `GE_API_ZERO_SIGNING_SECRET` of at least 32 bytes. The Zero service holds the same value in its own environment, so its query server checks a sync token itself (`src/token.ts`); the secret differs from `ZERO_ADMIN_PASSWORD` and is never sent to the browser. Set `NEXT_PUBLIC_GE_ZERO_URL=https://<zero-hostname>` when building the web image; the hosted image builder forwards that one declared build argument, and an absent URL leaves the pilot off.

The browser obtains a dedicated five-minute sync token from the authenticated `/sync/token` API bridge. WorkOS credentials stay on the web server. Zero forwards that scoped token to this service, which checks its signature, issuer, audience and expiry (`src/token.ts`; `services/api/tests/test_sync_token_zero_check.py` holds it to the token the API mints) and reads the account's stored permission list, `users.permissions`, by primary key with its own database login (`src/permissions.ts`). An account with no list, which is every unknown or deactivated one, is answered 401. The web client supplies its token with its user ID on connect and renewal. The signed-out landing client omits both. When Zero's built-in JWT verification is configured, 1.12 rejects a claimed `userID` without a token.

Every query in the registry (`src/queries.ts`) matches that list against the keys stored beside the rows it reads: a run (`runListKeys`), run group (`runGroupKeys`), task (`taskKeys`), trial (`trialKeys`), Analyze board (`analyzeBoardKeys`), a published benchmark's shared Analyze answer (the `key` of `publicAnalyzeBoards` and `publicAnalyzeStates`), stored leaderboard page (`analyzePageKeys`) or campaign (`campaignKeys`). No request calls Python. `viewer.generation` takes no argument: it reads the token's own account row, whose `permissionsGeneration` tells an open tab that its list changed, and the tab then asks `/sync/token` for a fresh token.

A query joins the key table of its rows and no other authorization table. A row whose own keys change (a share ended, a benchmark unpublished) leaves an open view as that key row's delete replicates. A changed list reaches an open view by event: the commit that changes it moves `permissionsGeneration`, the tab mints a fresh token, and zero-cache transforms its queries again with the new list. Neither auth interval is set (`zeroEnvironment` in `src/config.ts`), so zero-cache keeps its own 300 s token check, and a tab that ignores the event keeps what its list gave it until its five-minute token expires. While the list cannot be read the request is answered 503 and cached rows stay (no answer is not a denial), and the web hook treats a connection that is not `connected` as no page. A 401 disconnects the client. Previously downloaded content cannot be recalled from a disconnected device.

Named query registry: `src/queries.ts` (for example `tasks.display`, `trials.display`, `jobs.viewport` and `runGroups.forSource`); the entity `get` and `viewport` queries no page called were removed on 2026-11-06. General catalog discovery, capability flags, mutation controls and historical transcript chunks stay in REST. Prepared content requires projector version 1; trial metadata also requires scrub version 1. Source/scrub changes delete stale projections transactionally before replacement. Vendor usage telemetry is disabled by the launcher. Zero 1.10 also disables client analytics internally. Both legacy schema features are disabled; the app's default legacy permission set grants no rows. `ZERO_ENABLE_CRUD_MUTATIONS=false`, and the query server has no mutate handler.

A request with no bearer takes its own branch in `handler.ts`: `public-schema.ts` names the one table and the two queries a signed-out client may read (`publicBenchmark.page`, `publicBenchmark.runs`), the answer is built with no call to Python, and any other name is 401. `landing/src/lib/public-benchmark/schema.ts` is a byte-equal copy, held by `tests/public-schema.test.ts`.

`schema.ts` and `queries.ts` are shared with the web client. A new kind of row gets a key table beside it, written by the API in the commit that changes who may read the row, and a query that joins it. The web consumer validates the stored page with its runtime schema.

## Cloud SQL connection

`launcher.ts` owns Google's Node connector and the official Zero process tree. It dials the instance's public address unless `GE_API_CLOUD_SQL_IP_TYPE=private`, which the Zero VM sets because it sits on the instance's network. `serveConnector` (`cloud-sql-proxy.ts`) asks `Connector.getOptions` for the IAM/TLS stream and `serveCloudSql` serves it on a mode-0700 Unix socket used by Zero's postgres.js driver, which has no supported direct Cloud SQL connector integration. Each connection gets its own stream through `stream.pipeline`, so a reset, or a stream the connector cannot open, ends only that connection; once shutdown begins, the resets the children's own exits cause are no longer logged. The connector's own `startLocalProxy` let one Zero child's reset end the launcher (STA-233). This socket is inside the application runtime; there is no external proxy process, sidecar, database TCP listener or relaxed connector policy. `sslmode=disable` covers only the local Unix socket; the connector owns authenticated TLS to Cloud SQL. The launcher terminates the query/cache children and connector together. It creates operator SQLite storage in its own temporary directory beside the configured replica on the data volume and removes that directory on shutdown. Child `SQLITE_TMPDIR` and `TMPDIR` use that same directory so SQLite index-sort spills stay on the replica disk with a read-only container root.

The pinned postgres.js 3.4.7 driver, the exact version `@rocicorp/zero` depends on and held to it by `cli/tests/test_aikido_dependency_floors.py` (Dependabot leaves it to the Zero bump: when Zero's own pin changes, move ours in that pull request, which the test fails until you do), selects a Unix socket from `PGHOST`, not a URI `host` query parameter. The launcher gives its children hostless database URIs plus the private socket directory in `PGHOST`, port 5432 in `PGPORT`, and the IAM database identity in `PGUSER` and `PGUSERNAME`. This applies equally to upstream, CVR and change databases; a `localhost` URI authority would override `PGHOST` and attempt TCP instead.

The query server reads `users.permissions` and the published `users.permissions_generation` together over the same socket, as the same database login: `infra/zero/bootstrap.py` and every migration's publication pass grant that login `SELECT` on `users (user_id, permissions)` (`SERVER_READS` in `services/zero/src/publication.ts`). `permissions` is in no publication, so no browser is sent it; `user_id` stays published beside `display_scrub_generation`, and `permissions_generation` joins them (a counter of list changes, not the list).

The PostgreSQL REPLICATION role is privileged infrastructure: logical decoding can expose WAL beyond ordinary SELECT grants. The publication allowlist limits the configured cache payload, not the authority of a compromised replication credential. Production enablement requires explicit acceptance of that role and the logical-decoding restart.

The dedicated VM service account receives only Cloud SQL client/instanceUser, log writer, its own environment secret, and registry read access. It does not receive API runtime access to CAS, WorkOS, KMS or provider credentials. `infra/zero/bootstrap.py` applies `bootstrap.sql` through the existing Python connector as an explicitly configured migrator. The SQL grants column-scoped reads plus the replication/database-schema privileges Zero requires. It creates an explicit publication: safe task/trial columns, prepared display rows and the stored leaderboard page rows. It never publishes job configuration, launch requests, raw task metadata, `trials.harbor_payload`, credentials, queue payloads or playback chunks.

## Run and validate

```sh
cd services/zero
npm ci
npm run type-check
npm test
```

For isolated local development and every worktree stack, `mise run dev:zero` starts this service against the stack's own `ge_test*` database (`scripts/dev_zero.py`; the one-time Postgres setup and the commands are section 2a of [the worktree runbook](../../okf/runbooks/isolated-worktree-dev-stack.md)). It checks `wal_level=logical` and the two roles, and creates the publication when the database has none. It sets `ZERO_UPSTREAM_DB`, `GE_API_ZERO_SIGNING_SECRET` (the value the stack's API reads, and it stops when that is unset or under 32 bytes), `ZERO_REPLICA_FILE` (the checkout's `.ge-data/zero/`), a `ZERO_ADMIN_PASSWORD` made for that start, and three ports that follow the web's `PORT`. It installs the packages when `npm ci` never ran, and runs `npm start` under `.nvmrc`'s Node until a TERM to the script stops it. Run bare, `npm start` takes query port 4870 on loopback and Zero port 4848. Production requires `GE_API_CLOUD_SQL_INSTANCE`, `GE_ZERO_DATABASE_USER`, `GE_ZERO_DATABASE_NAME`, `GE_API_ZERO_SIGNING_SECRET`, and `ZERO_ADMIN_PASSWORD`; see `infra/zero/env.example`.

Local web development needs no install here: `mise run web` and the web checks link each package the shared sources import to web's copy (`make services/zero/node_modules`). `npm ci` above is for running this service. The hosted web image stages the shared Zero sources declared in [`images/web/Dockerfile`](../../images/web/Dockerfile), using its pinned Zero/Zod packages to compile them.

The merge chain builds the image (`scripts/build_hosted_image.py zero`); for a local build, commit your change and run `uv run python scripts/build_hosted_image.py zero --no-push` from the repository root. It stages the inputs as committed at `HEAD`, passes the `GE_APK_SHA256_CA_CERTIFICATES_BUNDLE` build arg that the Dockerfile's bundle step checks, and loads the image locally; a bare `docker build` of the Dockerfile stops at that step. The base is the official Zero image at the npm pin's version, so its SQLite native runtime matches the cache version. Web and landing pin the same version as zero-cache. `cli/tests/test_aikido_dependency_floors.py` checks all four pins. The [STA-112 rollout](../../okf/runbooks/main-vm.md#4-release) ships Zero and web before the separately deployed landing client. Dependabot's `zero` group moves all three npm pins in one pull request; the base tag and its digest (`docker buildx imagetools inspect ghcr.io/rocicorp/zero:<version>`) move in that pull request by hand, since GHCR gives Dependabot no publish date to apply its 7-day cooldown to. The pilot image still needs an actual Linux build and provider-flow test before deployment acceptance; a TypeScript check does not prove replication.

## Stored custom-benchmark leaderboard pages

`leaderboards.page` reads one `analyze_group_stats` row: the page the board refresh stored for a saved group and partition (`page`, the API's own `BenchmarkLeaderboardPage`), the row orders for every sortable column (`page_orders`), the flags `scores_updating` and `scores_stale` that a trigger on `score_refresh_queue` keeps equal to `scores_state`, and `computed_at`. The query returns the row only when its page version (`analyzePageKeys`, by board and `page_id`) holds one of the viewer's keys; the id derives from the trials, runs and tasks the page covers, so a refresh that changes coverage changes the id, and the commit that stores the page writes that version's keys. A client evaluating the query without the server's list applies no key filter. The measured cost of one 422 KB page row is in `okf/architectures/zero-display-sync.md`.

`leaderboards.readerPage` and `leaderboards.readerModelPage` serve direct shares
under [ADR-0129](../../okf/adrs/adr-0129-reader-page-grants.md#delivery-through-zero).
Pass the page's `readerBenchmarkId` with the board and page version when
requesting its evidence through `leaderboards.evidence` or `leaderboards.evidenceParts`.

## Shared Analyze answers of a published benchmark

`analyzeBoards.publicSelection` reads one `public_analyze_boards` row by selection (a benchmark with `settingsId`, or with `groupId` and `partitionId`, the default partition when that is null) under the viewer's keys, with its main and judge document parts. `analyzeBoards.publicView` and `analyzeBoards.publicValues` read the same row with those parts split in two: the parts a page opens from and the judge pairing, then the main board's other parts with its compact values in place of its cells (ADR-0089). `analyzeBoards.publicState` reads the selection's `public_analyze_states` row, which carries no parts. The worker writes both under `audience:signed_in` (ADR-0061), and a withdrawal deletes the grant row at commit, which takes it off an open view; the page's next read then answers under the viewer's own access (`okf/architectures/analyze-board.md`, Stored public benchmark status).

For non-public and public-proof-failed custom benchmarks (ADR-0125), `analyzeBoards.grantSelection`, `analyzeBoards.grantView`, `analyzeBoards.grantValues` and `analyzeBoards.grantState` read `analyze_board_grants` and `analyze_board_states` by `(ownerKind, ownerId)` and selection under the viewer's keys ordered by `(priority asc, key asc)`, excluding `bench:<ownerId>` and `org_member:*` whenever `ctx.keys` includes `bench_owner:<ownerId>`.

The client uses a memory-only Zero replica; a full reload is not an offline persistent-cache guarantee.

A schema change reaches an existing pilot through the release chain alone (publication, image, and a replica resync unless the change only adds); see "Schema changes ship with the release" in `infra/zero/README.md`. After editing `schema.ts` run `npm run publication` and commit `publication.json`.

## Server authorization experiment

`proof/auth-events.ts` tests a server authorization hook against the exact Zero
1.12.0 package. It requires an isolated worktree, its own `npm ci`, and an existing
loopback `ge_test_zero_events` database with logical WAL. SQLite and operator files
go under `~/.cache/ge-zero-events-proof`; retained logs may go in `.notes`.

Run with `.nvmrc`'s Node from `services/zero`, using an owned Postgres port:

```sh
export GE_ZERO_PROOF_DB=postgresql://ge:ge@127.0.0.1:5447/ge_test_zero_events
node --experimental-strip-types proof/auth-events.ts
GE_ZERO_EVENT_PROOF=1 node --experimental-strip-types proof/auth-events.ts
```

The first command records three quiet 16-second windows with the fixture's own
five-second maintenance schedule and requires successful authorization reads for
both clients in each window. The second applies `proof/auth-events-patch.ts`
to this worktree's installed package, verifies every source hash before writing,
and runs the same windows plus revocation, outage, reconnect and expiry cases.
It also checks that missing, unsafe or past server expiry metadata rejects a
valid fixture token before any row is delivered.
It refuses roots outside `.worktrees`, other package versions, modified source and
shared dependencies. Cleanup attempts each owned resource even if a close fails.
`npm ci` restores the original package; run it before applying a newer proof patch
to an installation carrying an earlier patch. The probe's schema has a separate
TypeScript project because the application declares its production schema as
Zero's default type: `node node_modules/typescript/bin/tsc -p proof/tsconfig.json`.
For the focused raw-socket case only, set `GE_ZERO_EVENT_PROOF=1`,
`GE_ZERO_PROOF_FOCUS=groups`, and `GE_ZERO_PROOF_WINDOWS=0`.

The fixture commits a revision with each access change. Zero compares revisions
from its old and new SQLite snapshots before delivering data changes, then uses
its existing connection validation and full query retransform. This avoids the
delivery race between Postgres notifications and logical replication. The hook
clears cached literal permission filters, retains client rows during an endpoint
outage, and pauses further data until authorization succeeds. Verified expiry
sets one deadline per socket; the outgoing send also checks it when a long
operation delays the timer.

On 2026-11-05, Node 24.22.1, Zero 1.11.1 and isolated native Postgres 18.6 produced
12 authorization calls in each baseline window and zero in each patched window,
with the same rows. Two clients used fixed tokens and never refreshed them.
Same-transaction revocation and data writes, user disablement, endpoint outages,
principal mismatch and restart catch-up passed. With the endpoint down and no
writes, both connections entered `needs-auth` 3 ms after expiry without another
authorization request. A later write was not seen within 500 ms; that run did not
confirm WAL delivery. The current proof waits for a separate allowed control.

On 2026-11-16 the patch's hashes were retaken for Zero 1.11.5 and only the patched
run was repeated, on Node 24.22.1 and the local Postgres's `ge_test_zero_events`.
It made zero authorization calls in each of its three windows and passed every case:
revocation, user disablement, outage, principal mismatch, reconnect, rejection of
missing, unsafe and past expiry, the busy-lock send fence, and same-group expiry
(socket closed 102 ms after expiry; both quiet clients reached `needs-auth` 4 ms
after expiry). The command and its result lines are in the pull request that made
this change.

The Zero 1.12.0 rehearsal on 2026-11-30 repeated both the unpatched and patched runs.
The unpatched cache made 12 authorization requests in each of three quiet windows.
The patched cache made zero in each window and passed the revocation, expiry,
outage recovery and restart checks.

A separate raw-WebSocket case placed two sockets in one client group, with
different fixed expiry times and independent message records. Earlier runs observed
an error frame 0 ms and 103 ms after expiry; they did not timestamp socket closure.
The later close-timestamp run observed closure 101 ms after expiry. The proof accepts
a close from 0 to less than 1000 ms after expiry and requires its valid peer to stay
open. A later write reached only that peer, without another authorization
read. Grant removal delivered a decoded row deletion; later writes while denied
delivered no row, and disabling the user closed the remaining socket. These
clients used Zero's pinned `PokeHandler` to decode frames and had no auth refresh
or reconnect code.

The loopback fixture also pauses both outgoing `pokeStart` sends while a real
ViewSyncer operation holds its lock. A second WAL write queues before the short
token expires. Releasing the send after expiry must deliver both writes to the
valid peer and neither to the expired socket. Assertions also retain raw binary
bytes, because disconnect can discard already-delivered `PokeHandler` buffers.
The barrier runs before the send fence and exists only in the proof patch;
the proof files do not enter the image.

This is a fixture experiment. The production launcher runs neither timer the
fixture replaces: it sets no authorization interval and learns of a publication
change by `LISTEN`. Before the hook replaces zero-cache's own 300 s token check,
production needs revisions scoped to the affected subject or resource, trusted
expiry from Python's token verifier with token refresh/demotion coverage, durable
retries for demanded Analyze rebuilds, and publication notifications with
startup/reconnect generation reads.
The fixture's global revision is unsuitable for production: unrelated benchmark
writes must not reset every active query. Cloud SQL, Linux images and browser
delivery were not tested by this experiment.
