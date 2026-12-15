---
type: architecture
title: "MCP server catalogue"
description: "The MCP servers extracted from benchmark images: their index rows, source archives in CAS, the read API and the admin push."
status: draft
tags: [mcp, catalog, harnesses, cas]
sources:
  - resource: "services/api/src/ge_api/services/mcp_catalog.py"
depends_on:
  - "okf/architectures/harness-library.md"
  - "okf/architectures/content-addressed-storage.md"
covers:
  - "services/api/src/ge_api/services/mcp_catalog.py"
  - "services/api/src/ge_api/routers/mcp_catalog.py"
  - "services/api/src/ge_api/db/tables/mcp_catalog.py"
  - "services/api/migrations/versions/20261205_mcp_catalog.py"
  - "services/api/tests/test_mcp_catalog.py"
  - "services/api/tests/test_mcp_catalog_api.py"
---

The catalogue lists the MCP servers extracted from benchmark images and bundles, one row each in `mcp_catalog_servers`, keyed by slug. A server's source is one gzip tar in shared CAS, packed and credential-scanned by the same `ge_cli_core.harness_package` functions the [harness library](harness-library.md) uses (`pack`, `scan_source`), so a catalogue archive and a private harness version have one format. The row holds the index columns (`name`, `group_name`, `language`, `transport`, `upstream`, `version_or_pin`, `tool_count`, `needs_credentials`), what the source says about itself (`description`, `license`, `tool_names`), the current archive's `digest` and `size_bytes`, and `updated_at`. `mcp_catalog_versions` records every digest a server has held, keyed by slug and digest, so a file link that names an older revision still opens the bytes it named. Migration `3d4d76e7d34b` creates both tables empty, after `b5d7e328da7d`.

The slug is `<group>-<name>` lowercased, with each run of characters other than letters and digits made one `-` (`bundles/enterprise-bench-l1-l2-v2` and `foo_bar` give `bundles-enterprise-bench-l1-l2-v2-foo-bar`). Two groups ship servers named `calendar` and two ship `filesystem`; the group prefix keeps them apart. Different pairs can still meet (`mcp-atlas`/`weather_data` and `mcp-atlas-weather`/`data`), so `ingest_server` refuses a server whose slug a row with another group and name already holds, naming that row, and a name and group with no letter or digit (an empty slug) are refused before any work.

`ge-ingest mcp-catalog-sync [--root PATH]` reads `index.tsv` under the root, which defaults to `GE_API_MCP_CATALOG_INDEX_ROOT` (unset by default; neither given exits 2). The file is read as plain tab-separated text with no quote characters, so a stray `"` in a cell stays text. A row whose `path` is relative resolves against the root. An absolute path is used as written and need not sit under the root, because the operator's index names servers on other mounts: on the 2026-12-05 extract, 24 of the 93 kept servers live under `/mnt/ge-xfs/scratch`. `SKIP_RULES` in `services/mcp_catalog.py` drops rows that are not catalogue servers: group `arco` (its world tools), group `bundles/mcp-repairbench` (the repair benchmark's deliberately broken copies), and any row whose notes match `not (an )?MCP\b`. On the 2026-12-05 extract that leaves 93 of 154 rows. Each kept server is collected with `local_files` (the CLI's collector, which skips `.gitignore`d files, dependency folders, live dotenv files and links, and reads through folder descriptors so a link swapped in mid-walk cannot redirect a read) and stored in its own transaction. The command prints `stored=`, `unchanged=`, `refused=` and `failed=` counts.

A server the credential scan flags is refused: it is not stored, its slug and the scan's reason print as `refused <slug>: <reason>`, and the command still exits 0, because the scan is the rule working (`CredentialsFound`). Any other failure, a storage or database error included, prints `failed <slug>: <reason>` to stderr, the sync goes on to the next server, and the command exits 1. On the 2026-12-05 extract the scan refuses four servers, so the catalogue lists 89: `enterpriseops-calendar`, `enterpriseops-drive` and `enterpriseops-teams` (credentials in their sample data) and `feedfeed-aws-mcp-server` (in its README). No allowlist exempts them.

`ingest_server` is the one write path, used by the sync and the push. It refuses an empty slug, a `tool_count` outside the column's int4 range and a source with no files, stores a blank `upstream` or `version_or_pin` as null, then scans, packs and hashes the files, derives the description, and compares the result with the stored row. When the row already holds the same digest and metadata it writes nothing, so rerunning the sync over an unchanged extract stores nothing and moves no `updated_at`. Otherwise it ends its read transaction, so no pooled connection waits on the upload, writes the archive to CAS only when the server has never held that digest, and upserts the row only where the stored row names the same group and name: a second first ingest that raced the read is refused (`already names another server`) rather than overwriting the first. It then records the version and commits.

`describe` reads only the server's own files, skipping test folders, test files (`test_*`, a `test.*` or `tests.*` file, `conftest.py`, `*.test.*`, `*.spec.*`) and `node_modules` for every field. Description and licence come from the shallowest manifest that declares them (a manifest that does not parse, one nested too deep for the parser included, is skipped): `package.json` (`description`, string `license`), `pyproject.toml` (`[project]` `description` and `license`, string or `{text}`), then `METADATA`/`PKG-INFO` (`Summary`, `License-Expression` or `License`). Only files with those four names are decoded for these fields (`_MANIFESTS`, since 2026-12-06, STA-502); no other collected file is decoded here. With no manifest description, the shallowest README's first prose paragraph is used, skipping fenced code, headings (an underlined title too), badges, HTML, tables and lists (numbered steps and `+` items too), with its whitespace joined. With no manifest licence, the first line of the shallowest `LICENSE`, `LICENCE` or `COPYING` is used. A README or licence file holding NUL bytes is not read, and NULs in a manifest value are dropped, because Postgres text refuses them. Tool names are the static registrations in `.py`, `.ts`, `.js` and `.mjs` files: `@mcp.tool("name")` or `@server.tool()` above a function, `Tool(name="name")`, and `.tool("name")` or `.registerTool("name")`. A server that builds its tools dynamically lists none. On the 2026-12-05 extract this finds a description for 54 of 93 servers, a licence for 47 and tool names for 44 (30 of them match the index's `tool_count`).

Every route needs a signed-in caller (`CurrentUser`) and answers `Cache-Control: private, no-store`, like the harness pages. `GET /mcp-catalog` returns a bare list of `McpServerRead` ordered by slug, and `GET /mcp-catalog/{slug}` returns one; the response field is `group`, read from the `group_name` column. `GET /mcp-catalog/{slug}/tree` returns a `SourceTree` with `kind="mcp"`, `view="original"`, the slug as `repository`, the digest as `revision`, and the shallowest README as the only entrypoint. `GET /mcp-catalog/{slug}/file?path=&revision=&raw=` previews or downloads one file through the same `file_response` the private harness versions use; a `revision` other than the current digest must be in `mcp_catalog_versions`, else 404. `GET` and `HEAD /mcp-catalog/{slug}/archive` return the current archive. OpenAPI lists the file route's `text/plain` and `application/octet-stream` bodies and the archive's `application/gzip`, the same declarations the harness source routes use. Tree, file and archive reads take the shared source admission slots in `routers/source_admission.py`, so they count against the same two archive slots per process as harness archive work.

`POST /mcp-catalog/servers` is admin only (`Admin`). It takes a gzip tar body and the index columns as query parameters: `name`, `group`, `language` and `transport` are required, and `upstream`, `version_or_pin`, `tool_count` and `needs_credentials` are optional. It unpacks the body as it arrives, as the harness upload does (`source_stream` in `services/harness_workers.py`), with no slot, compressed-size or time limit of its own (STA-489, 2026-12-12), and calls `ingest_server`. Every `ingest_server` refusal (a credential finding, an unsafe or empty archive, a slug another server holds, an empty slug, an out-of-range `tool_count`) answers 422 with the reason. The web bridge streams it as an upload route (`UPLOAD_ROUTES` and `uploadBodyLimit` in `web/src/lib/api-transport.ts`, and the `web/src/proxy.ts` matcher), sets no size limit on it, and adds no concurrency count or body-duration deadline (STA-499, 2026-12-12). The Node server still uses its default 300 s request timeout.

The MCP catalogue pages (`/mcp` and `/mcp/[slug]`, added in STA-475) show the server list, source browser, file/archive downloads and `[[environment.mcp_servers]]` TOML template through `web/src/data/mcp-catalog-client.ts`. The automatic sync workflow and `se mcp push`/`pull` (M2, below) use these read routes and `POST /mcp-catalog/servers`.

## M2: automatic sync and CLI

Archive GETs and file GETs with `raw=true` meter sent bytes as `mcp_pull`. They return
HTTP 402 when the caller's enrolled prepaid organization has no available credit.
Text previews and archive HEAD remain available. The CLI tells the caller to ask
an owner to add credit in Settings → Charges. [Transfer metering](../adrs/adr-0048-per-user-transfer-metering.md)

`McpCatalogSyncWorkflow` runs one `mcp_catalog_sync` activity on `ge-dataset-publish`; the activity reads `GE_API_MCP_CATALOG_INDEX_ROOT` and calls the same `sync_catalog` loop as `ge-ingest mcp-catalog-sync`. `TemporalDatasetWorkflowClient.start_mcp_catalog_sync` starts it with the stable id `mcp-catalog-sync`, `USE_EXISTING` and `start_signal="ask"`, so a trigger during a run runs one more pass; `ge-ingest mcp-catalog-start` starts that workflow by hand. The activity returns the stored/unchanged/refused/failed tally and fails the workflow, naming the servers, when any failed. On 2026-12-06 one full
local sync of the 93-row extract stored 89 servers, refused 4 credential-bearing ones and
took 7.6 s cold (7.2 s unchanged); the same 16,270,799 archive bytes uploaded from beast
to the CAS bucket in 1.8 s (9.2 MB/s), making 9.4 s end to end. The 2-minute activity
timeout leaves about 12.7x.

`se mcp push <dir>` scans the folder with the harness credential scan, packs it, and sends the gzip body to the admin `POST /mcp-catalog/servers` with the index fields as query parameters; `se mcp pull <slug> <dir>` downloads `/mcp-catalog/{slug}/archive` and restores it through the harness archive validator. The web bridge already streams `mcp-catalog/servers` as an upload route.

Go-live steps for Dave: set `GE_API_MCP_CATALOG_INDEX_ROOT` in beast's
`~/.config/ge/orchestrator.env` (the example is `infra/beast/env.example`), add the extract's one-line
`ge-ingest mcp-catalog-start` trigger, and run the first sync. No prod sync, trigger or setting is added by this PR.
