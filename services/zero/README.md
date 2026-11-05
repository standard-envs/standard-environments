# Self-hosted Zero display pilot

Zero is a read replica for task/trial display metadata and prepared task content. Cloud SQL remains authoritative, all mutations use the existing API, and large playback chunks stay on the bounded authenticated REST path.

The exact `@rocicorp/zero` pin is **1.11.1**, published **2026-10-19T12:12:39.488Z**, resolved on 2026-11-03 from the npm registry. The lockfile was resolved with `npm install --before=2026-10-20T00:00:00Z`; dependencies meet the repository's 14-day cutoff. The service pins `npm@10.9.8`, [released 2026-03-27](https://github.com/npm/cli/releases/tag/v10.9.8), matching the npm inside Zero's upstream image. Since 2026-10-26 the image runs that npm under `.nvmrc`'s Node 24.22.1 instead of the upstream Node 22.23.1; use Node 24.22.1 locally too, not the workstation's Node 26.

## Identity and authorization

The main API must explicitly set `GE_API_ZERO_ENABLED=true` and a dedicated `GE_API_ZERO_SIGNING_SECRET` of at least 32 bytes. This signing secret stays on the API, differs from `ZERO_ADMIN_PASSWORD`, and is never sent to Zero or the browser. Set `NEXT_PUBLIC_GE_ZERO_URL=https://<zero-hostname>` when building the web image; the hosted image builder forwards that one declared build argument, and an absent URL leaves the pilot off.

The browser obtains a dedicated five-minute sync token from the authenticated `/sync/token` API bridge. WorkOS credentials stay on the web server. Zero forwards that scoped token to this service, which submits at most 100 exact resource IDs to `/sync/authorize`; Python resolves the current principal and applies the same task, trial, private-evidence and recursive benchmark grants as normal REST reads.

Every named query filters by the allowed subset the API answers, carried in the query context, and joins no authorization table. The permission endpoint is read-only: it answers, per request, which of the asked ids the verified viewer may read, and stores nothing. Retransforms and revalidation run every five seconds (`launcher.ts`), so the endpoint is asked again and a row the viewer may no longer read leaves the client within about that time plus replication lag. Measured with zero-cache 1.10.0 and a 5 s interval: a revoked row left after 4.0 s; with the endpoint down the cached rows stay (no answer is not a denial), and the web hook treats a connection that is not `connected` as no page. A 401 or 403 disconnects the client. Previously downloaded content cannot be recalled from a disconnected device.

Named query registry: `analyses.files`, `leaderboards.page`, `tasks.get`, `tasks.viewport`, `tasks.display`, `trials.get`, `trials.viewport`, `trials.display`, `jobs.get`, `jobs.viewport`, `runGroups.get`, and `runGroups.viewport`. General catalog discovery, capability flags, mutation controls and historical transcript chunks stay in REST. Prepared content requires projector version 1; trial metadata also requires scrub version 1. Source/scrub changes delete stale projections transactionally before replacement. Vendor usage telemetry is disabled by the launcher. Zero 1.10 also disables client analytics internally. Both legacy schema features are disabled; the app's default legacy permission set grants no rows. `ZERO_ENABLE_CRUD_MUTATIONS=false`, and the query server has no mutate handler.

`schema.ts`, `queries.ts` and `kinds.ts` are shared with the web client. `kinds.ts` lists the resource kinds the handler sends to the permission endpoint and the context list each fills; the next kind is a row there and a row in the API's `READ_KINDS` (`services/api/src/ge_api/services/sync_reads.py`). The web consumer validates the stored page with its runtime schema.

## Cloud SQL connection

`launcher.ts` owns Google's Node connector and the official Zero process tree. Google's `Connector.startLocalProxy` API adapts its IAM/TLS connection into a mode-0700 Unix socket used by Zero's postgres.js driver, which has no supported direct Cloud SQL connector integration. This socket is inside the application runtime; there is no external proxy process, sidecar, database TCP listener or relaxed connector policy. `sslmode=disable` covers only the local Unix socket; the connector owns authenticated TLS to Cloud SQL. The launcher terminates the query/cache children and connector together. It creates operator SQLite storage in its own temporary directory beside the configured replica on the data volume and removes that directory on shutdown. Child `SQLITE_TMPDIR` and `TMPDIR` use that same directory so SQLite index-sort spills stay on the replica disk with a read-only container root.

The pinned postgres.js 3.4.7 driver, the exact version `@rocicorp/zero` depends on and held to it by `cli/tests/test_aikido_dependency_floors.py` (Dependabot leaves it to the Zero bump: when Zero's own pin changes, move ours in that pull request, which the test fails until you do), selects a Unix socket from `PGHOST`, not a URI `host` query parameter. The launcher gives its children hostless database URIs plus the private socket directory in `PGHOST`, port 5432 in `PGPORT`, and the IAM database identity in `PGUSER` and `PGUSERNAME`. This applies equally to upstream, CVR and change databases; a `localhost` URI authority would override `PGHOST` and attempt TCP instead.

The production authorization URL is the web server’s narrow `/api/zero/authorize` bridge to its loopback Python API. The bridge forwards only the dedicated bearer token and resource body; it does not require or forward a WorkOS session. The API still validates the token and live principal.

The PostgreSQL REPLICATION role is privileged infrastructure: logical decoding can expose WAL beyond ordinary SELECT grants. The publication allowlist limits the configured cache payload, not the authority of a compromised replication credential. Production enablement requires explicit acceptance of that role and the logical-decoding restart.

The dedicated VM service account receives only Cloud SQL client/instanceUser, log writer, its own environment secret, and registry read access. It does not receive API runtime access to CAS, WorkOS, KMS or provider credentials. `infra/zero/bootstrap.py` applies `bootstrap.sql` through the existing Python connector as an explicitly configured migrator. The SQL grants column-scoped reads plus the replication/database-schema privileges Zero requires. It creates an explicit publication: safe task/trial columns, prepared display rows and the stored leaderboard page rows. It never publishes job configuration, launch requests, raw task metadata, `trials.harbor_payload`, credentials, queue payloads or playback chunks.

## Run and validate

```sh
cd services/zero
npm ci
npm run type-check
npm test
```

For isolated local development, export `ZERO_UPSTREAM_DB` naming a loopback `ge_test*` database with `wal_level=logical`, `GE_ZERO_AUTHORIZE_URL=http://127.0.0.1:8001/sync/authorize`, and `ZERO_REPLICA_FILE` inside a repository-owned local data directory. `npm start` launches query port 4870 on loopback and Zero port 4848. Production requires `GE_API_CLOUD_SQL_INSTANCE`, `GE_ZERO_DATABASE_USER`, `GE_ZERO_DATABASE_NAME`, `GE_ZERO_AUTHORIZE_URL`, and `ZERO_ADMIN_PASSWORD`; see `infra/zero/env.example`.

Local web development needs no install here: `mise run web` and the web checks link each package the shared sources import to web's copy (`make services/zero/node_modules`). `npm ci` above is for running this service. The hosted web image stages the shared Zero sources declared in [`images/web/Dockerfile`](../../images/web/Dockerfile), using its pinned Zero/Zod packages to compile them.

The merge chain builds the image (`scripts/build_hosted_image.py zero`); for a local build use `docker build -f services/zero/Dockerfile -t IMAGE .` from the repository root. The base is the official Zero image at the npm pin's version (1.11.1), so its SQLite native runtime matches the cache version; `web/package.json` pins the same client version, and `cli/tests/test_aikido_dependency_floors.py` fails when the three differ. Dependabot's `zero` group moves both npm pins in one pull request; the base tag and its digest (`docker buildx imagetools inspect ghcr.io/rocicorp/zero:<version>`) move in that pull request by hand, since GHCR gives Dependabot no publish date to apply its 14-day cooldown to. The pilot image still needs an actual Linux build and provider-flow test before deployment acceptance; a TypeScript check does not prove replication.

## Stored custom-benchmark leaderboard pages

`leaderboards.page` reads one `analyze_group_stats` row: the page the board refresh stored for a saved group and partition (`page`, the API's own `BenchmarkLeaderboardPage`), the row orders for every sortable column (`page_orders`), the flags `scores_updating` and `scores_stale` that a trigger on `score_refresh_queue` keeps equal to `scores_state`, and `computed_at`. The query filters on the row's `page_id` being in the list the permission endpoint answered; the id derives from the trials, runs and tasks the page covers, so a refresh that changes coverage changes the id and the viewer is checked again. A client evaluating the query without the server's list does not apply the id filter. The measured cost of one 422 KB page row is in `okf/architectures/zero-display-sync.md`.

`analyses.files` pages one ready analysis's `analysis_files` rows by `path`, 1,000 at a time (`ANALYSIS_FILE_PAGE`, `after` = the last path of the previous page). Narrative rows need the `analysis` grant and evidence rows the `analysis_evidence` grant; a client evaluating the query without the server's lists falls back to the requested id. File contents stay in REST.

The client uses a memory-only Zero replica; a full reload is not an offline persistent-cache guarantee.

A schema change reaches an existing pilot through the merge chain alone (publication, image and replica resync); see "Schema changes ship with the merge" in `infra/zero/README.md`. After editing `schema.ts` run `npm run publication` and commit `publication.json`.
