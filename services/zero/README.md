# Self-hosted Zero display pilot

Zero is a read replica for task/trial display metadata and prepared task content. Cloud SQL remains authoritative, all mutations use the existing API, and large playback chunks stay on the bounded authenticated REST path.

The exact `@rocicorp/zero` pin is **1.10.0**, published **2026-10-09T11:33:59.661Z**, resolved on 2026-10-26 from the npm registry. The lockfile was resolved with `npm install --before=2026-10-12T15:24:50Z`; dependencies meet the repository's 14-day cutoff. The service pins `npm@10.9.8`, [released 2026-03-27](https://github.com/npm/cli/releases/tag/v10.9.8), matching npm in the pinned Linux image's Node 22.23.1 runtime. Use that supported runtime instead of the workstation's Node 26.

## Identity and authorization

The main API must explicitly set `GE_API_ZERO_ENABLED=true` and a dedicated `GE_API_ZERO_SIGNING_SECRET` of at least 32 bytes. This signing secret stays on the API, differs from `ZERO_ADMIN_PASSWORD`, and is never sent to Zero or the browser. Set `NEXT_PUBLIC_GE_ZERO_URL=https://<zero-hostname>` when building the web image; the hosted image builder forwards that one declared build argument, and an absent URL leaves the pilot off.

The browser obtains a dedicated five-minute sync token from the authenticated `/sync/token` API bridge. WorkOS credentials stay on the web server. Zero forwards that scoped token to this service, which submits at most 100 exact resource IDs to `/sync/authorize`; Python resolves the current principal and applies the same task, trial, private-evidence and recursive benchmark grants as normal REST reads.

Every named query restricts its IDs to the API's allowed subset and joins `sync_read_grants` for that verified account to the current singleton `sync_authorization_epoch.version`. Authorization-affecting transactions advance the epoch; the old join stops matching and Zero removes its rows when that transaction replicates. Retransforms run every five seconds to refresh grants for resources that remain readable. Authorization changes can briefly empty a view for everyone; this conservative pilot trades uninterrupted display for reuse of Python's full permission contract. Network/replication lag still bounds removal, as for every replicated authorization design. Previously downloaded content cannot be recalled from a disconnected device.

Named query registry: `analyses.files`, `comparisons.page`, `tasks.get`, `tasks.viewport`, `tasks.display`, `trials.get`, `trials.viewport`, `trials.display`, `jobs.get`, `jobs.viewport`, `runGroups.get`, and `runGroups.viewport`. General catalog discovery, capability flags, mutation controls and historical transcript chunks stay in REST. Prepared content requires projector version 1; trial metadata also requires scrub version 1. Source/scrub changes delete stale projections transactionally before replacement. Vendor usage telemetry is disabled by the launcher. Zero 1.10 also disables client analytics internally. Both legacy schema features are disabled; the app's default legacy permission set grants no rows. `ZERO_ENABLE_CRUD_MUTATIONS=false`, and the query server has no mutate handler.

`schema.ts`, `queries.ts` and `comparison.ts` are shared with the web client. The comparison module validates viewport arguments and caps canonical request keys at 2,048 UTF-8 bytes; Python uses the same UTF-16 candidate ordering as JavaScript. The web consumer validates the returned display envelope with its runtime schema. Grant/epoch tables participate in `EXISTS` predicates without being returned as related data; no public query exposes the authorization tables themselves.

## Cloud SQL connection

`launcher.ts` owns Google's Node connector and the official Zero process tree. Google's `Connector.startLocalProxy` API adapts its IAM/TLS connection into a mode-0700 Unix socket used by Zero's postgres.js driver, which has no supported direct Cloud SQL connector integration. This socket is inside the application runtime; there is no external proxy process, sidecar, database TCP listener or relaxed connector policy. `sslmode=disable` covers only the local Unix socket; the connector owns authenticated TLS to Cloud SQL. The launcher terminates the query/cache children and connector together. It creates operator SQLite storage in its own temporary directory beside the configured replica on the data volume and removes that directory on shutdown. Child `SQLITE_TMPDIR` and `TMPDIR` use that same directory so SQLite index-sort spills stay on the replica disk with a read-only container root.

The pinned postgres.js 3.4.7 driver, the exact version `@rocicorp/zero` depends on and held to it by `cli/tests/test_aikido_dependency_floors.py` (Dependabot leaves it to the Zero bump), selects a Unix socket from `PGHOST`, not a URI `host` query parameter. The launcher gives its children hostless database URIs plus the private socket directory in `PGHOST`, port 5432 in `PGPORT`, and the IAM database identity in `PGUSER` and `PGUSERNAME`. This applies equally to upstream, CVR and change databases; a `localhost` URI authority would override `PGHOST` and attempt TCP instead.

The production authorization URL is the web server’s narrow `/api/zero/authorize` bridge to its loopback Python API. The bridge forwards only the dedicated bearer token and resource body; it does not require or forward a WorkOS session. The API still validates the token and live principal.

The PostgreSQL REPLICATION role is privileged infrastructure: logical decoding can expose WAL beyond ordinary SELECT grants. The publication allowlist limits the configured cache payload, not the authority of a compromised replication credential. Production enablement requires explicit acceptance of that role and the logical-decoding restart.

The dedicated VM service account receives only Cloud SQL client/instanceUser, log writer, its own environment secret, and registry read access. It does not receive API runtime access to CAS, WorkOS, KMS or provider credentials. `infra/zero/bootstrap.py` applies `bootstrap.sql` through the existing Python connector as an explicitly configured migrator. The SQL grants column-scoped reads plus the replication/database-schema privileges Zero requires. It creates an explicit publication: safe task/trial columns, prepared display rows and grant/epoch rows. It never publishes job configuration, launch requests, raw task metadata, `trials.harbor_payload`, credentials, queue payloads or playback chunks.

## Run and validate

```sh
cd services/zero
npm ci
npm run type-check
npm test
```

For isolated local development, export `ZERO_UPSTREAM_DB` naming a loopback `ge_test*` database with `wal_level=logical`, `GE_ZERO_AUTHORIZE_URL=http://127.0.0.1:8001/sync/authorize`, and `ZERO_REPLICA_FILE` inside a repository-owned local data directory. `npm start` launches query port 4870 on loopback and Zero port 4848. Production requires `GE_API_CLOUD_SQL_INSTANCE`, `GE_ZERO_DATABASE_USER`, `GE_ZERO_DATABASE_NAME`, `GE_ZERO_AUTHORIZE_URL`, and `ZERO_ADMIN_PASSWORD`; see `infra/zero/env.example`.

Local web development also needs `npm ci --prefix services/zero` to resolve shared-source imports. The hosted web image stages the shared Zero sources declared in [`images/web/Dockerfile`](../../images/web/Dockerfile), using its pinned Zero/Zod packages to compile them.

The merge chain builds the image (`scripts/build_hosted_image.py zero`); for a local build use `docker build -f services/zero/Dockerfile -t IMAGE .` from the repository root. The base is the official Zero image at the npm pin's version (1.10.0), so its SQLite native runtime matches the cache version; `web/package.json` pins the same client version, and `cli/tests/test_aikido_dependency_floors.py` fails when the three differ. Dependabot's `zero` group moves both npm pins in one pull request; the base tag and its digest (`docker buildx imagetools inspect ghcr.io/rocicorp/zero:<version>`) move in that pull request by hand, since GHCR gives Dependabot no publish date to apply its 14-day cooldown to. The pilot image still needs an actual Linux build and provider-flow test before deployment acceptance; a TypeScript check does not prove replication.

## Prepared custom-benchmark comparisons

`comparisons.page` accepts a bounded route/selection key, without a settings-revision lookup. The authorization bridge resolves the current viewer, reuses benchmark/evidence policies, and registers at most 32 active keys per viewer and 256 in total. The control worker reuses the existing scorer and observability readers; it publishes a versioned page, safe benchmark/group display and up to eight supported selected-row numeric snapshots, capped at 4 MiB. Unsupported out-of-page selections retain their existing Metrics REST path. Authorized unavailable rows expose their captured source version without a document, refreshing REST fallback caches after source changes; ready rows use the document's published source version until replacement. Analysis text/history, public catalog discovery and other lists remain REST.

`analyses.files` pages one ready analysis's `analysis_files` rows by `path`, 1,000 at a time (`ANALYSIS_FILE_PAGE`, `after` = the last path of the previous page). Narrative rows need the `analysis` grant and evidence rows the `analysis_evidence` grant; a client evaluating the query without the server's lists falls back to the requested id. File contents stay in REST.

Source-table triggers dirty only dependent benchmark requests, including OLD/NEW task families and retry/regrade job descendants. Ordinary grade/metric changes keep the last consistent authorized page while one leased rebuild replaces it atomically. Generation, lease and live authorization epoch must still match at publication. Any permission-epoch change withholds the old page until a fresh publication; conservative topology/membership epoch bumps can therefore briefly interrupt display. Deletion/purge clears affected documents synchronously. Benchmark/viewer deletion cascades requests, and a benchmark with admitted deletion cannot register or rebuild.

The detail header shares its default viewport with matching child views, producing one subscription and renewal per shared key; different selected-Metrics/page keys stay separate. Mounted requests renew with an authenticated key-only heartbeat every 60 seconds; observed grant loss requests immediate renewal with bounded retry. Neither renewal scores nor gates rendering. Requests expire after ten inactive minutes, and a continuously failing dirty rebuild clears its old document on the first worker cleanup after ten minutes from its first dirty event; cleanup runs every 60 seconds. Preparation is serial with a ten-second deadline and five attempts before a later active renewal can retry. The client uses a memory-only Zero replica; a full reload is not an offline persistent-cache guarantee.

A schema change reaches an existing pilot through the merge chain alone (publication, image and replica resync); see "Schema changes ship with the merge" in `infra/zero/README.md`. After editing `schema.ts` run `npm run publication` and commit `publication.json`.
